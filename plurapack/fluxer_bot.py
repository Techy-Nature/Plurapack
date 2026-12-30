"""Fluxer adapter for Plurapack's platform-neutral proxy service."""
from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import logging
import os
import shlex
import time
import urllib.request
from collections import OrderedDict
from datetime import date, datetime, timezone
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any

from .bot import (
    AUTOPROXY_FOLLOW_FRONT,
    _autofront_reply,
    _autoproxy_reply,
    _autoproxy_selector,
    COMMAND_ALIASES,
    COMMAND_HELP,
    COMMAND_SHORTCUTS,
    form_nickname_reply,
    _group_member_detail,
    _help_pages,
    _prefix_summary,
    _lookup_not_found,
    _system_not_found,
    _member_creation_options,
    _print_cli_status,
    _resolve_group,
    _configured_image_host,
    _image_update_reply,
    _read_url_attachment,
    _update_profile_image_from_message,
    _download_voice_attachment,
    _voice_server_reply,
    _voice_group_chat_reply,
    GROUP_CHAT_WORDS,
    VOICE_OFF_OR_FORMAT_WORDS,
    _voice_off_or_format_reply,
    _positive_environment_integer,
)
from .chatterbox import ChatterboxBackend
from .speech import SpeechQueue, speech_worker
from .browser_audio import BrowserAudioStore
from .voice_service import VoiceService
from .voice_shortcuts import SHORTCUT_ACTIONS, voice_shortcut_reply
from .voice_storage import ForgejoVoiceStorage, VoiceStorageError
from .login import LoginError, LoginService
from .proxy import EditCommandError, Incoming, ProxyService, ReplyQuote, carried_reply_quote, command_prefixes, reply_quote
from .storage import Group, Member, Store, System, proxy_tag_arguments
from .api_commands import privacy_reply, token_reply
from .front_commands import front_reply
from .transfer import TransferError, export_system as create_export, import_system as apply_import
from .config import resolve_voice_max_reference_seconds


FLUXER_INSTALL_MESSAGE = (
    "The Fluxer client library is not installed. From the Plurapack checkout, run "
    "`python -m pip install -e '.[fluxer]'` (or `python install.py`), then try again."
)


class FluxerDependencyError(RuntimeError):
    """Raised when Fluxer support is requested without fluxer.py installed."""


def _load_fluxer() -> Any:
    if importlib.util.find_spec("fluxer") is None:
        raise FluxerDependencyError(FLUXER_INSTALL_MESSAGE)
    return importlib.import_module("fluxer")


@dataclass
class FluxerPlatform:
    """Translate the proxy operations into Fluxer messages and webhooks."""

    client: Any
    messages: dict[str, Any] = field(default_factory=dict)
    webhooks: dict[str, Any] = field(default_factory=dict)
    proxy_webhooks: dict[str, Any] = field(default_factory=dict)
    sdk: Any = None

    async def _webhook(self, channel_id: str) -> Any:
        webhook = self.webhooks.get(channel_id)
        if webhook is None:
            existing = await self.client.fetch_channel_webhooks(channel_id)
            webhook = next((item for item in existing if item.name == "Plurapack Proxy"), None)
            if webhook is None:
                webhook = await self.client.create_webhook(channel_id, name="Plurapack Proxy")
            self.webhooks[channel_id] = webhook
        return webhook

    async def _send(self, incoming: Incoming, member: Member, content: str,
                    quote: ReplyQuote | None = None) -> str:
        webhook = await self._webhook(incoming.channel_id)
        extra: dict[str, Any] = {}
        if quote is not None:
            embed: dict[str, Any] = {"title": quote.title, "description": quote.description}
            if quote.color:
                embed["color"] = int(quote.color.removeprefix("#"), 16)
            extra["embeds"] = [embed]
        posted = await webhook.send(
            content, username=member.name, avatar_url=member.avatar, wait=True, **extra
        )
        if posted is None:
            raise RuntimeError("Fluxer did not return the proxy message.")
        proxy_id = str(posted.id)
        self.proxy_webhooks[proxy_id] = webhook
        return proxy_id

    async def send_proxy(self, incoming: Incoming, member: Member, content: str) -> str:
        return await self._send(incoming, member, content, self._reply_quote(incoming, member))

    def _reply_quote(self, incoming: Incoming, member: Member) -> ReplyQuote | None:
        """Quote the message being replied to; a missing one never blocks the proxy."""
        if not incoming.reply_to_id:
            return None
        try:
            replied = getattr(self.messages.get(incoming.id), "referenced_message", None)
            if replied is None:
                return None
            author = getattr(replied, "author", None)
            name = getattr(author, "display_name", None) or getattr(author, "username", None)
            return reply_quote(name, getattr(replied, "content", None),
                               getattr(member, "color", None),
                               bool(getattr(replied, "attachments", None)))
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Could not quote replied-to message (%s)", type(error).__name__)
            return None

    async def delete_source(self, incoming: Incoming) -> bool:
        await self.messages.pop(incoming.id).delete()
        return True

    async def _request_webhook_message(
        self, method: str, channel_id: str, proxy_id: str, **kwargs: Any
    ) -> Any:
        webhook = self.proxy_webhooks.get(proxy_id) or await self._webhook(channel_id)
        route = webhook._http._route(
            method,
            "/webhooks/{webhook_id}/{token}/messages/{message_id}",
            webhook_id=webhook.id,
            token=webhook.token,
            message_id=proxy_id,
        )
        return await webhook._http.request(route, **kwargs)

    async def edit_proxy(self, channel_id: str, proxy_id: str, content: str) -> None:
        await self._request_webhook_message("PATCH", channel_id, proxy_id, json={"content": content})

    async def delete_proxy(self, channel_id: str, proxy_id: str) -> None:
        await self._request_webhook_message("DELETE", channel_id, proxy_id)
        self.proxy_webhooks.pop(proxy_id, None)

    async def send_reproxy(self, incoming: Incoming, proxy_id: str, member: Member) -> str:
        data = await self._request_webhook_message("GET", incoming.channel_id, proxy_id)
        quote = carried_reply_quote(data.get("embeds"), getattr(member, "color", None))
        return await self._send(incoming, member, str(data.get("content", "")), quote)

    async def proxy_content(self, channel_id: str, proxy_id: str) -> str:
        data = await self._request_webhook_message("GET", channel_id, proxy_id)
        return str(data.get("content", ""))

    async def deliver_speech(self, channel_id: str, proxy_message_id: str, audio: bytes) -> None:
        """Deliver a WAV reply without retaining an event-scoped source message."""
        channel = await self.client.fetch_channel(channel_id)
        safe_id = "".join(character for character in proxy_message_id
                          if character.isalnum() or character in "-_")[:48]
        sdk = self.sdk or _load_fluxer()
        await channel.send(
            file=sdk.File(audio, filename=f"speech-{safe_id or 'proxy'}.wav"),
            message_reference={"message_id": proxy_message_id, "channel_id": channel_id},
        )


def _plurapack_fluxer_bot_class(fluxer: Any) -> type:
    """Own the existing shared speech queue's workers for the Fluxer lifecycle."""
    class PlurapackFluxerBot(fluxer.Bot):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.speech_queue: SpeechQueue | None = None
            self.speech_worker_count = 0
            self._speech_tasks: list[asyncio.Task[None]] = []

        async def setup_hook(self) -> None:
            await super().setup_hook()
            # fluxer.py builds its gateway just before setup_hook and connects
            # just after it, so this is the one place to adjust how it reconnects.
            install_resume_fallback(getattr(self, "_gateway", None))
            if self.speech_queue:
                self._speech_tasks = [
                    asyncio.create_task(speech_worker(self.speech_queue), name=f"fluxer-speech-{index}")
                    for index in range(self.speech_worker_count)
                ]

        async def close(self) -> None:
            for task in self._speech_tasks:
                task.cancel()
            if self._speech_tasks:
                await asyncio.gather(*self._speech_tasks, return_exceptions=True)
            self._speech_tasks.clear()
            await super().close()

    return PlurapackFluxerBot


def _register_command(bot: Any, name: str, callback: Any) -> None:
    """Register the canonical name and every documented compatibility name."""
    seen: set[str] = set()
    for command_name in (name, COMMAND_SHORTCUTS.get(name), *COMMAND_ALIASES.get(name, ())):
        if command_name and command_name not in seen:
            bot.command(name=command_name)(callback)
            seen.add(command_name)


class FluxerGatewayStatus(logging.Handler):
    """Report Fluxer connection drops in the same status log as everything else.

    fluxer.py reports a dropped gateway connection only at INFO level, which never
    reaches the Railway logs, so a drop and its recovery used to be invisible. This
    handler turns the gateway's own messages into ``[Plurapack]`` status lines. The
    matching ``on_resumed`` and ``on_ready`` events then show that the bot came back.
    """

    # fluxer.py's message templates (0.4.x) and the status line each one becomes.
    # ``None`` hides a library message that a status line already covers.
    STATUS_LINES: dict[str, str | None] = {
        "Gateway closed with code %d": "Fluxer disconnected (code {0}).",
        "Unknown close code %d, attempting reconnect": None,
        "Fatal close code %d (%s), not reconnecting":
            "Fluxer closed the connection for good (code {0}, {1}); it will not reconnect.",
        "Gateway connection error: %s. Reconnecting in 5s...":
            "Fluxer reconnect attempt failed ({0}); trying again in 5s.",
    }

    # Long enough for an HTTP status and its URL, short enough for one log line.
    REASON_LIMIT = 200

    @classmethod
    def _describe(cls, value: Any) -> str:
        """Readable text for a log argument; exceptions with no message use their type."""
        if isinstance(value, BaseException):
            text = str(value) or type(value).__name__
        else:
            text = str(value)
        text = " ".join(text.split())
        if len(text) > cls.REASON_LIMIT:
            text = text[:cls.REASON_LIMIT - 3] + "..."
        return text

    def emit(self, record: logging.LogRecord) -> None:
        template = record.msg if isinstance(record.msg, str) else None
        if template in self.STATUS_LINES:
            line = self.STATUS_LINES[template]
            if line is not None:
                try:
                    args = record.args if isinstance(record.args, tuple) else ()
                    _print_cli_status(line.format(*(self._describe(arg) for arg in args)))
                except Exception:
                    self.handleError(record)
            return
        # A handler here stops Python's fallback printer for this logger, so keep
        # showing fluxer.py's other warnings when nothing else is set up to.
        if (record.levelno >= logging.WARNING and logging.lastResort is not None
                and not logging.getLogger().handlers):
            logging.lastResort.handle(record)


def watch_fluxer_gateway() -> FluxerGatewayStatus:
    """Attach the status handler to fluxer.py's gateway logger once per process."""
    gateway_log = logging.getLogger("fluxer.gateway")
    for handler in gateway_log.handlers:
        if isinstance(handler, FluxerGatewayStatus):
            return handler
    handler = FluxerGatewayStatus(logging.INFO)
    gateway_log.addHandler(handler)
    if gateway_log.getEffectiveLevel() > logging.INFO:
        gateway_log.setLevel(logging.INFO)
    return handler


# A gateway that has not sent HELLO this long after we start connecting is
# treated as down, so a hung connection can't hold the bot offline for minutes.
FLUXER_HELLO_TIMEOUT_SECONDS = 15.0
_GATEWAY_HELLO_OPCODE = 10
_resume_fallback_classes: dict[type, type] = {}


def _resume_fallback_class(base: type) -> type:
    """A subclass of fluxer.py's Gateway that stops retrying a dead resume address.

    fluxer.py 0.4.x reconnects to the session's ``resume_gateway_url`` for as long
    as the session exists, and forgets that address only when Fluxer answers
    "invalid session". When the node behind that address goes away (a drain or an
    outage), every retry hits the same dead address until it comes back, which
    kept Plurapack offline for about 15 minutes on 21 November 2026 while the main
    gateway was already working again. This subclass forgets the resume address
    after any attempt that never reached HELLO, so the next attempt goes to the
    main gateway (still sending RESUME, so a live session is kept when it can be).
    It also gives up on an attempt that gets no HELLO within
    ``FLUXER_HELLO_TIMEOUT_SECONDS``, which fluxer.py otherwise lets hang.
    """
    cached = _resume_fallback_classes.get(base)
    if cached is not None:
        return cached

    class ResumeFallbackGateway(base):  # type: ignore[misc, valid-type]
        async def _handle_payload(self, payload: Any) -> None:
            if getattr(payload, "op", None) == _GATEWAY_HELLO_OPCODE:
                hello = getattr(self, "_plurapack_hello", None)
                if hello is not None:
                    hello.set()
            await super()._handle_payload(payload)

        async def _connect_and_run(self, url: str) -> None:
            tried_resume_url = getattr(self, "_resume_gateway_url", None)
            hello = asyncio.Event()
            self._plurapack_hello = hello
            run = asyncio.ensure_future(super()._connect_and_run(url))
            waiter = asyncio.ensure_future(hello.wait())
            try:
                done, _ = await asyncio.wait(
                    {run, waiter}, timeout=FLUXER_HELLO_TIMEOUT_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    raise asyncio.TimeoutError(
                        f"no answer within {FLUXER_HELLO_TIMEOUT_SECONDS:g}s")
                await run
            finally:
                waiter.cancel()
                if not run.done():
                    run.cancel()
                    try:
                        await run
                    except BaseException:
                        pass
                if (tried_resume_url and not hello.is_set()
                        and getattr(self, "_resume_gateway_url", None) == tried_resume_url):
                    self._resume_gateway_url = None
                    _print_cli_status(
                        "Fluxer's resume address did not answer; "
                        "the next attempt uses the main gateway.")

    ResumeFallbackGateway.__name__ = ResumeFallbackGateway.__qualname__ = (
        f"ResumeFallback{base.__name__}")
    _resume_fallback_classes[base] = ResumeFallbackGateway
    return ResumeFallbackGateway


def install_resume_fallback(gateway: Any) -> bool:
    """Give a fluxer.py gateway the resume-address fallback; False if it can't take it."""
    if gateway is None:
        return False
    base = type(gateway)
    if base in _resume_fallback_classes.values():
        return True
    if not (callable(getattr(base, "_connect_and_run", None))
            and callable(getattr(base, "_handle_payload", None))
            and hasattr(gateway, "_resume_gateway_url")):
        _print_cli_status("Fluxer's gateway changed shape; the resume-address fallback is off.")
        return False
    gateway.__class__ = _resume_fallback_class(base)
    return True


# How far back a fresh Fluxer session looks for messages it never received.
# A message older than this is left alone: proxying it now would drop it far
# below the conversation it belonged to.  0 turns the catch-up off.
CATCH_UP_MINUTES_DEFAULT = 10
CATCH_UP_MINUTES_MAX = 60
# Only channels that saw a message within this long are checked after a drop.
CATCH_UP_CHANNEL_WINDOW_SECONDS = 24 * 60 * 60
CATCH_UP_CHANNEL_LIMIT = 25
CATCH_UP_MESSAGES_PER_CHANNEL = 50
RECENT_MESSAGE_LIMIT = 2000


def resolve_catch_up_minutes() -> int:
    """Read PLURAPACK_FLUXER_CATCH_UP_MINUTES (0 to 60, default 10)."""
    name = "PLURAPACK_FLUXER_CATCH_UP_MINUTES"
    raw = os.environ.get(name, str(CATCH_UP_MINUTES_DEFAULT))
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be a whole number of minutes.") from error
    if not 0 <= value <= CATCH_UP_MINUTES_MAX:
        raise ValueError(f"{name} must be between 0 and {CATCH_UP_MINUTES_MAX}.")
    return value


@dataclass(frozen=True)
class ChannelMark:
    """The newest message Plurapack has seen in one channel."""

    message_id: str
    server_id: str | None
    seen_at: float


class FluxerCatchUp:
    """Remember where each channel was, so a fresh gateway session can fill the gap.

    When Fluxer cannot resume a dropped session, the new session starts from
    "now" and never delivers the messages sent while the bot was away.  This
    keeps the last message ID per recently active channel and remembers which
    messages were already handled, so the gap can be fetched and proxied once.
    """

    def __init__(self, *, channel_limit: int = CATCH_UP_CHANNEL_LIMIT,
                 channel_window: float = CATCH_UP_CHANNEL_WINDOW_SECONDS,
                 recent_limit: int = RECENT_MESSAGE_LIMIT,
                 clock: Any = time.monotonic) -> None:
        self._channel_limit = channel_limit
        self._channel_window = channel_window
        self._recent_limit = recent_limit
        self._clock = clock
        self._marks: OrderedDict[str, ChannelMark] = OrderedDict()
        self._recent: OrderedDict[str, None] = OrderedDict()

    def saw(self, channel_id: str, message_id: str, server_id: str | None) -> bool:
        """Record a message; False means it was already handled once."""
        if message_id in self._recent:
            return False
        self._recent[message_id] = None
        while len(self._recent) > self._recent_limit:
            self._recent.popitem(last=False)
        previous = self._marks.pop(channel_id, None)
        newest = message_id
        if previous is not None and _id_number(previous.message_id) > _id_number(message_id):
            newest = previous.message_id
        self._marks[channel_id] = ChannelMark(
            newest, server_id or (previous.server_id if previous else None), self._clock())
        while len(self._marks) > self._channel_limit:
            self._marks.popitem(last=False)
        return True

    def channels_to_check(self) -> list[tuple[str, ChannelMark]]:
        """Recently active channels, most recent first, as they stood right now."""
        oldest = self._clock() - self._channel_window
        return [(channel_id, mark) for channel_id, mark in reversed(self._marks.items())
                if mark.seen_at >= oldest]


def _id_number(message_id: str) -> int:
    try:
        return int(message_id)
    except (TypeError, ValueError):
        return -1


def _message_time(data: dict[str, Any]) -> datetime | None:
    raw = data.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def create_fluxer_bot(prefix: str, database: str) -> Any:
    """Create, but do not connect, the Fluxer side of Plurapack."""
    fluxer = _load_fluxer()
    watch_fluxer_gateway()
    # Proxies necessarily inspect ordinary message text, so request Fluxer's
    # privileged content intent in addition to its normal bot event set.
    intents = fluxer.Intents.default() | fluxer.Intents.MESSAGE_CONTENT
    bot = _plurapack_fluxer_bot_class(fluxer)(command_prefix=command_prefixes(prefix), intents=intents)
    store = Store(database)
    voice_max_seconds = resolve_voice_max_reference_seconds()
    try:
        voice_service = VoiceService(store, ForgejoVoiceStorage.configured(),
                                     int(os.getenv("VOICE_MAX_UPLOAD_BYTES", str(25 * 1024 * 1024))),
                                     voice_max_seconds)
    except ValueError:
        voice_service = None
    platform = FluxerPlatform(bot, sdk=fluxer)
    speech_queue = None
    tts_url = os.environ.get("PLURAPACK_TTS_URL")
    if tts_url:
        queue_limit = _positive_environment_integer("PLURAPACK_TTS_QUEUE_LIMIT", 8, 1000)
        bot.speech_worker_count = _positive_environment_integer("PLURAPACK_TTS_WORKERS", 1, 4)
        browser_audio = BrowserAudioStore.configured(database)
        speech_queue = SpeechQueue(
            ChatterboxBackend(tts_url, voice_service=voice_service),
            lambda job, audio: platform.deliver_speech(job.channel_id, job.proxy_message_id, audio),
            queue_limit,
            lambda job, audio: browser_audio.publish(
                job.account_id, job.proxy_message_id, job.generation, audio),
            browser_audio.invalidate,
        )
        bot.speech_queue = speech_queue
    service = ProxyService(store, platform, prefix, speech_queue)
    login_service = LoginService(store)

    async def help_command(ctx: Any, *, command_name: str = "") -> None:
        for page in _help_pages(prefix, command_name):
            await ctx.send(page)

    async def login_command(ctx: Any, code: str) -> None:
        """Prove dashboard identity using the authenticated Fluxer author."""
        username = (getattr(ctx.author, "display_name", None)
                    or getattr(ctx.author, "name", None)
                    or getattr(ctx.author, "username", None)
                    or str(ctx.author.id))
        try:
            login_service.verify(code, str(ctx.author.id), str(username))
        except LoginError as error:
            await ctx.send(str(error))
            return
        await ctx.send("Dashboard login approved. You can return to your browser.")

    async def setup_command(ctx: Any, name: str = "My system", *, description: str = "") -> None:
        try:
            system_id = store.create_system(str(ctx.author.id), name, description)
        except ValueError as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"System `{system_id}` is ready. Add a member with `{prefix}member Name [text]`.")

    async def member_command(
        ctx: Any, name: str, member_prefix: str, suffix: str = "", *, description: str = ""
    ) -> None:
        try:
            suffix, description, avatar = _member_creation_options(suffix, description)
            member_prefix, suffix = proxy_tag_arguments(member_prefix, suffix)
            created = store.add_member(
                str(ctx.author.id), name, member_prefix, suffix, description, avatar=avatar
            )
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"Added **{created.name}** (`{created.id}`); voice is Off.")

    async def avatar_command(ctx: Any, *, arguments: str = "") -> None:
        await image_command(ctx, "avatar", arguments)

    async def banner_command(ctx: Any, *, arguments: str = "") -> None:
        await image_command(ctx, "banner", arguments)

    image_host = _configured_image_host()

    async def image_command(ctx: Any, field: str, arguments: str) -> None:
        attachments = list(getattr(getattr(ctx, "message", ctx), "attachments", ()) or ())
        try:
            name, _, uploaded = await _update_profile_image_from_message(
                store, str(ctx.author.id), field, arguments, attachments, image_host,
                _read_url_attachment)
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(_image_update_reply(field, name, uploaded, image_host))

    def account(ctx: Any) -> str:
        return str(ctx.author.id)

    async def run(ctx: Any, operation: Any, success: Any = None) -> Any:
        """Common platform-neutral Store invocation/error-to-chat boundary."""
        try:
            value = operation()
        except (PermissionError, ValueError, VoiceStorageError, TransferError, json.JSONDecodeError) as error:
            await ctx.send(str(error))
            return None
        if success is not None:
            await ctx.send(success(value) if callable(success) else success)
        return value

    async def link_command(ctx: Any) -> None:
        await run(ctx, lambda: store.create_link(account(ctx)),
                  lambda token: f"Single-use code: `{token}` (expires in 15 minutes). Send it privately to the other owner.")

    def current_group_chat_id(ctx: Any) -> str | None:
        message = getattr(ctx, "message", ctx)
        channel = getattr(ctx, "channel", None) or getattr(message, "channel", None)
        group_dm = getattr(getattr(fluxer, "ChannelType", None), "GROUP_DM", 3)
        channel_id = getattr(message, "channel_id", None)
        return str(channel_id) if channel_id and getattr(channel, "type", None) == group_dm else None

    async def group_chat_voice(ctx: Any, words: list[str]) -> None:
        await run(ctx, lambda: _voice_group_chat_reply(store, account(ctx), words,
                                                       current_group_chat_id(ctx), prefix),
                  lambda reply: reply)

    async def verify_command(ctx: Any, token: str) -> None:
        await run(ctx, lambda: store.redeem_link(account(ctx), token),
                  lambda system_id: f"Account connected to system `{system_id}`.")

    async def privacy_command(ctx: Any, target: str = "", *, arguments: str = "") -> None:
        await ctx.send(privacy_reply(store, account(ctx), target, arguments, prefix))

    async def is_private_channel(ctx: Any) -> bool:
        """Only one-to-one DMs may receive token secrets; unknown channels fail closed."""
        channel = getattr(ctx, "channel", None)
        if channel is None:
            try:
                channel = await bot.fetch_channel(str(ctx.channel_id))
            except Exception:
                return False
        dm_type = getattr(getattr(fluxer, "ChannelType", None), "DM", 1)
        return getattr(channel, "type", None) == dm_type

    async def token_command(ctx: Any, action: str = "", *, arguments: str = "") -> None:
        private_channel = action.casefold() == "create" and await is_private_channel(ctx)
        await ctx.send(token_reply(store, account(ctx), action, arguments, prefix, private_channel))

    async def alias_command(ctx: Any, selector: str, alias: str = "") -> None:
        await run(ctx, lambda: store.configure_alias(account(ctx), selector, alias or None),
                  lambda m: f"Alias for **{m.name}** is {f'`{m.alias}`' if m.alias else 'cleared'}; their full name remains on proxies.")

    async def pronouns_command(ctx: Any, selector: str, *, value: str = "") -> None:
        await run(ctx, lambda: store.configure_pronouns(account(ctx), selector, value or None),
                  lambda m: f"Pronouns for **{m.name}** are {m.pronouns or 'now cleared'}.")

    async def formpronouns_command(ctx: Any, selector: str, *, value: str = "") -> None:
        await run(ctx, lambda: store.configure_form_pronouns(account(ctx), selector, value or None),
                  lambda f: f"Pronouns for form **{f.display_name}** now {f.pronouns or 'inherit from the member'}.")

    async def color_command(ctx: Any, member_id: str, value: str) -> None:
        await run(ctx, lambda: store.configure_color(account(ctx), member_id, value),
                  lambda m: f"Username color for **{m.name}** (`{m.id}`) is `{m.color}`.")

    async def memberproxy_command(ctx: Any, selector: str, member_prefix: str = "", suffix: str = "") -> None:
        if not member_prefix and not suffix:
            member = store.member_selected(account(ctx), selector)
            if member is None:
                await ctx.send("Member not found or not owned by this account.")
                return
            tags = store.proxy_tags(member_id=member.id)
            listing = "\n".join(f"{n}. `{tag.prefix}text{tag.suffix}`" for n, tag in enumerate(tags, 1)) or "No proxy tags are configured."
            await ctx.send(f"Proxy tags for **{member.name}** ({len(tags)}/100):\n{listing}")
            return
        member_prefix, suffix = proxy_tag_arguments(member_prefix, suffix)
        await run(ctx, lambda: store.configure_member_proxy(account(ctx), selector, member_prefix, suffix),
                  lambda m: f"Added proxy tag `{member_prefix}text{suffix}` for **{m.name}**.")

    async def memberproxy_clear_command(ctx: Any, selector: str) -> None:
        await run(ctx, lambda: store.configure_member_proxy(account(ctx), selector, None),
                  lambda m: f"All proxy tags for **{m.name}** are cleared.")

    async def form_command(ctx: Any, selector: str, display_name: str, picture: str = "", *, soma: str = "") -> None:
        await run(ctx, lambda: store.create_form(account(ctx), selector, display_name, picture or None, soma),
                  lambda f: f"Created form **{f.display_name}** (`{f.id}`) for member `{f.member_id}`. Use `{prefix}formproxy {f.id} PREFIX [SUFFIX]` (or `text-a` for a suffix only) to give it a proxy tag, or `{prefix}front {f.id}` to switch both member and form.")

    async def formnickname_command(ctx: Any, selector: str, nickname: str = "") -> None:
        await run(ctx, lambda: store.configure_form_nickname(account(ctx), selector, nickname or None),
                  lambda f: form_nickname_reply(f, prefix))

    async def formproxy_command(ctx: Any, selector: str, form_prefix: str = "", suffix: str = "") -> None:
        if not form_prefix and not suffix:
            selected = store.form_selected(account(ctx), selector)
            if selected is None:
                await ctx.send("Form not found or not owned by this account.")
                return
            form = selected[0]; tags = store.proxy_tags(form_id=form.id)
            listing = "\n".join(f"{n}. `{tag.prefix}text{tag.suffix}`" for n, tag in enumerate(tags, 1)) or "No proxy tags are configured."
            await ctx.send(f"Proxy tags for **{form.display_name}** ({len(tags)}/100):\n{listing}")
            return
        form_prefix, suffix = proxy_tag_arguments(form_prefix, suffix)
        await run(ctx, lambda: store.configure_form_proxy(account(ctx), selector, form_prefix, suffix),
                  lambda f: f"Added proxy tag for **{f.display_name}**: `{form_prefix}text{suffix}`.")

    async def formproxy_clear_command(ctx: Any, selector: str) -> None:
        await run(ctx, lambda: store.configure_form_proxy(account(ctx), selector, None),
                  lambda f: f"All proxy tags for **{f.display_name}** are cleared.")

    async def defaultform_command(ctx: Any, member_selector: str, form_selector: str = "off") -> None:
        configured = await run(ctx, lambda: store.configure_default_form(account(ctx), member_selector, None if form_selector.casefold() in {"off", "none"} else form_selector))
        if configured:
            if configured.default_form_id:
                form = store.form_selected(account(ctx), configured.default_form_id)[0]
                await ctx.send(f"Default form for **{configured.name}** is **{form.display_name}** (`{configured.default_form_id}`).")
            else: await ctx.send(f"Default form for **{configured.name}** is cleared.")

    async def front_command(ctx: Any, *, arguments: str = "") -> None:
        await ctx.send(front_reply(store, account(ctx), arguments, prefix))

    async def autoproxy_command(ctx: Any, selector: str) -> None:
        if selector.casefold() in AUTOPROXY_FOLLOW_FRONT:
            await run(ctx, lambda: store.configure_autofront(account(ctx), True), _autoproxy_reply); return
        await run(ctx, lambda: store.configure_autoproxy(account(ctx), _autoproxy_selector(selector)), _autoproxy_reply)

    async def autofront_command(ctx: Any, enabled: str) -> None:
        if enabled.casefold() not in {"on", "off"}:
            await ctx.send("Autofront must be on or off."); return
        await run(ctx, lambda: store.configure_autofront(account(ctx), enabled.casefold() == "on"), _autofront_reply)

    async def systemtag_command(ctx: Any, *, tag: str = "") -> None:
        await run(ctx, lambda: store.configure_system_tag(account(ctx), tag or None), lambda s: f"System tag is now **{s.system_tag}**." if s.system_tag else "System tag is cleared.")

    async def systemtagshow_command(ctx: Any, scope: str, setting: str) -> None:
        scope, setting = scope.casefold(), setting.casefold()
        if scope not in {"system", "server", "channel"} or setting not in {"on", "off", "default"} or (scope == "system" and setting == "default"):
            await ctx.send("Scope must be system, server, or channel; setting must be on, off, or default."); return
        message = getattr(ctx, "message", ctx)
        scope_id = str(getattr(message, "channel_id", "")) if scope == "channel" else (str(getattr(message, "guild_id", "")) if scope == "server" else None)
        if scope == "server" and not scope_id:
            await ctx.send("This command must be used in a server to set a server override."); return
        op = (lambda: store.clear_system_tag_visibility_override(account(ctx), scope, scope_id)) if setting == "default" else (lambda: store.configure_system_tag_visibility(account(ctx), setting == "on", scope, scope_id))
        await run(ctx, op, f"System tag visibility for this {scope} is now **{setting.title()}**.")

    async def group_command(ctx: Any, action: str, *, arguments: str = "") -> None:
        try: values = shlex.split(arguments)
        except ValueError as error: await ctx.send(f"Invalid quoting: {error}"); return
        action = action.casefold()
        if action == "create" and len(values) == 2:
            await run(ctx, lambda: store.create_group(account(ctx), values[0], values[1]), lambda g: f"Created group **{g.name}** (`{g.id}`), alias `{g.alias}`.")
        elif action == "select":
            if len(values) != 1:
                await ctx.send(f"Usage: `{prefix}group select GROUP`")
            else:
                await run(ctx, lambda: store.set_active_group(account(ctx), values[0]), lambda g: f"Selected group **{g.name}** (`{g.id}`).")
        elif action == "add": await run(ctx, lambda: store.add_group_members(account(ctx), values), lambda pair: f"Added {len(pair[1])} member(s) to **{pair[0].name}**.")
        elif action == "alias" and len(values) == 1: await run(ctx, lambda: store.update_active_group(account(ctx), alias=values[0].strip()), lambda g: f"Group alias is now `{g.alias}`.")
        elif action == "avatar" and len(values) == 1: await run(ctx, lambda: store.update_active_group(account(ctx), avatar=values[0]), lambda g: f"Avatar updated for **{g.name}**.")
        elif action == "banner" and len(values) == 1: await run(ctx, lambda: store.update_active_group(account(ctx), banner=values[0]), lambda g: f"Banner updated for **{g.name}**.")
        else: await ctx.send("Group action must be create, select, add, alias, avatar, or banner with the documented arguments.")

    def member_card(member: Any) -> str:
        forms = store.forms_for_member(member.id)
        tags = store.proxy_tags(member_id=member.id)
        form_lines = ", ".join(f"{f.display_name} (`{f.id}`{f', nickname: `{f.nickname}`' if f.nickname else ''}, pronouns: {f.pronouns if f.pronouns is not None else member.pronouns or 'not set'}, proxy: `{f.prefix}text{f.suffix}`)" for f in forms) or "None"
        nickname = f" | Nickname: `{member.alias.strip()}`" if (member.alias or "").strip() else ""
        return f"**{member.name}**\n{member.description or 'No member description provided.'}\n-# ID: `{member.id}`{nickname} | Color: `{member.color or 'default'}` | Pronouns: {member.pronouns or 'Not set'}\n-# Avatar: {member.avatar or 'None'} | Banner: {member.banner or 'None'}\nProxies: " + (", ".join(f"`{t.prefix}text{t.suffix}`" for t in tags) or "None") + f"\nForms: {form_lines}"

    def group_card(group: Group) -> str:
        member_lines = []
        for member in store.public_group_members(group.id):
            tags = store.proxy_tags(member_id=member.id)
            proxies = ", ".join(f"`{tag.prefix}text{tag.suffix}`" for tag in tags) or "None"
            member_lines.append(
                f"**{member.name}** (`{member.id}`)\n"
                f"Pronouns: {member.pronouns or 'Not set'}\nProxies: {proxies}"
            )
        members = "\n\n".join(member_lines) if member_lines else "None"
        return f"**{group.name}**\n-# Group ID: `{group.id}`\n-# Avatar: {group.avatar or 'None'} | Banner: {group.banner or 'None'}\n\nMembers:\n{members}"

    async def viewgroup_command(ctx: Any, *, selector: str) -> None:
        group = _resolve_group(store, account(ctx), selector)
        if group is None:
            await ctx.send("Group not found. Use an exact group name, alias, or ID."); return
        members = store.public_group_members(group.id)
        blocks = [f"**{group.name}**\n-# Group ID: `{group.id}` | Alias: `{group.alias}` | Members: {len(members)}\n-# Avatar: {group.avatar or 'None'} | Banner: {group.banner or 'None'}"]
        blocks.extend(f"**{member.name}**\n{_group_member_detail(store, member)}" for member in members)
        message = ""
        for block in blocks:  # stay under the chat message length limit
            if message and len(message) + len(block) + 2 > 1900:
                await ctx.send(message); message = ""
            message += ("\n\n" if message else "") + block
        await ctx.send(message)

    async def viewmember_command(ctx: Any, *, selector: str) -> None:
        try: member = store.viewable_member_selected(account(ctx), selector)
        except ValueError as error: await ctx.send(str(error)); return
        await ctx.send(member_card(member) if member else _lookup_not_found(store, account(ctx), prefix, "Member"))

    async def viewmembers_command(ctx: Any, *, system_selector: str = "") -> None:
        try: system = store.viewable_system_selected(account(ctx), system_selector)
        except ValueError as error: await ctx.send(str(error)); return
        if not system: await ctx.send("System not found. Use an exact name or stable ID."); return
        members = store.members_for_system(system.id)
        await ctx.send("\n\n".join(map(member_card, members)) if members else f"**{system.display_name}** has no members.")

    async def send_system(ctx: Any, system: System) -> None:
        members = store.members_for_system(system.id)
        await ctx.send(f"**{system.display_name}**\n{system.description or 'No system description provided.'}\n-# System ID: `{system.id}` | Members: {len(members)}\n-# Avatar: {system.logo or 'None'} | Banner: {system.banner or 'None'}\n\n" + "\n\n".join(map(member_card, members)))

    async def viewinfo_command(ctx: Any, *, selector: str = "") -> None:
        try: system = store.viewable_system_selected(account(ctx), selector)
        except ValueError as error: await ctx.send(str(error)); return
        if system: await send_system(ctx, system); return
        try: member = store.viewable_member_selected(account(ctx), selector)
        except ValueError as error: await ctx.send(str(error)); return
        await ctx.send(member_card(member) if member else _lookup_not_found(store, account(ctx), prefix))

    async def viewsystem_command(ctx: Any, *, system_selector: str = "") -> None:
        """Like viewinfo, but never falls back to a member."""
        try: system = store.viewable_system_selected(account(ctx), system_selector)
        except ValueError as error: await ctx.send(str(error)); return
        if system is None: await ctx.send(_system_not_found(system_selector)); return
        await send_system(ctx, system)

    async def info_command(ctx: Any, *, selector: str = "") -> None:
        try: value = (store.public_info_selected(account(ctx), selector) if selector.strip()
                      else store.viewable_system_selected(account(ctx), None))
        except ValueError as error: await ctx.send(str(error)); return
        if value is None: await ctx.send(_lookup_not_found(store, account(ctx), prefix, "System, group, member, or form")); return
        if isinstance(value, Group): await ctx.send(group_card(value)); return
        if isinstance(value, Member): await ctx.send(member_card(value)); return
        if isinstance(value, tuple):
            form, member = value; await ctx.send(f"**{form.display_name}**\n{form.soma or member.description or 'No description provided.'}\n-# ID: `{form.id}` | Pronouns: {form.pronouns if form.pronouns is not None else member.pronouns or 'Not set'}\n-# Avatar: {form.avatar or member.avatar or 'None'} | Banner: {form.banner or member.banner or 'None'}\nProxies: " + (", ".join(f"`{t.prefix}text{t.suffix}`" for t in store.proxy_tags(form_id=form.id)) or "None")); return
        if isinstance(value, System):
            groups = store.groups_for_system(value.id)
            group_details = "\n\n".join(group_card(group) for group in groups)
            await ctx.send(f"**{value.display_name}**\n{value.description or 'No description provided.'}\n-# ID: `{value.id}`\n-# Avatar: {value.logo or 'None'} | Banner: {value.banner or 'None'}" + (f"\n\n{group_details}" if group_details else ""))

    async def deletemember_command(ctx: Any, *, selector: str) -> None:
        def remove():
            member = store.member_selected(account(ctx), selector)
            if member and store.member_voices(member.id):
                if voice_service is None: raise ValueError("Custom voice storage is unavailable.")
                return voice_service.delete_member(account(ctx), member.id)
            return store.delete_member(account(ctx), selector)
        await run(ctx, remove, lambda m: f"Deleted **{m.name}** (`{m.id}`) and all of their forms and records.")

    async def deletesystem_command(ctx: Any, confirmation: str = "") -> None:
        system_id = store.system_for(account(ctx))
        if not system_id: await ctx.send("Create a system first."); return
        if confirmation != system_id:
            await ctx.send(f"⚠️ **Permanent system deletion** This erases all associated data. Export first if needed. To confirm, run `{prefix}deletesystem {system_id}`."); return
        def remove():
            members = store.members_for_system(system_id)
            if any(store.member_voices(member.id) for member in members):
                if voice_service is None: raise ValueError("Custom voice storage is unavailable.")
                return voice_service.delete_system(account(ctx), confirmation)
            return store.delete_system(account(ctx), confirmation)
        await run(ctx, remove, lambda sid: f"System `{sid}` and all associated data were permanently deleted.")

    async def voiceoff_command(ctx: Any, selector: str) -> None:
        await run(ctx, lambda: store.configure_voice(account(ctx), selector, None, "{}", "off"), lambda m: f"Voice for **{m.name}** is Off.")

    async def voiceformat_command(ctx: Any, selector: str, enabled: str = "on", strikethrough: str = "normal") -> None:
        if enabled.casefold() not in {"on", "off"}: await ctx.send("Formatting must be on or off."); return
        await run(ctx, lambda: store.configure_speech_formatting(account(ctx), selector, enabled.casefold() == "on", strikethrough.casefold()), lambda m: f"Speech formatting for **{m.name}** is {'On' if m.speech_formatting else 'Off'}; crossed-out text is `{m.strikethrough_speech}`.")

    async def voice_command(ctx: Any, *, arguments: str = "") -> None:
        words = arguments.split()
        if words and words[0].casefold() == "server":
            guild_id = getattr(getattr(ctx, "message", ctx), "guild_id", None)
            await run(ctx, lambda: _voice_server_reply(store, account(ctx), words[1:],
                                                       str(guild_id) if guild_id else None, prefix),
                      lambda reply: reply); return
        if words and words[0].casefold() in GROUP_CHAT_WORDS:
            await group_chat_voice(ctx, words); return
        if words and words[0].casefold() in VOICE_OFF_OR_FORMAT_WORDS:
            await run(ctx, lambda: _voice_off_or_format_reply(store, account(ctx), arguments, prefix),
                      lambda reply: reply); return
        if voice_service is None: await ctx.send("Custom voice storage is not configured."); return
        try: parts = shlex.split(arguments)
        except ValueError as error: await ctx.send(str(error)); return
        action = parts.pop(0).casefold() if parts and parts[0].casefold() in {"upload", "list", "default", "rename", "delete", "settings", "generic", *SHORTCUT_ACTIONS} else "upload"
        if action in SHORTCUT_ACTIONS:
            try: await ctx.send(voice_shortcut_reply(store, voice_service, account(ctx), action, parts, prefix))
            except (PermissionError, ValueError) as error: await ctx.send(str(error))
            return
        if not parts: await ctx.send(f"Use `{prefix}voice upload MEMBER VOICE_NAME` with a WAV/MP3 attachment, or list/default/rename/delete/shortcut."); return
        selector = parts.pop(0)
        try:
            member = store.member_selected(account(ctx), selector)
            if member is None: raise PermissionError("Member not found or permission denied.")
            if action == "list":
                listed = voice_service.list_member_voices(account(ctx), member.id)
                await ctx.send("\n".join(f"{'★ ' if item.is_default else ''}{item.name} (`{item.id}`)" for item in listed) or "No custom voices."); return
            if action == "settings":
                if len(parts) != 1: raise ValueError(f"Use `{prefix}voice settings MEMBER JSON` (quote the JSON).")
                configured = store.configure_voice(account(ctx), member.id, member.voice_reference, parts[0], member.playback)
                await ctx.send(f"Voice settings for **{configured.name}** were updated."); return
            if action == "generic":
                if len(parts) != 1: raise ValueError(f"Use `{prefix}voice generic MEMBER FILENAME.wav`.")
                configured = voice_service.select_generic_voice(account(ctx), member.id, parts[0])
                await ctx.send(f"Generic voice `{configured.voice_reference}` is now selected."); return
            if action in {"default", "delete"}:
                if len(parts) > 1: raise ValueError(f"Use `{prefix}voice {action} MEMBER [VOICE]`.")
                selected = voice_service.select_member_voice(account(ctx), member.id, parts[0] if parts else None)
                result = voice_service.set_default_member_voice(account(ctx), member.id, selected.id) if action == "default" else voice_service.delete_member_voice(account(ctx), member.id, selected.id)
                await ctx.send(f"Voice **{result.name}** {'is now default' if action == 'default' else 'was deleted'}."); return
            if action == "rename":
                if len(parts) not in {1, 2}: raise ValueError(f"Use `{prefix}voice rename MEMBER [VOICE] NEW_NAME` (quote names containing spaces).")
                selected = voice_service.select_member_voice(account(ctx), member.id, parts[0] if len(parts) == 2 else None)
                renamed = voice_service.rename_member_voice(account(ctx), member.id, selected.id, parts[-1])
                await ctx.send(f"Voice renamed to **{renamed.name}**."); return
            if not parts: raise ValueError(f"Use `{prefix}voice upload MEMBER VOICE_NAME` (quote names containing spaces).")
            voice_name = parts.pop(0); playback = parts.pop(0) if parts else "send"; settings = "{}"
            if parts: raise ValueError("Too many voice upload arguments.")
        except (PermissionError, ValueError, VoiceStorageError) as error: await ctx.send(str(error)); return
        attachments = list(getattr(getattr(ctx, "message", ctx), "attachments", ()) or ())
        if len(attachments) != 1: await ctx.send("Attach exactly one WAV or MP3 voice reference."); return
        try:
            audio = await asyncio.to_thread(_download_voice_attachment, attachments[0], voice_service.max_bytes)
            uploaded = await asyncio.to_thread(voice_service.upload_member_voice, account(ctx), member.id, voice_name, audio, make_default=True)
        except (OSError, TimeoutError, ValueError, VoiceStorageError) as error: await ctx.send(str(error)); return
        await run(ctx, lambda: store.configure_voice(account(ctx), selector, uploaded.storage_id + ".wav", settings, playback), lambda m: f"Voice for **{m.name}** is configured for `{m.playback}` playback.")

    async def import_command(ctx: Any, source: str = "", *, document: str = "") -> None:
        strategy = next((w[2:] for w in (source + " " + document).split() if w in {"--merge", "--skip-existing", "--overwrite"}), "merge")
        if strategy == "overwrite" and "--confirm-overwrite" not in (source + " " + document).split(): await ctx.send("Overwrite can replace matching records. Back up first, then repeat with --overwrite --confirm-overwrite."); return
        if not document or all(w.startswith("--") for w in document.split()):
            attachments = list(getattr(getattr(ctx, "message", ctx), "attachments", ()) or ())
            if attachments:
                try:
                    def download() -> str:
                        with urllib.request.urlopen(attachments[0].url, timeout=15) as response: data = response.read(5 * 1024 * 1024 + 1)
                        if len(data) > 5 * 1024 * 1024: raise ValueError("Import exceeds the 5 MiB upload limit.")
                        return data.decode()
                    document = await asyncio.to_thread(download)
                except (OSError, UnicodeError, ValueError) as error: await ctx.send(f"Could not read the JSON attachment: {error}"); return
        if not document: await ctx.send("Attach a JSON file (maximum 5 MiB), then run import again."); return
        if document.startswith("```") and document.endswith("```"): document = document[3:-3].removeprefix("json").lstrip()
        words = source.split(); source_format = words[0] if words and not words[0].startswith("--") else None
        await run(ctx, lambda: apply_import(store, account(ctx), document, source_format, strategy), lambda r: f"Import complete. Members imported: {r.members_imported}; groups imported: {r.groups_imported}; proxy tags imported: {r.proxy_tags_imported}; existing members skipped: {r.existing_members_skipped}; warnings: {len(r.warnings)}.")

    async def export_command(ctx: Any, format_name: str = "plurapack", *, options: str = "") -> None:
        choices = options.split()
        if set(choices) - {"--forms-loss", "--forms-members"} or all(x in choices for x in ("--forms-loss", "--forms-members")): await ctx.send("Choose a valid forms export option."); return
        try: document, report = create_export(store, account(ctx), format_name, forms_mode="members" if "--forms-members" in choices else "loss")
        except (PermissionError, TransferError) as error: await ctx.send(str(error)); return
        filename = f"plurapack-{format_name.casefold().replace('-', '')}-export-{date.today().isoformat()}.json"
        # fluxer.py accepts in-memory bytes through File; tests may provide a minimal context.
        file = fluxer.File(document.encode(), filename=filename)
        await ctx.send(f"Export ready. Members: {len(store.export_system(account(ctx))[1])}. Warnings: {len(report.warnings)}. Store it privately.", file=file)

    async def edit_command(ctx: Any, *, text: str = "") -> None:
        """Registered for help and command lookup only.

        on_message hands every edit spelling (p;edit, pk;edit, tul!edit) to the
        shared ProxyService, so handling it here as well would edit twice.
        """

    async def reproxy_command(ctx: Any, *, selector: str = "") -> None:
        """Registered for help and command lookup only; on_message does the work."""

    _register_command(bot, "help", help_command)
    _register_command(bot, "login", login_command)
    _register_command(bot, "setup", setup_command)
    _register_command(bot, "member", member_command)
    _register_command(bot, "avatar", avatar_command)
    _register_command(bot, "banner", banner_command)
    callbacks = {
        "memberproxy": memberproxy_command, "memberproxy-clear": memberproxy_clear_command,
        "alias": alias_command, "form": form_command, "formproxy": formproxy_command,
        "formnickname": formnickname_command, "formproxy-clear": formproxy_clear_command, "defaultform": defaultform_command,
        "pronouns": pronouns_command, "formpronouns": formpronouns_command,
        "systemtag": systemtag_command, "systemtagshow": systemtagshow_command,
        "front": front_command, "autoproxy": autoproxy_command, "autofront": autofront_command,
        "color": color_command, "edit": edit_command, "reproxy": reproxy_command, "link": link_command, "verify": verify_command,
        "privacy": privacy_command, "token": token_command,
        "import": import_command, "export": export_command, "viewinfo": viewinfo_command, "viewsystem": viewsystem_command,
        "info": info_command, "viewgroup": viewgroup_command, "viewmembers": viewmembers_command, "viewmember": viewmember_command,
        "group": group_command, "deletemember": deletemember_command,
        "deletesystem": deletesystem_command, "voice": voice_command,
        "voiceoff": voiceoff_command, "voiceformat": voiceformat_command,
    }
    for name, callback in callbacks.items():
        _register_command(bot, name, callback)
    # Keep the catalogue and adapter inseparable: a newly advertised command
    # must be explicitly wired above or bot creation fails loudly.
    if set(callbacks) | {"help", "login", "setup", "member", "avatar", "banner"} != set(COMMAND_HELP):
        raise RuntimeError("Fluxer command registration is out of sync with COMMAND_HELP.")

    ready_count = 0
    catch_up = FluxerCatchUp()
    catch_up_minutes = resolve_catch_up_minutes()
    catch_up_log = logging.getLogger(__name__)

    async def handle_message(message: Any, server_id: str | None = None) -> str | None:
        """Run one Fluxer message through the proxy, at most once per message."""
        guild_id = getattr(message, "guild_id", None)
        incoming_server = str(guild_id) if guild_id else server_id
        if not catch_up.saw(str(message.channel_id), str(message.id), incoming_server):
            return None
        reply = getattr(message, "referenced_message", None)
        incoming = Incoming(
            str(message.id),
            str(message.channel_id),
            str(message.author.id),
            message.content,
            bool(message.author.bot),
            str(reply.id) if reply else None,
            incoming_server,
        )
        platform.messages[incoming.id] = message
        try:
            return await service.handle(incoming)
        except EditCommandError as error:
            # Same reply call the speech delivery already relies on.
            channel = await bot.fetch_channel(incoming.channel_id)
            await channel.send(
                str(error),
                message_reference={"message_id": incoming.id, "channel_id": incoming.channel_id},
            )
            return None
        finally:
            platform.messages.pop(incoming.id, None)

    def parse_fetched(data: dict[str, Any]) -> Any:
        parse = getattr(bot, "_parse_message", None)
        if callable(parse):
            return parse(data)
        return fluxer.Message.from_data(data, getattr(bot, "_http", None))

    async def catch_up_after_new_session() -> None:
        """Proxy messages sent while a dropped session could not be resumed.

        Fluxer replays missed events when a session resumes, but a brand-new
        session starts empty.  Each recently active channel is read from just
        after its last known message, and anything newer than the catch-up
        window goes through the normal proxy path.  Messages that were already
        proxied are skipped by the proxy service itself.
        """
        if catch_up_minutes == 0:
            return
        channels = catch_up.channels_to_check()
        http = getattr(bot, "_http", None)
        if not channels or http is None or not hasattr(http, "get_messages"):
            return
        oldest = datetime.now(timezone.utc).timestamp() - catch_up_minutes * 60
        proxied = failed = 0
        for channel_id, mark in channels:
            try:
                fetched = await http.get_messages(
                    channel_id, limit=CATCH_UP_MESSAGES_PER_CHANNEL, after=mark.message_id)
            except Exception as error:
                failed += 1
                catch_up_log.warning("Fluxer catch-up could not read channel %s (%s)",
                                     channel_id, type(error).__name__)
                continue
            for data in sorted(fetched or [], key=lambda item: _id_number(str(item.get("id")))):
                sent_at = _message_time(data)
                if sent_at is None or sent_at.timestamp() < oldest:
                    continue
                try:
                    if await handle_message(parse_fetched(data), mark.server_id):
                        proxied += 1
                except Exception as error:
                    catch_up_log.warning("Fluxer catch-up could not proxy a message (%s)",
                                         type(error).__name__)
        summary = (f"Fluxer catch-up checked {len(channels)} channel(s); "
                   f"proxied {proxied} message(s) sent while disconnected.")
        if failed:
            summary += f" {failed} channel(s) could not be read."
        _print_cli_status(summary)

    @bot.event
    async def on_ready() -> None:
        # fluxer.py sends READY again when a dropped session could not be resumed.
        nonlocal ready_count
        ready_count += 1
        if ready_count == 1:
            _print_cli_status(f"Fluxer ready to use. Command prefix: {_prefix_summary(prefix)}")
        else:
            _print_cli_status("Fluxer reconnected with a new session; ready to use again.")
            await catch_up_after_new_session()

    @bot.event
    async def on_resumed() -> None:
        _print_cli_status("Fluxer reconnected (session resumed).")

    @bot.event
    async def on_message(message: Any) -> None:
        # fluxer.py permits replacing its dispatcher event, so explicitly retain it.
        await handle_message(message)

    @bot.event
    async def on_raw_reaction_add(event: Any) -> None:
        emoji = getattr(event.emoji, "name", None) or str(event.emoji)
        await service.handle_reaction(
            str(event.channel_id), str(event.message_id), str(event.user_id), emoji
        )

    bot.fluxer_catch_up = catch_up
    return bot
