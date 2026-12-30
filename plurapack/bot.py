"""Thin stoat.py adapter. Importing this module never connects to Stoat."""
from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from .proxy import (ALTERNATIVE_COMMAND_PREFIXES, EditCommandError, Incoming, ProxyService, ReplyQuote,
                    carried_reply_quote, command_prefixes, reply_quote)
from .chatterbox import ChatterboxBackend
from .speech import SpeechQueue, speech_worker
from .browser_audio import BrowserAudioStore
from .storage import Group, Member, Store, System, proxy_tag_arguments
from .subtext import markdown_to_stoat_subtext, stoat_subtext_to_markdown
from .api_commands import privacy_reply, token_reply
from .front_commands import front_reply
from .login import LoginError, LoginService
from .transfer import TransferError, export_system as create_export, import_system as apply_import
from .config import (StorageConfigurationError, resolve_database_path,
                     resolve_voice_max_reference_seconds)
from .imagehost import ImageHost, ImageHostError
from .voice_service import VoiceService
from .voice_shortcuts import SHORTCUT_ACTIONS, voice_shortcut_reply
from .voice_storage import ForgejoVoiceStorage, VoiceStorageError


STOAT_INSTALL_MESSAGE = (
    "The Stoat client library is not installed. From the Plurapack checkout, run "
    "`python -m pip install -e '.[stoat]'` (or `python install.py`), then try again."
)

STOAT_MASQUERADE_NAME_LIMIT = 32


def _stoat_presentation_name(name: str, limit: int = STOAT_MASQUERADE_NAME_LIMIT) -> str:
    """Fit a presentation name to Stoat without splitting an emoji-like cluster.

    Proxy names are assembled with the member/form name first and the optional
    system tag last, so removing clusters from the end naturally preserves the
    profile name before the tag.  This only changes the transient masquerade.
    """
    if len(name) <= limit:
        return name
    end = limit
    # Do not leave combining marks, variation selectors, emoji modifiers, or a
    # partial zero-width-joiner sequence at the end of the outgoing name.
    while end and end < len(name) and (
        unicodedata.combining(name[end])
        or name[end] in {"\ufe0e", "\ufe0f", "\u200d"}
        or "\U0001f3fb" <= name[end] <= "\U0001f3ff"
        or name[end - 1] == "\u200d"
    ):
        end -= 1
    while end and name[end - 1] == "\u200d":
        end -= 1
    return name[:end].rstrip()


def _stoat_proxy_failure_message(error: Exception) -> str:
    detail = str(error).casefold()
    if "masquerade.name" in detail and ("length" in detail or "32" in detail):
        return "Could not proxy: the Stoat display name exceeded the 32-character limit."
    return "Could not proxy because Stoat rejected the masquerade or its permissions."


# This is the canonical public-command catalogue. Command registration, in-chat
# help, and tests all consume it so adding a command without documenting it is
# difficult to do accidentally. Values are shortcut, usage suffix, and summary.
COMMAND_HELP = {
    "help": ("h", "[COMMAND]", "List every command or show details for one."),
    "login": ("lg", "CODE", "Approve a one-time dashboard login."),
    "setup": ("s", "[SYSTEM_NAME] [DESCRIPTION]", "Create your system."),
    "member": (
        "m", "NAME PREFIX [SUFFIX] [--avatar URL|--a URL] [DESCRIPTION]",
        "Add a member and proxy tag. Write the tag as one word like `text-a` for a suffix only.",
    ),
    "avatar": ("av", "--member MEMBER [URL]|--form FORM [URL]|--group GROUP [URL]|--system [URL]", "Change a member, form, group, or system avatar. You can attach an image instead of a URL; attached images are uploaded anonymously and permanently (freeimage.host by default) and cannot be deleted. Upload at https://freeimage.host yourself to keep that control."),
    "banner": ("bn", "--member MEMBER [URL]|--form FORM [URL]|--group GROUP [URL]|--system [URL]", "Change a member, form, group, or system banner. Attached images are uploaded anonymously and permanently, like avatar."),
    "memberproxy": ("mt", "MEMBER [PREFIX] [SUFFIX]", "Add or list member proxy tags. Write the tag as one word like `text-a` for a suffix only."),
    "memberproxy-clear": ("mc", "MEMBER", "Clear every proxy tag from a member."),
    "alias": ("a", "MEMBER [ALIAS]", "Set or clear a member selector."),
    "form": ("f", "MEMBER DISPLAY_NAME [PICTURE_URL] [SOMA]", "Create an alternate presentation."),
    "formproxy": ("ft", "FORM [PREFIX] [SUFFIX]", "Add or list form proxy tags. Write the tag as one word like `text-a` for a suffix only."),
    "formproxy-clear": ("fc", "FORM", "Clear every proxy tag from a form."),
    "formnickname": ("fn", "FORM [NICKNAME]",
                     "Set or clear a form nickname. It must be unique in your system."),
    "defaultform": ("df", "MEMBER [FORM_OR_OFF]", "Set or clear a default form."),
    "pronouns": ("p", "MEMBER [PRONOUNS]", "Set or clear member pronouns."),
    "formpronouns": ("fp", "FORM [PRONOUNS]", "Set or inherit form pronouns."),
    "systemtag": ("st", "[TAG]", "Set or clear the system name tag."),
    "systemtagshow": ("ts", "SCOPE on|off|default", "Control system tag visibility."),
    "front": ("fr", "[MEMBER_OR_FORM...] | add|remove MEMBER_OR_FORM... | out",
              "Show or switch who is fronting; name several members to co-front."),
    "autoproxy": ("ap", "MEMBER|on|off", "Configure untagged-message proxying; on follows the front."),
    "autofront": ("af", "on|off", "Make autoproxy follow front switches."),
    "edit": (
        "e", "[-append|-prepend] NEW_TEXT",
        "Edit the proxied message you reply to, or your latest one in this channel. "
        "pk;edit, tul;edit, tup;edit and tul!edit work too.",
    ),
    "reproxy": (
        "rp", "MEMBER_OR_FORM",
        "Repost the proxied message you reply to, or your latest one in this channel, "
        "as another member or form. pk;reproxy, tul;reproxy and tup;reproxy work too.",
    ),
    "color": ("c", "MEMBER HEX", "Set a member username color."),
    "link": ("l", "", "Create a single-use account link code."),
    "verify": ("v", "CODE", "Connect an account with a link code."),
    "privacy": ("pv", "[system|front public|private] | member MEMBER public|private|hide|show FIELD... | group GROUP public|private",
                "Choose what the public API shows. Everything starts private."),
    "token": ("tk", "create [read:public|read:private|write] [NAME] | list | revoke TOKEN_ID|all",
              "Manage API tokens for outside dashboards and viewers. Create them in a DM."),
    "import": ("i", "FORMAT JSON", "Import PluralKit, Tupperbox, Fishing Bucket, or Plurapack JSON."),
    "export": ("x", "[FORMAT] [--forms-loss|--forms-members]", "Export portable system metadata."),
    "viewinfo": ("vi", "[SYSTEM_OR_MEMBER]",
                 "Show system or member information. With nothing after it, shows your own system."),
    "viewsystem": ("vs", "[SYSTEM]",
                   "Show a system card, then its member cards. Only matches systems; "
                   "with nothing after it, shows your own system."),
    "info": ("in", "[SYSTEM_GROUP_MEMBER_OR_FORM]",
             "Show a system, its groups, one group, a member, or a form profile. "
             "With nothing after it, shows your own system."),
    "group": (
        "g", "create|select|add|alias|avatar|banner ...",
        "Create, select, and edit the active group.",
    ),
    "viewgroup": ("vg", "GROUP",
                  "Show one group with each member's ID, color, and description."),
    "viewmembers": ("ml", "[SYSTEM]", "Show a system's member cards."),
    "viewmember": ("vm", "MEMBER", "Show one member card."),
    "deletemember": ("dm", "MEMBER", "Permanently delete an owned member."),
    "deletesystem": ("ds", "", "Start permanent system deletion."),
    "voice": ("vo", "upload MEMBER VOICE_NAME [PLAYBACK] + WAV/MP3; list|default|generic|rename|delete|settings|shortcut|shortcuts ...; off MEMBER; format MEMBER on|off [MODE]; server off|on|list [SERVER_ID]; gcs off|on|list; gc [CHAT_ID] off|on", "Manage member voices, voice shortcuts, and the servers and group chats where voice is off."),
    "voiceoff": ("of", "MEMBER", "Disable speech for a member."),
    "voiceformat": ("vf", "MEMBER on|off [MODE]", "Configure semantic speech formatting."),
}

COMMAND_SHORTCUTS = {name: details[0] for name, details in COMMAND_HELP.items()}

# Compatibility names people commonly try based on the nouns used by other
# plural proxy bots and by Plurapack's own UI.
COMMAND_ALIASES = {
    "front": ["fronter", "switch", "sw"],
    "info": ["view"],
    "voice": ["vc"],
}

PREVIOUS_EMOJI = "⬅️"
NEXT_EMOJI = "➡️"


_MEMBER_AVATAR_OPTION = re.compile(r"(?<!\S)(?:--avatar|--a)(?:\s+(\S+))?")
_PROFILE_TARGETS = {
    "--member": "member", "-m": "member", "--m": "member",
    "--form": "form", "-f": "form", "--f": "form",
    "--group": "group", "-g": "group", "--g": "group",
    "--system": "system", "-s": "system", "--s": "system",
}



def _member_creation_options(suffix: str, description: str) -> tuple[str, str, str | None]:
    """Extract the member avatar option without changing the command parser API."""
    combined = f"{suffix} {description}".strip()
    match = _MEMBER_AVATAR_OPTION.search(combined)
    if match is None:
        return suffix, description, None
    avatar = match.group(1)
    if not avatar:
        raise ValueError("The avatar option requires an image URL.")
    parsed = urllib.parse.urlsplit(avatar)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("The avatar must be a complete HTTP or HTTPS URL.")

    # A flag in the suffix position means no suffix was supplied. Otherwise,
    # only remove it from the free-form description.
    if suffix in {"--avatar", "--a"}:
        return "", description[len(avatar):].lstrip(), avatar
    cleaned_description = _MEMBER_AVATAR_OPTION.sub("", description, count=1).strip()
    return suffix, cleaned_description, avatar


def _profile_image_options(arguments: str, attached: bool = False) -> tuple[str, str | None, str | None]:
    """Parse one explicitly targeted avatar or banner update.

    With ``attached`` set, the image URL may be left out; the URL then comes back as
    ``None`` and the caller supplies the hosted URL of the attached picture.
    """
    try:
        values = shlex.split(arguments)
    except ValueError as error:
        raise ValueError(f"Invalid arguments: {error}") from error
    if not values or values[0] not in _PROFILE_TARGETS:
        raise ValueError("Choose exactly one target: --member, --form, --group, or --system.")
    target = _PROFILE_TARGETS[values[0]]
    expected = 2 if target == "system" else 3
    selector = None if target == "system" else (values[1] if len(values) > 1 else None)
    if attached and len(values) == expected - 1 and (target == "system" or selector):
        return target, selector, None
    if len(values) != expected:
        subject = "a selector and an image URL" if target != "system" else "an image URL"
        raise ValueError(f"{values[0]} requires {subject}, or attach an image to the message.")
    url = values[-1]
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("The image must be a complete HTTP or HTTPS URL.")
    return target, selector, url


def _check_profile_image_target(store: Store, account_id: str, target: str, selector: str | None) -> None:
    """Fail early, before any upload, if the chosen member, form, or system is unavailable."""
    if target == "member" and store.member_selected(account_id, selector or "") is None:
        raise PermissionError("Member not found or not owned by this account.")
    if target == "form" and store.form_selected(account_id, selector or "") is None:
        raise PermissionError("Form not found or not owned by this account.")
    if target == "group" and store.group_selected(account_id, selector or "") is None:
        raise PermissionError("Group not found or not owned by this account.")
    if target == "system" and store.system_for(account_id) is None:
        raise PermissionError("Create a system first.")


def _update_profile_image(
    store: Store, account_id: str, field: str, arguments: str, url: str | None = None
) -> tuple[str, str]:
    """Update an owned member, form, or current system image field.

    ``url`` is the hosted address of an attached picture, used when the arguments name
    a target but no URL.
    """
    target, selector, typed = _profile_image_options(arguments, attached=url is not None)
    url = typed or url
    if url is None:
        raise ValueError("Give an image URL or attach an image.")
    _check_profile_image_target(store, account_id, target, selector)
    if target == "member":
        member = store.member_selected(account_id, selector or "")
        updated = store.update_member(account_id, member.id, **{field: url})
        return updated.name, url
    if target == "form":
        form, _ = store.form_selected(account_id, selector or "")
        updated = store.update_form(account_id, form.id, **{field: url})
        return updated.display_name, url
    if target == "group":
        group = store.group_selected(account_id, selector or "")
        updated = store.update_group(account_id, group.id, **{field: url})
        return updated.name, url
    system_id = store.system_for(account_id)
    system_field = "logo" if field == "avatar" else field
    updated = store.update_system(account_id, system_id, **{system_field: url})
    return updated.display_name, url


async def _read_stoat_attachment(attachment: Any, max_bytes: int) -> bytes:
    """Read an attached picture, refusing oversized files before downloading them."""
    if (getattr(attachment, "size", 0) or 0) > max_bytes:
        raise ValueError(f"Images can be at most {max_bytes // (1024 * 1024)} MB.")
    return await attachment.read()


async def _read_url_attachment(attachment: Any, max_bytes: int) -> bytes:
    """Download an attachment by URL (Fluxer), capped at ``max_bytes``."""
    url = str(getattr(attachment, "url", ""))
    if not url.startswith(("http://", "https://")):
        raise ValueError("The attached image has no downloadable URL.")

    def download() -> bytes:
        request = urllib.request.Request(url, headers={"User-Agent": "Plurapack/image-upload"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                data = response.read(max_bytes + 1)
        except (OSError, TimeoutError) as error:
            raise ValueError("The attached image could not be downloaded.") from error
        if len(data) > max_bytes:
            raise ValueError(f"Images can be at most {max_bytes // (1024 * 1024)} MB.")
        return data

    return await asyncio.to_thread(download)


IMAGE_UPLOAD_UNAVAILABLE = (
    "Image uploads are not set up on this server, so give an image URL instead."
)


def _image_update_reply(field: str, name: str, uploaded: bool, image_host: Any) -> str:
    reply = f"Updated the {field} for **{name}**."
    return f"{reply}\n{image_host.notice}" if uploaded and image_host is not None else reply


def _configured_image_host() -> Any:
    """The optional image host, or ``None`` when unset or misconfigured."""
    try:
        return ImageHost.from_environment()
    except ValueError as error:
        _print_cli_status(f"Image uploads disabled: {error}")
        return None


async def _update_profile_image_from_message(
    store: Store, account_id: str, field: str, arguments: str, attachments: list[Any],
    image_host: Any, read_attachment: Callable[[Any, int], Awaitable[bytes]],
) -> tuple[str, str, bool]:
    """Update an image from a typed URL, or from one attached picture hosted on demand.

    Returns ``(name, url, uploaded)``; ``uploaded`` is true when the picture was sent to
    the image host, so the reply can warn that the upload is permanent.
    """
    target, selector, typed = _profile_image_options(arguments, attached=bool(attachments))
    if typed is not None:
        return (*_update_profile_image(store, account_id, field, arguments), False)
    if len(attachments) != 1:
        raise ValueError("Attach exactly one image, or give an image URL.")
    if image_host is None:
        raise ValueError(IMAGE_UPLOAD_UNAVAILABLE)
    _check_profile_image_target(store, account_id, target, selector)
    data = await read_attachment(attachments[0], image_host.max_bytes)
    try:
        hosted = await asyncio.to_thread(image_host.upload, data)
    except ImageHostError as error:
        raise ValueError(str(error)) from error
    return (*_update_profile_image(store, account_id, field, arguments, url=hosted), True)


def _help_pages(prefix: str, selector: str = "", limit: int = 1800) -> list[str]:
    """Build help from the command catalogue, within conservative chat limits."""
    selected = selector.casefold().strip()
    if selected:
        selected = next(
            (name for name, details in COMMAND_HELP.items()
             if selected == name or selected == details[0] or selected in COMMAND_ALIASES.get(name, [])),
            "",
        )
        if not selected:
            return [f"Unknown command `{selector}`. Use `{prefix}help` to list every command."]
        shortcut, usage, summary = COMMAND_HELP[selected]
        invocation = f"{prefix}{selected}{f' {usage}' if usage else ''}"
        aliases = [shortcut, *COMMAND_ALIASES.get(selected, [])]
        return [f"**{selected}** — {summary}\nUsage: `{invocation}`\nAliases: "
                + ", ".join(f"`{prefix}{alias}`" for alias in aliases)]

    alternatives = ", ".join(f"`{alt}`" for alt in ALTERNATIVE_COMMAND_PREFIXES if alt != prefix)
    heading = f"**Plurapack commands**\nUse `{prefix}help COMMAND` for details.\n"
    if alternatives:
        heading += f"{alternatives} work in place of `{prefix}` too.\n"
    lines = []
    for name, (shortcut, usage, summary) in COMMAND_HELP.items():
        invocation = f"{prefix}{name}{f' {usage}' if usage else ''}"
        lines.append(f"`{invocation}` (`{shortcut}`) — {summary}")
    pages, page = [], heading
    for line in lines:
        if len(page) + len(line) + 1 > limit:
            pages.append(page.rstrip())
            page = "**Plurapack commands (continued)**\n"
        page += line + "\n"
    pages.append(page.rstrip())
    return pages


def _lookup_not_found(store: Store, account_id: str, prefix: str,
                      what: str = "System or member") -> str:
    """Explain a failed name lookup, including the common case of an unlinked account.

    Names and aliases only search the caller's own system, so an account that is not
    connected to a system can only look things up by stable ID.
    """
    if store.system_for(str(account_id)) is None:
        return ("This account isn't connected to a system yet, so names can't be looked up. "
                f"Use `{prefix}setup` to create one, or connect it to your existing system: run "
                f"`{prefix}link` from an account that already has it, then `{prefix}verify CODE` here. "
                "Stable IDs still work.")
    return f"{what} not found. Use a name or alias from your system, or a stable ID."


def _system_not_found(selector: str) -> str:
    """Reply for viewsystem when nothing matched, with or without a selector."""
    if selector.strip():
        return "System not found. Use an exact system name or stable system ID."
    return "Your account isn't connected to a system yet. Use `p;setup` to create one, or name a system."


def _prefix_summary(prefix: str) -> str:
    """``p; (also pk;, tul;, tup;)`` for status lines: configured prefix first."""
    alternatives = [alt for alt in ALTERNATIVE_COMMAND_PREFIXES if alt != prefix]
    return f"{prefix} (also {', '.join(alternatives)})" if alternatives else prefix


def _print_cli_status(message: str) -> None:
    """Write a status line immediately for operators watching the process."""
    print(f"[Plurapack] {message}", flush=True)


# stoat.py pings every 30 seconds but waits on the WebSocket with no timeout,
# so a connection that goes quiet without closing leaves the bot running but
# deaf.  The very first connection can hang the same way before it ever
# reports in.  These limits decide when the watchdog gives up on the connection.
STOAT_CONNECT_TIMEOUT = 180.0
STOAT_READY_TIMEOUT = 90.0
STOAT_SILENCE_TIMEOUT = 150.0
STOAT_WATCHDOG_INTERVAL = 15.0


class StoatConnectionWatchdog:
    """Exit the bot when its Stoat connection stalls so the host restarts it.

    The checks run on a daemon thread rather than the bot's event loop, so the
    watchdog is already watching while the first connection is still being
    opened and keeps watching even if that loop itself gets stuck.
    """

    def __init__(
        self,
        last_pong: Callable[[], Any],
        *,
        connect_timeout: float = STOAT_CONNECT_TIMEOUT,
        ready_timeout: float = STOAT_READY_TIMEOUT,
        silence_timeout: float = STOAT_SILENCE_TIMEOUT,
        interval: float = STOAT_WATCHDOG_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        exit: Callable[[int], Any] = os._exit,
        sleep: Callable[[float], Any] = time.sleep,
    ) -> None:
        self._last_pong = last_pong
        self._connect_timeout = connect_timeout
        self._ready_timeout = ready_timeout
        self._silence_timeout = silence_timeout
        self._interval = interval
        self._clock = clock
        self._exit = exit
        self._sleep = sleep
        self._connecting_since: float | None = None
        self._connected_at: float | None = None
        self._ready = False
        self._last_activity = 0.0
        self._seen_pong: Any = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        """Begin checking in the background; calling it again does nothing."""
        with self._lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(
                target=self.run, name="plurapack-stoat-watchdog", daemon=True)
            self._thread.start()

    def connecting(self) -> None:
        """The bot is opening its first connection; time how long that takes."""
        if self._connecting_since is None:
            self._connecting_since = self._clock()
        self.start()

    def connected(self) -> None:
        self._connected_at = self._clock()
        self._ready = False
        self.start()

    def ready(self) -> None:
        self._ready = True
        self._last_activity = self._clock()

    def stall_reason(self) -> str | None:
        """Why the connection looks dead, or ``None`` while it is healthy."""
        now = self._clock()
        pong = self._last_pong()
        if pong is not None and pong != self._seen_pong:
            self._seen_pong = pong
            self._last_activity = now
        if self._connected_at is None:
            if self._connecting_since is None:
                return None
            waited = now - self._connecting_since
            if waited > self._connect_timeout:
                return f"Stoat has not connected after {waited:.0f}s"
            return None
        if not self._ready:
            waited = now - self._connected_at
            if waited > self._ready_timeout:
                return f"Stoat connected {waited:.0f}s ago but never became ready"
            return None
        silent = now - self._last_activity
        if silent > self._silence_timeout:
            return f"Stoat has not answered a heartbeat for {silent:.0f}s"
        return None

    def run(self) -> None:
        while True:
            self._sleep(self._interval)
            reason = self.stall_reason()
            if reason:
                _print_cli_status(f"{reason}; exiting so the bot restarts.")
                self._exit(1)
                return


def _register_cli_status_listeners(
    bot: Any, stoat: Any, prefix: str, watchdog: StoatConnectionWatchdog | None = None
) -> None:
    """Report the distinct WebSocket-connected and fully-ready states."""
    @bot.listen(stoat.AfterConnectEvent)
    async def connected_listener(event: Any) -> None:
        _print_cli_status("Connected to Stoat.")
        if watchdog is not None:
            watchdog.connected()

    @bot.listen(stoat.ReadyEvent)
    async def ready_listener(event: Any) -> None:
        _print_cli_status(f"Ready to use. Command prefix: {_prefix_summary(prefix)}")
        if watchdog is not None:
            watchdog.ready()


def _card_alias_line(member: Member) -> str:
    """Show a member's alias as a detail line; the card title is always their real name."""
    alias = (member.alias or "").strip()
    return f"\n**Nickname:** `{alias}`" if alias else ""


def _member_embed(sdk: Any, store: Store, member: Member) -> Any:
    """Build one portable Stoat member card; clients size embeds responsively."""
    forms = store.forms_for_member(member.id)
    default = next((form for form in forms if form.id == member.default_form_id), None)
    avatar = default.avatar if default and default.avatar else member.avatar
    form_lines = []
    for form in forms:
        marker = " ★ default" if form.id == member.default_form_id else ""
        preview = f"[▣]({form.avatar} \"{form.display_name} preview\") " if form.avatar else ""
        form_pronouns = form.pronouns if form.pronouns is not None else member.pronouns
        pronoun_note = f" — {form_pronouns}" if form_pronouns else ""
        proxy_note = f" — proxy `{form.prefix}text{form.suffix}`" if form.prefix or form.suffix else ""
        nickname_note = f" — nickname `{form.nickname}`" if form.nickname else ""
        form_lines.append(f"{preview}**{form.display_name}** (`{form.id}`){nickname_note}"
                          f"{pronoun_note}{proxy_note}{marker}")
    description = member.description or (default.soma if default else "")
    description = description or "No member description provided."
    tags = store.proxy_tags(member_id=member.id)
    proxies = ", ".join(f"`{tag.prefix}text{tag.suffix}`" for tag in tags[:5]) or "None"
    if len(tags) > 5:
        proxies += f" (+{len(tags) - 5} more)"
    description += (
        f"\n\n**ID:** `{member.id}`{_card_alias_line(member)}\n**Color:** `{member.color or 'default'}`"
        f"\n**Pronouns:** {member.pronouns or 'Not set'}"
        f"\n**Proxies:** {proxies}"
        f"\n**Default form:** {default.display_name if default else 'Member profile'}"
        f"\n**Forms:**\n" + ("\n".join(form_lines) if form_lines else "None")
    )
    return sdk.SendableEmbed(title=member.name, description=description,
                             icon_url=avatar, color=member.color)


def _system_embed(sdk: Any, system: System, member_count: int) -> Any:
    description = system.description or "No system description provided."
    description += f"\n\n**System ID:** `{system.id}`\n**Members:** {member_count}"
    return sdk.SendableEmbed(title=system.display_name, description=description,
                             icon_url=system.logo)


def _profile_banner(value: System | Group | Member | tuple[Any, Member]) -> str | None:
    """Return the banner URL of an ``info`` result, if it has one.

    Banners are not part of the card. The embed ``media`` field is read by Stoat as an
    uploaded file ID (a URL there fails with NotFound), and the client's text renderer
    drops Markdown images, so neither can show a linked banner. A plain link in a message
    is previewed as an image by Stoat itself, with nothing uploaded, so ``info`` posts the
    URL as a short follow-up message under the card. ``viewinfo`` and ``viewmember`` do
    the same, and group results post the group's banner after its cards.
    """
    if isinstance(value, tuple):
        form, member = value
        return form.banner or member.banner
    return value.banner


def form_nickname_reply(form: Any, prefix: str) -> str:
    """Confirm a form nickname change on either chat platform."""
    if not form.nickname:
        return f"Nickname for form **{form.display_name}** is cleared."
    return (f"Nickname for form **{form.display_name}** is `{form.nickname}`. "
            f"Use it anywhere a form is accepted, like `{prefix}front {form.nickname}`; "
            "the full form name still shows on proxies.")


def _profile_embed(sdk: Any, store: Store, value: System | Member | tuple[Any, Member]) -> Any:
    """Build the compact, common profile requested by the ``info`` command."""
    if isinstance(value, System):
        return sdk.SendableEmbed(
            title=value.display_name,
            description=(value.description or "No description provided.") + f"\n\n**ID:** `{value.id}`",
            icon_url=value.logo,
        )
    if isinstance(value, tuple):
        form, member = value
        tags = store.proxy_tags(form_id=form.id)[:3]
        name, identifier, avatar, pronouns, description = (
            form.display_name, form.id, form.avatar or member.avatar,
            form.pronouns if form.pronouns is not None else member.pronouns,
            form.soma or member.description,
        )
    else:
        member = value
        tags = store.proxy_tags(member_id=member.id)[:3]
        name, identifier, avatar, pronouns, description = (
            member.name, member.id, member.avatar, member.pronouns, member.description,
        )
    proxies = ", ".join(f"`{tag.prefix}text{tag.suffix}`" for tag in tags) or "None"
    alias_line = "" if isinstance(value, tuple) else _card_alias_line(member)
    body = (description or "No description provided.") + (
        f"\n\n**ID:** `{identifier}`{alias_line}\n**Pronouns:** {pronouns or 'Not set'}\n**Proxies:** {proxies}"
    )
    if isinstance(value, tuple) and value[0].nickname:
        body += f"\n**Nickname:** `{value[0].nickname}`"
    return sdk.SendableEmbed(title=name, description=body, icon_url=avatar)


def _group_embed(sdk: Any, store: Store, group: Group) -> Any:
    """Build a group card whose member details stay inside the expandable embed."""
    member_lines = []
    for member in store.public_group_members(group.id):
        tags = store.proxy_tags(member_id=member.id)
        proxies = ", ".join(f"`{tag.prefix}text{tag.suffix}`" for tag in tags) or "None"
        member_lines.append(
            f"**{member.name}** (`{member.id}`)\n"
            f"Pronouns: {member.pronouns or 'Not set'}\nProxies: {proxies}"
        )
    description = f"**Group ID:** `{group.id}`\n\n**Members:**\n"
    description += "\n\n".join(member_lines) if member_lines else "None"
    return sdk.SendableEmbed(title=group.name, description=description, icon_url=group.avatar)


_GROUP_DESCRIPTION_LIMIT = 1100


def _group_member_detail(store: Store, member: Member) -> str:
    """Describe one group member for ``viewgroup`` (shared by Stoat and Fluxer)."""
    tags = store.proxy_tags(member_id=member.id)
    # A member can have up to 100 proxy tags; keep each card within Stoat's size limit.
    proxies = ", ".join(f"`{tag.prefix}text{tag.suffix}`" for tag in tags[:5]) or "None"
    if len(tags) > 5:
        proxies += f" (+{len(tags) - 5} more)"
    description = member.description or "No description provided."
    if len(description) > _GROUP_DESCRIPTION_LIMIT:
        description = description[:_GROUP_DESCRIPTION_LIMIT - 1].rstrip() + "…"
    return (
        f"**ID:** `{member.id}`{_card_alias_line(member)}\n**Color:** `{member.color or 'default'}`\n"
        f"**Pronouns:** {member.pronouns or 'Not set'}\n**Proxies:** {proxies}\n\n{description}"
    )


def _group_detail_embeds(sdk: Any, store: Store, group: Group) -> list[Any]:
    """Build a group header plus one colored card per member for ``viewgroup``."""
    members = store.public_group_members(group.id)
    header = sdk.SendableEmbed(
        title=group.name,
        description=f"**Group ID:** `{group.id}`\n**Alias:** `{group.alias}`\n**Members:** {len(members)}",
        icon_url=group.avatar,
    )
    cards = [
        sdk.SendableEmbed(title=member.name, description=_group_member_detail(store, member),
                          icon_url=member.avatar, color=member.color)
        for member in members
    ]
    return [header, *cards]


# Stoat rejects a message (PayloadTooLarge) when the text of all its embeds
# together is too long, so pages are packed by total description length, not
# only by embed count. Stay safely under the 2000-character message limit.
_STOAT_PAGE_TEXT_BUDGET = 1800
_STOAT_PAGE_EMBED_LIMIT = 10


def _pack_embed_pages(embeds: list[Any], max_embeds: int = _STOAT_PAGE_EMBED_LIMIT) -> list[list[Any]]:
    """Group embeds into pages that fit Stoat's per-message size limits."""
    pages: list[list[Any]] = []
    page: list[Any] = []
    used = 0
    for embed in embeds:
        size = len(embed.description or "")
        if page and (used + size > _STOAT_PAGE_TEXT_BUDGET or len(page) >= max_embeds):
            pages.append(page)
            page, used = [], 0
        page.append(embed)
        used += size
    if page:
        pages.append(page)
    return pages


def _resolve_group(store: Store, account_id: str, selector: str) -> Group | None:
    """Resolve only groups: stable IDs globally, names and aliases locally."""
    selector = selector.strip()
    return store.public_group_by_id(selector) or store.group_selected(account_id, selector)


def _group_embeds(sdk: Any, store: Store, group: Group) -> list[Any]:
    """Like ``_group_embed`` but continues onto more embeds for big groups, since
    Stoat rejects a message whose embed text is too long."""
    member_lines = []
    for member in store.public_group_members(group.id):
        tags = store.proxy_tags(member_id=member.id)
        proxies = ", ".join(f"`{tag.prefix}text{tag.suffix}`" for tag in tags[:5]) or "None"
        if len(tags) > 5:
            proxies += f" (+{len(tags) - 5} more)"
        member_lines.append(
            f"**{member.name}** (`{member.id}`)\n"
            f"Pronouns: {member.pronouns or 'Not set'}\nProxies: {proxies}"
        )
    chunks, current = [], ""
    for line in member_lines:
        if current and len(current) + len(line) + 2 > _STOAT_PAGE_TEXT_BUDGET - 200:
            chunks.append(current)
            current = ""
        current += ("\n\n" if current else "") + line
    chunks.append(current or "None")
    embeds = []
    for index, chunk in enumerate(chunks):
        head = f"**Group ID:** `{group.id}`\n\n**Members:**\n" if index == 0 else ""
        embeds.append(sdk.SendableEmbed(
            title=group.name if index == 0 else f"{group.name} (continued)",
            description=head + chunk, icon_url=group.avatar if index == 0 else None))
    return embeds


def _install_voice_attachment(attachment: Any, reference_dir: Path, max_bytes: int = 25 * 1024 * 1024) -> str:
    """Download and atomically install a WAV/MP3 attachment as a validated WAV."""
    filename = str(getattr(attachment, "filename", getattr(attachment, "name", "reference")))
    extension = Path(filename).suffix.casefold()
    if extension not in {".wav", ".mp3"}:
        raise ValueError("Voice reference must be a WAV or MP3 attachment.")
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(filename).stem).strip(".-") or "reference"
    target_name = safe_stem[:80] + ".wav"
    url = str(getattr(attachment, "url", ""))
    if not url.startswith(("http://", "https://")):
        raise ValueError("The attached voice reference has no downloadable URL.")
    reference_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=reference_dir) as workspace:
        source = Path(workspace) / ("source" + extension)
        request = urllib.request.Request(url, headers={"User-Agent": "Plurapack/voice-upload"})
        with urllib.request.urlopen(request, timeout=30) as response, source.open("wb") as output:
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError("Voice reference must be no larger than 25 MiB.")
            output.write(data)
        converted = Path(workspace) / "converted.wav"
        if extension == ".mp3":
            if shutil.which("ffmpeg") is None:
                raise ValueError("MP3 conversion requires ffmpeg on the bot host.")
            result = subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-i", str(source), "-ac", "1", "-ar", "24000", str(converted)],
                capture_output=True, timeout=60,
            )
            if result.returncode:
                raise ValueError("The MP3 attachment could not be converted to WAV.")
        else:
            converted = source
        try:
            with wave.open(str(converted), "rb") as audio:
                if audio.getnframes() < 1:
                    raise ValueError("Voice reference contains no audio.")
        except (wave.Error, EOFError) as error:
            raise ValueError("The attachment is not valid audio.") from error
        temporary_target = reference_dir / (target_name + ".new")
        shutil.copyfile(converted, temporary_target)
        os.replace(temporary_target, reference_dir / target_name)
        return target_name


def _download_voice_attachment(attachment: Any, max_bytes: int = 25 * 1024 * 1024) -> bytes:
    """Download WAV/MP3 bytes and normalize MP3 to WAV without retaining its name."""
    filename = str(getattr(attachment, "filename", getattr(attachment, "name", "reference")))
    extension = Path(filename).suffix.casefold()
    if extension not in {".wav", ".mp3"}:
        raise ValueError("Voice reference must be a WAV or MP3 attachment.")
    url = str(getattr(attachment, "url", ""))
    if not url.startswith(("http://", "https://")):
        raise ValueError("The attached voice reference has no downloadable URL.")
    request = urllib.request.Request(url, headers={"User-Agent": "Plurapack/voice-upload"})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Voice reference exceeds the configured maximum size.")
    if extension == ".mp3":
        if shutil.which("ffmpeg") is None:
            raise ValueError("MP3 conversion requires ffmpeg on the bot host.")
        with tempfile.TemporaryDirectory() as directory:
            source, target = Path(directory) / "source.mp3", Path(directory) / "voice.wav"
            source.write_bytes(data)
            result = subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-i", str(source), "-ac", "1", "-ar", "24000", str(target)],
                capture_output=True, timeout=60)
            if result.returncode:
                raise ValueError("The MP3 attachment could not be converted to WAV.")
            data = target.read_bytes()
            if len(data) > max_bytes:
                raise ValueError("Converted voice reference exceeds the configured maximum size.")
    return data


class StoatDependencyError(RuntimeError):
    """Raised when the bot is launched without the Stoat SDK installed."""


AUTOPROXY_FOLLOW_FRONT = {"on", "front"}


def _autoproxy_selector(selector: str) -> str | None:
    """Map ``off`` to ``None``; other values are member selectors or follow keywords."""
    return None if selector.casefold() == "off" else selector


def _autoproxy_reply(configured: Any) -> str:
    """Describe autoproxy, including when it is following the front."""
    if configured.autofront:
        if configured.member:
            return (f"Autoproxy is On and following the front. It is proxying as "
                    f"**{configured.member.name}** (`{configured.member.id}`) and will switch "
                    "when the front changes.")
        return ("Autoproxy is On and following the front. Nobody is fronting yet, so it "
                "will start with the next front switch.")
    if configured.member:
        return f"Autoproxy is On for **{configured.member.name}** (`{configured.member.id}`)."
    return "Autoproxy is Off."


def _autofront_reply(configured: Any) -> str:
    """Describe autofront after it is switched on or off."""
    if not configured.autofront:
        detail = (f" Autoproxy stays on **{configured.member.name}**." if configured.member
                  else "")
        return f"Autofront is Off.{detail}"
    if configured.member:
        return (f"Autofront is On. Autoproxy is now **{configured.member.name}** and will "
                "follow whoever is fronting.")
    return ("Autofront is On. Nobody is fronting yet, so autoproxy will follow the next "
            "front switch.")


def _voice_server_reply(store: Store, account_id: str, parts: list[str],
                        current_server_id: str | None, prefix: str) -> str:
    """Handle `voice server off|on|list [SERVER_ID]` for both chat platforms."""
    usage = f"Use `{prefix}voice server off|on [SERVER_ID]` or `{prefix}voice server list`."
    action = parts[0].casefold() if parts else ""
    if action == "list" and len(parts) == 1:
        servers = store.voice_muted_servers(account_id)
        if not servers:
            return "Voice is on in every server."
        return "Voice is off in these servers:\n" + "\n".join(
            f"• `{server}`{' (this server)' if server == current_server_id else ''}" for server in servers)
    if action not in {"off", "on"} or len(parts) > 2:
        return usage
    server_id = parts[1] if len(parts) == 2 else current_server_id
    if not server_id:
        return f"Use this in a server, or give its ID: `{prefix}voice server {action} SERVER_ID`."
    changed = store.set_voice_server_muted(account_id, str(server_id), action == "off")
    where = "this server" if server_id == current_server_id else f"server `{server_id}`"
    if action == "off":
        return f"Voice is {'now' if changed else 'already'} off in {where}. Proxies there stay silent for every member."
    return f"Voice is {'now' if changed else 'already'} on in {where}."


def _voice_off_or_format_reply(store: Store, account_id: str, arguments: str, prefix: str) -> str:
    """Handle `voice off MEMBER` and `voice format MEMBER on|off [MODE]`.

    These are the same as the separate `voiceoff` and `voiceformat` commands, so
    `p;vc off`/`p;vc format` work through the short voice command too.
    """
    try:
        parts = shlex.split(arguments)
    except ValueError as error:
        return str(error)
    action = parts.pop(0).casefold() if parts else ""
    if action == "off":
        if len(parts) != 1:
            return f"Use `{prefix}voice off MEMBER` (quote names containing spaces)."
        configured = store.configure_voice(account_id, parts[0], None, "{}", "off")
        return f"Voice for **{configured.name}** is Off."
    if not 1 <= len(parts) <= 3:
        return f"Use `{prefix}voice format MEMBER on|off [mumble|normal|omit|whisper]`."
    enabled = parts[1].casefold() if len(parts) > 1 else "on"
    if enabled not in {"on", "off"}:
        return "Formatting must be on or off."
    strikethrough = parts[2].casefold() if len(parts) > 2 else "normal"
    configured = store.configure_speech_formatting(account_id, parts[0], enabled == "on", strikethrough)
    state = "On" if configured.speech_formatting else "Off"
    return (f"Speech formatting for **{configured.name}** is {state}; crossed-out text is "
            f"`{configured.strikethrough_speech}`.")


VOICE_OFF_OR_FORMAT_WORDS = {"off", "format"}


ALL_GROUP_CHATS_WORDS = {"groupchats", "gcs"}
ONE_GROUP_CHAT_WORDS = {"groupchat", "gc"}
GROUP_CHAT_WORDS = ALL_GROUP_CHATS_WORDS | ONE_GROUP_CHAT_WORDS


def _voice_group_chat_reply(store: Store, account_id: str, words: list[str],
                            current_group_chat_id: str | None, prefix: str) -> str:
    """Handle the group chat voice switches for both chat platforms.

    ``voice groupchats|gcs off|on|list`` covers every group chat.
    ``voice groupchat|gc [CHAT_ID] off|on`` covers one group chat: the one
    given by ID, or the one the command was sent in.
    """
    scope = words[0].casefold() if words else ""
    parts = words[1:]
    usage = (f"Use `{prefix}voice gcs off|on` for every group chat, "
             f"`{prefix}voice gc [CHAT_ID] off|on` for this group chat or one by ID, "
             f"or `{prefix}voice gcs list`.")
    if scope not in GROUP_CHAT_WORDS:
        return usage
    if len(parts) == 1 and parts[0].casefold() == "list":
        chats = store.voice_muted_group_chats(account_id)
        if not chats:
            return "Voice is on in every group chat."
        if chats[0] == "*":
            return "Voice is off in every group chat."
        return "Voice is off in these group chats:\n" + "\n".join(
            f"• `{chat}`{' (this group chat)' if chat == current_group_chat_id else ''}" for chat in chats)
    if not parts or parts[-1].casefold() not in {"off", "on"}:
        return usage
    action = parts[-1].casefold()
    if scope in ALL_GROUP_CHATS_WORDS:
        if len(parts) != 1:
            return usage
        changed = store.set_voice_group_chat_muted(account_id, "*", action == "off")
        if action == "off":
            return (f"Voice is {'now' if changed else 'already'} off in every group chat. "
                    "Proxies there stay silent for every member.")
        return f"Voice is {'now' if changed else 'already'} on in every group chat."
    if len(parts) > 2 or (len(parts) == 2 and parts[0].casefold() in {"off", "on", "list"}):
        return usage
    target = parts[0] if len(parts) == 2 else current_group_chat_id
    if not target:
        return (f"Use `{prefix}voice gc {action}` inside a group chat, or give its ID: "
                f"`{prefix}voice gc CHAT_ID {action}`.")
    if action == "on" and "*" in store.voice_muted_group_chats(account_id):
        return (f"Voice is off in every group chat. Use `{prefix}voice gcs on` to turn it back on "
                "everywhere first.")
    changed = store.set_voice_group_chat_muted(account_id, target, action == "off")
    where = "this group chat" if target == current_group_chat_id else f"group chat `{target}`"
    if action == "off":
        return f"Voice is {'now' if changed else 'already'} off in {where}. Proxies there stay silent for every member."
    return f"Voice is {'now' if changed else 'already'} on in {where}."


def _load_stoat() -> tuple[Any, Any]:
    """Load the runtime adapter only when a bot is being created."""
    if importlib.util.find_spec("stoat") is None:
        raise StoatDependencyError(STOAT_INSTALL_MESSAGE)

    stoat = importlib.import_module("stoat")
    commands = importlib.import_module("stoat.ext.commands")
    return stoat, commands


def _is_group_channel(channel: Any, sdk: Any) -> bool:
    """Return whether *channel* is the SDK's explicit group-DM model."""
    group_channel = getattr(sdk, "GroupChannel", None)
    return group_channel is not None and isinstance(channel, group_channel)


async def _is_private_stoat_channel(ctx: Any, sdk: Any) -> bool:
    """Return whether a command came from a one-to-one DM, failing closed when unsure."""
    private_types = tuple(kind for kind in (getattr(sdk, "DMChannel", None),
                                            getattr(sdk, "SavedMessagesChannel", None)) if kind)
    channel = getattr(ctx, "channel", None)
    base_channel = getattr(sdk, "BaseChannel", None)
    if channel is not None and base_channel is not None and not isinstance(channel, base_channel):
        try:
            channel = await ctx.bot.fetch_channel(channel.id)
        except Exception:
            return False
    return bool(private_types) and isinstance(channel, private_types)


def _stoat_server_id(message: Any) -> str | None:
    """Return the server a Stoat message was sent in; Stoat keeps it on the channel."""
    server_id = getattr(message, "server_id", None)
    if server_id:
        return str(server_id)
    get_server = getattr(message, "get_server", None)
    if callable(get_server):
        try:
            return get_server()[1] or None
        except Exception:
            return None
    return None


def _stoat_group_chat_id(message: Any, sdk: Any) -> str | None:
    """Return the channel ID when a Stoat message was sent in a group chat."""
    get_channel = getattr(message, "get_channel", None)
    if sdk is None or not callable(get_channel):
        return None
    try:
        channel = get_channel()
    except Exception:
        return None
    return str(message.channel_id) if _is_group_channel(channel, sdk) else None


def _incoming_from_stoat_message(message: Any, author: Any, sdk: Any = None) -> Incoming:
    """Translate a Stoat message into the platform-neutral proxy model."""
    reply_id = None
    if message.replies:
        reply = message.replies[0]
        reply_id = reply if isinstance(reply, str) else getattr(reply, "id", None)
    return Incoming(
        message.id,
        message.channel_id,
        author.id,
        message.content,
        bool(getattr(author, "bot", None)),
        reply_id,
        _stoat_server_id(message),
        _stoat_group_chat_id(message, sdk) is not None,
    )


async def _stoat_author_name(message: Any, state: Any) -> str | None:
    """Name shown for a Stoat message: its proxy name, nickname or display name."""
    masquerade = getattr(message, "masquerade", None)
    masked = getattr(masquerade, "name", None) if masquerade else None
    if isinstance(masked, str) and masked.strip():
        return masked
    author = None
    get_author = getattr(message, "get_author", None)
    if callable(get_author):
        try:
            author = get_author()
        except Exception:
            author = None
    if author is None:
        author_id = getattr(message, "author_id", None)
        if author_id:
            try:
                author = await state.http.get_user(author_id)
            except Exception:
                author = None
    for attribute in ("nick", "display_name", "name"):
        value = getattr(author, attribute, None)
        if isinstance(value, str) and value.strip():
            return value
    return None


@dataclass
class StoatPlatform:
    messages: dict[str, Any]
    state: Any
    sdk: Any

    async def send_proxy(self, incoming: Incoming, member: Member, content: str) -> str:
        source = self.messages[incoming.id]
        channel = source.get_channel()
        if channel is None:
            raise RuntimeError("Source channel is unavailable; the original was preserved.")
        extra: dict[str, Any] = {}
        quote = await self._reply_quote(incoming, member)
        if quote is not None:
            extra["embeds"] = [self.sdk.SendableEmbed(
                title=quote.title, description=quote.description, color=quote.color,
            )]
        posted = await channel.send(
            markdown_to_stoat_subtext(content),
            masquerade=self.sdk.MessageMasquerade(
                name=_stoat_presentation_name(member.name),
                avatar=member.avatar,
                color=None if _is_group_channel(channel, self.sdk) else member.color,
            ),
            **extra,
        )
        return posted.id

    async def _reply_quote(self, incoming: Incoming, member: Member) -> ReplyQuote | None:
        """Quote the message being replied to; a failed lookup never blocks the proxy."""
        if not incoming.reply_to_id:
            return None
        try:
            replied = await self.state.http.get_message(incoming.channel_id, incoming.reply_to_id)
            author = await _stoat_author_name(replied, self.state)
            attachments = getattr(replied, "attachments", None) or getattr(
                replied, "internal_attachments", None)
            return reply_quote(author, getattr(replied, "content", None),
                               getattr(member, "color", None), bool(attachments))
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Could not quote replied-to message (%s)", type(error).__name__)
            return None

    async def delete_source(self, incoming: Incoming) -> bool:
        source = self.messages[incoming.id]
        channel = source.get_channel()
        try:
            await source.delete()
        except self.sdk.Forbidden as error:
            # Group DMs normally grant Masquerade but not ManageMessages. The
            # already-recorded proxy must survive that expected denial.
            if (
                _is_group_channel(channel, self.sdk)
                and getattr(error, "type", None) == "MissingPermission"
            ):
                return False
            raise
        self.messages.pop(incoming.id, None)
        return True

    async def edit_proxy(self, channel_id: str, proxy_id: str, content: str) -> None:
        await self.state.http.edit_message(channel_id, proxy_id, content=markdown_to_stoat_subtext(content))

    async def delete_proxy(self, channel_id: str, proxy_id: str) -> None:
        await self.state.http.delete_message(channel_id, proxy_id)

    async def send_reproxy(self, incoming: Incoming, proxy_id: str, member: Member) -> str:
        old = await self.state.http.get_message(incoming.channel_id, proxy_id)
        channel = self.messages[incoming.id].get_channel()
        if channel is None:
            raise RuntimeError("Proxy channel is unavailable; the original was preserved.")
        extra: dict[str, Any] = {}
        quote = carried_reply_quote(
            getattr(old, "internal_embeds", None) or getattr(old, "embeds", None),
            getattr(member, "color", None),
        )
        if quote is not None:
            extra["embeds"] = [self.sdk.SendableEmbed(
                title=quote.title, description=quote.description, color=quote.color,
            )]
        posted = await channel.send(
            old.content,
            masquerade=self.sdk.MessageMasquerade(
                name=_stoat_presentation_name(member.name),
                avatar=member.avatar,
                color=None if _is_group_channel(channel, self.sdk) else member.color,
            ),
            **extra,
        )
        return posted.id

    async def proxy_content(self, channel_id: str, proxy_id: str) -> str:
        # Hand back the "-# text" the member wrote, not the math Stoat was sent.
        return stoat_subtext_to_markdown((await self.state.http.get_message(channel_id, proxy_id)).content)

    async def deliver_speech(self, channel_id: str, proxy_message_id: str, audio: bytes) -> None:
        """Upload speech through persistent state, never the event-scoped message map."""
        channel = self.state.get_channel(channel_id)
        safe_id = "".join(character for character in proxy_message_id if character.isalnum() or character in "-_")[:48]
        filename = f"speech-{safe_id or 'proxy'}.wav"
        await channel.send(attachments=[(filename, audio)], replies=[self.sdk.Reply(proxy_message_id)])


def _plurapack_bot_class(commands: Any) -> type:
    """Build the bot subclass after the optional Stoat dependency is loaded."""
    class PlurapackBot(commands.Bot):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.speech_queue: SpeechQueue | None = None
            self.speech_worker_count = 0
            self._speech_tasks: list[asyncio.Task[None]] = []

        async def setup_hook(self) -> None:
            await super().setup_hook()
            if self.speech_queue:
                self._speech_tasks = [
                    asyncio.create_task(speech_worker(self.speech_queue), name=f"speech-{index}")
                    for index in range(self.speech_worker_count)
                ]

        async def close(self, **kwargs: Any) -> None:
            for task in self._speech_tasks:
                task.cancel()
            if self._speech_tasks:
                await asyncio.gather(*self._speech_tasks, return_exceptions=True)
            self._speech_tasks.clear()
            await super().close(**kwargs)

        async def on_command_error(self, event: Any, /) -> None:
            """Turn ordinary command mistakes into useful chat responses."""
            error = event.error
            ctx = event.context
            if isinstance(error, commands.MissingRequiredArgument):
                await ctx.send(
                    f"Missing required argument `{error.parameter.name}`. "
                    f"Use `{ctx.prefix}help {ctx.command.qualified_name}` for usage."
                )
                return
            if isinstance(error, commands.CommandNotFound):
                await ctx.send(
                    f"Command not found. Use `{ctx.prefix}help` to see available commands."
                )
                return
            await super().on_command_error(event)

    return PlurapackBot


def _positive_environment_integer(name: str, default: int, maximum: int) -> int:
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer.") from error
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}.")
    return value


def create_bot(prefix: str, database: str) -> Any:
    stoat, commands = _load_stoat()
    bot_class = _plurapack_bot_class(commands)
    bot = bot_class(command_prefix=command_prefixes(prefix), description="Plural communication proxy")
    store = Store(database)
    voice_max_seconds = resolve_voice_max_reference_seconds()
    try:
        voice_service = VoiceService(store, ForgejoVoiceStorage.configured(),
            _positive_environment_integer("VOICE_MAX_UPLOAD_BYTES", 25 * 1024 * 1024, 1024 * 1024 * 1024),
            voice_max_seconds)
    except ValueError:
        voice_service = None
    platform = StoatPlatform({}, bot.state, stoat)
    speech_queue = None
    tts_url = os.environ.get("PLURAPACK_TTS_URL")
    if tts_url:
        queue_limit = _positive_environment_integer("PLURAPACK_TTS_QUEUE_LIMIT", 8, 1000)
        bot.speech_worker_count = _positive_environment_integer("PLURAPACK_TTS_WORKERS", 1, 4)
        browser_audio = BrowserAudioStore.configured(database)
        speech_queue = SpeechQueue(
            ChatterboxBackend(tts_url, voice_service=voice_service),
            lambda job, audio: platform.deliver_speech(
                job.channel_id, job.proxy_message_id, audio),
            queue_limit,
            lambda job, audio: browser_audio.publish(
                job.account_id, job.proxy_message_id, job.generation, audio),
            browser_audio.invalidate,
        )
        bot.speech_queue = speech_queue
    service = ProxyService(store, platform, prefix, speech_queue)
    login_service = LoginService(store)
    watchdog = StoatConnectionWatchdog(lambda: getattr(bot.shard, "last_pong_at", None))
    _register_cli_status_listeners(bot, stoat, prefix, watchdog)
    bot.connection_watchdog = watchdog
    # These controls are intentionally ephemeral: restarting the bot closes old
    # pagers and invalidates outstanding destructive confirmations.
    info_pages: dict[str, tuple[str, str, list[list[Any]], int]] = {}
    delete_confirmations: dict[str, tuple[str, str]] = {}

    async def send_pages(ctx: commands.Context, pages: list[list[Any]]) -> None:
        posted = await ctx.send(embeds=pages[0])
        if len(pages) > 1:
            info_pages[posted.id] = (ctx.author.id, posted.channel_id, pages, 0)
            reactions = (
                os.environ.get("PLURAPACK_PREVIOUS_EMOJI_ID") or PREVIOUS_EMOJI,
                os.environ.get("PLURAPACK_NEXT_EMOJI_ID") or NEXT_EMOJI,
            )
            for emoji in reactions:
                await bot.state.http.add_reaction_to_message(posted.channel_id, posted.id, emoji)

    @bot.command(aliases=[COMMAND_SHORTCUTS["help"]])
    async def help(ctx: commands.Context, *, command_name: str = "") -> None:
        """List all current commands or explain one command in detail."""
        for page in _help_pages(prefix, command_name):
            await ctx.send(page)

    @bot.command(aliases=[COMMAND_SHORTCUTS["login"]])
    async def login(ctx: commands.Context, code: str) -> None:
        """Prove dashboard identity using the authenticated message author."""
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

    @bot.command(aliases=[COMMAND_SHORTCUTS["setup"]])
    async def setup(ctx: commands.Context, name: str = "My system", *, description: str = "") -> None:
        try:
            system_id = store.create_system(ctx.author.id, name, description)
        except ValueError as error:
            await ctx.send(str(error))
            return
        await ctx.send(
            f"System `{system_id}` is ready. Origins, diagnoses, and proof are never required. "
            f"Voice playback defaults to Off. Add a member with `{prefix}member Name [text]`."
        )

    @bot.command(aliases=[COMMAND_SHORTCUTS["member"]])
    async def member(ctx: commands.Context, name: str, member_prefix: str, suffix: str = "", *,
                     description: str = "") -> None:
        try:
            suffix, description, avatar = _member_creation_options(suffix, description)
            member_prefix, suffix = proxy_tag_arguments(member_prefix, suffix)
            created = store.add_member(
                ctx.author.id, name, member_prefix, suffix, description, avatar=avatar
            )
        except (PermissionError, ValueError, VoiceStorageError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"Added **{created.name}** (`{created.id}`); voice is Off.")

    image_host = _configured_image_host()

    async def update_image(ctx: commands.Context, field: str, arguments: str) -> None:
        attachments = list(getattr(ctx.message, "attachments", ()) or ())
        try:
            name, _, uploaded = await _update_profile_image_from_message(
                store, str(ctx.author.id), field, arguments, attachments, image_host,
                _read_stoat_attachment)
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(_image_update_reply(field, name, uploaded, image_host))

    @bot.command(aliases=[COMMAND_SHORTCUTS["avatar"]])
    async def avatar(ctx: commands.Context, *, arguments: str = "") -> None:
        await update_image(ctx, "avatar", arguments)

    @bot.command(aliases=[COMMAND_SHORTCUTS["banner"]])
    async def banner(ctx: commands.Context, *, arguments: str = "") -> None:
        await update_image(ctx, "banner", arguments)

    @bot.command(aliases=[COMMAND_SHORTCUTS["deletemember"]])
    async def deletemember(ctx: commands.Context, *, selector: str) -> None:
        try:
            member = store.member_selected(ctx.author.id, selector)
            if member and store.member_voices(member.id):
                if voice_service is None: raise VoiceStorageError("Custom voice storage is unavailable.")
                deleted = voice_service.delete_member(str(ctx.author.id), member.id)
            else:
                deleted = store.delete_member(ctx.author.id, selector)
        except (PermissionError, VoiceStorageError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"Deleted **{deleted.name}** (`{deleted.id}`) and all of their forms and records.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["deletesystem"]])
    async def deletesystem(ctx: commands.Context) -> None:
        system_id = store.system_for(ctx.author.id)
        if system_id is None:
            await ctx.send("Create a system first.")
            return
        posted = await ctx.send(
            "⚠️ **Permanent system deletion**\n"
            "This erases the system, every member and form, linked owners, settings, links, and proxy records. "
            f"Use `{prefix}export plurapack` first if you may need a private JSON backup.\n\n"
            f"To confirm, **reply to this message** with the system ID exactly: `{system_id}`"
        )
        delete_confirmations[posted.id] = (ctx.author.id, system_id)

    def selected_system(account_id: str, selector: str | None) -> System | None:
        return store.viewable_system_selected(str(account_id), selector)

    async def send_banner(ctx: commands.Context,
                          value: System | Group | Member | tuple[Any, Member]) -> None:
        """Post a profile's banner link under its card; Stoat previews it as an image."""
        banner = _profile_banner(value)
        if banner:
            await ctx.send(banner)

    async def send_system(ctx: commands.Context, system: System) -> None:
        """Post a system card with its member cards as later pages, then its banner."""
        members = store.members_for_system(system.id)
        pages = [[_system_embed(stoat, system, len(members))]]
        pages.extend(_pack_embed_pages(
            [_member_embed(stoat, store, member) for member in members], max_embeds=2))
        await send_pages(ctx, pages)  # one message; members are later pages
        await send_banner(ctx, system)

    @bot.command(aliases=[COMMAND_SHORTCUTS["viewinfo"]])
    async def viewinfo(ctx: commands.Context, *, selector: str = "") -> None:
        try:
            system = selected_system(ctx.author.id, selector or None)
            if system:
                await send_system(ctx, system)
                return
            member_value = store.viewable_member_selected(str(ctx.author.id), selector)
        except ValueError as error:
            await ctx.send(str(error))
            return
        if member_value is None:
            await ctx.send(_lookup_not_found(store, ctx.author.id, prefix))
            return
        await send_pages(ctx, [[_member_embed(stoat, store, member_value)]])
        await send_banner(ctx, member_value)

    @bot.command(aliases=[COMMAND_SHORTCUTS["viewsystem"]])
    async def viewsystem(ctx: commands.Context, *, system_selector: str = "") -> None:
        """Like viewinfo, but never falls back to a member."""
        try:
            system = selected_system(ctx.author.id, system_selector or None)
        except ValueError as error:
            await ctx.send(str(error))
            return
        if system is None:
            await ctx.send(_system_not_found(system_selector))
            return
        await send_system(ctx, system)

    @bot.command(aliases=[COMMAND_SHORTCUTS["viewmembers"]])
    async def viewmembers(ctx: commands.Context, *, system_selector: str = "") -> None:
        try:
            system = selected_system(ctx.author.id, system_selector or None)
        except ValueError as error:
            await ctx.send(str(error))
            return
        if system is None:
            await ctx.send("System not found. Use an exact name or stable ID.")
            return
        members = store.members_for_system(system.id)
        if not members:
            await ctx.send(f"**{system.display_name}** has no members.")
            return
        await send_pages(ctx, _pack_embed_pages(
            [_member_embed(stoat, store, member) for member in members], max_embeds=2))

    @bot.command(aliases=[COMMAND_SHORTCUTS["viewmember"]])
    async def viewmember(ctx: commands.Context, *, selector: str) -> None:
        try:
            selected = store.viewable_member_selected(str(ctx.author.id), selector)
        except ValueError as error:
            await ctx.send(str(error))
            return
        if selected is None:
            await ctx.send(_lookup_not_found(store, ctx.author.id, prefix, "Member"))
            return
        await send_pages(ctx, [[_member_embed(stoat, store, selected)]])
        await send_banner(ctx, selected)

    @bot.command(aliases=[COMMAND_SHORTCUTS["info"], *COMMAND_ALIASES["info"]])
    async def info(ctx: commands.Context, *, selector: str = "") -> None:
        """Show a system, group, member, or form selected by name, nickname, alias, or ID.

        With nothing after it, shows your own system.
        """
        try:
            value = (store.public_info_selected(str(ctx.author.id), selector) if selector.strip()
                     else store.viewable_system_selected(str(ctx.author.id), None))
        except ValueError as error:
            await ctx.send(str(error))
            return
        if value is None:
            await ctx.send(_lookup_not_found(store, ctx.author.id, prefix,
                                             "System, group, member, or form"))
            return
        if isinstance(value, Group):
            await send_pages(ctx, _pack_embed_pages(_group_embeds(stoat, store, value)))
            await send_banner(ctx, value)
            return
        if isinstance(value, System):
            embeds = [_profile_embed(stoat, store, value)]
            for group in store.groups_for_system(value.id):
                embeds.extend(_group_embeds(stoat, store, group))
            # Stoat limits both the embed count and their combined text per message.
            await send_pages(ctx, _pack_embed_pages(embeds))
        else:
            await ctx.send(embeds=[_profile_embed(stoat, store, value)])
        await send_banner(ctx, value)

    @bot.command(aliases=[COMMAND_SHORTCUTS["viewgroup"]])
    async def viewgroup(ctx: commands.Context, *, selector: str) -> None:
        """Show one group with every member's ID, color, and description."""
        group = _resolve_group(store, str(ctx.author.id), selector)
        if group is None:
            await ctx.send("Group not found. Use an exact group name, alias, or ID.")
            return
        embeds = _group_detail_embeds(stoat, store, group)
        # Page by total text size as well as embed count; see _pack_embed_pages.
        await send_pages(ctx, _pack_embed_pages(embeds))
        await send_banner(ctx, group)

    @bot.command(aliases=[COMMAND_SHORTCUTS["group"]])
    async def group(ctx: commands.Context, action: str, *, arguments: str = "") -> None:
        """Dispatch group subcommands while keeping their argument rules independent."""
        try:
            values = shlex.split(arguments)
        except ValueError as error:
            await ctx.send(f"Invalid quoting: {error}")
            return
        action = action.casefold()
        try:
            if action == "create":
                if len(values) != 2:
                    raise ValueError(f'Usage: `{prefix}group create "name" alias`')
                configured = store.create_group(ctx.author.id, values[0], values[1])
                await ctx.send(f"Created group **{configured.name}** (`{configured.id}`), alias `{configured.alias}`.")
            elif action == "select":
                if len(values) != 1:
                    raise ValueError(f"Usage: `{prefix}group select GROUP`")
                configured = store.set_active_group(ctx.author.id, values[0])
                await ctx.send(f"Selected group **{configured.name}** (`{configured.id}`).")
            elif action == "add":
                configured, members = store.add_group_members(ctx.author.id, values)
                await ctx.send(f"Added {len(members)} member(s) to **{configured.name}**.")
            elif action == "alias":
                if len(values) != 1:
                    raise ValueError(f'Usage: `{prefix}group alias "new-alias"`')
                configured = store.update_active_group(ctx.author.id, alias=values[0].strip())
                await ctx.send(f"Group alias is now `{configured.alias}`.")
            elif action == "avatar":
                if len(values) != 1:
                    raise ValueError(f"Usage: `{prefix}group avatar IMAGE_URL`")
                configured = store.update_active_group(ctx.author.id, avatar=values[0])
                await ctx.send(f"Avatar updated for **{configured.name}**.")
            elif action == "banner":
                if len(values) != 1:
                    raise ValueError(f"Usage: `{prefix}group banner IMAGE_URL`")
                configured = store.update_active_group(ctx.author.id, banner=values[0])
                await ctx.send(f"Banner updated for **{configured.name}**.")
            else:
                raise ValueError("Group action must be create, select, add, alias, avatar, or banner.")
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))

    @bot.command(name="import", aliases=[COMMAND_SHORTCUTS["import"]])
    async def import_system(ctx: commands.Context, source: str = "", *, document: str = "") -> None:
        """Import pasted JSON from PluralKit, Tupperbox, Fishing Bucket, or Plurapack."""
        document = document.strip()
        strategy = "merge"
        option_words = [word for word in (source + " " + document).split() if word.startswith("--")]
        for word in option_words:
            if word in {"--merge", "--skip-existing", "--overwrite"}:
                strategy = word[2:]
        if document and all(word.startswith("--") for word in document.split()):
            document = ""
        if strategy == "overwrite" and "--confirm-overwrite" not in option_words:
            await ctx.send("Overwrite can replace matching records. Back up first, then repeat with --overwrite --confirm-overwrite.")
            return
        if not document:
            attachments = getattr(getattr(ctx, "message", None), "attachments", ())
            if attachments:
                attachment = attachments[0]
                url = getattr(attachment, "url", None)
                try:
                    if not url:
                        raise ValueError("The attachment does not provide a download URL.")
                    def download() -> str:
                        with urllib.request.urlopen(url, timeout=15) as response:
                            data = response.read(5 * 1024 * 1024 + 1)
                        if len(data) > 5 * 1024 * 1024:
                            raise ValueError("Import exceeds the 5 MiB upload limit.")
                        return data.decode("utf-8")
                    document = await asyncio.to_thread(download)
                except (OSError, UnicodeError, ValueError) as error:
                    await ctx.send(f"Could not read the JSON attachment: {error}")
                    return
        if not document:
            await ctx.send("Attach a JSON file (maximum 5 MiB), then run import again.")
            return
        if document.startswith("```") and document.endswith("```"):
            document = document[3:-3].removeprefix("json").lstrip()
        try:
            words = source.split()
            source = words[0] if words and not words[0].startswith("--") else ""
            report = apply_import(store, ctx.author.id, document, source or None, strategy)
        except (PermissionError, TransferError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(
            f"Import complete. Members imported: {report.members_imported}; groups imported: "
            f"{report.groups_imported}; proxy tags imported: {report.proxy_tags_imported}; "
            f"existing members skipped: {report.existing_members_skipped}; warnings: {len(report.warnings)}."
        )

    @bot.command(aliases=[COMMAND_SHORTCUTS["export"]])
    async def export(ctx: commands.Context, format_name: str = "plurapack", *, options: str = "") -> None:
        """Export portable member metadata, excluding owners and message history."""
        try:
            choices = options.split()
            unknown = set(choices) - {"--forms-loss", "--forms-members"}
            if unknown:
                raise TransferError(f"Unknown export option: {sorted(unknown)[0]}")
            if "--forms-loss" in choices and "--forms-members" in choices:
                raise TransferError("Choose either --forms-loss or --forms-members, not both.")
            forms_mode = "members" if "--forms-members" in choices else "loss"
            document, report = create_export(store, ctx.author.id, format_name,
                                             forms_mode=forms_mode)
        except (PermissionError, TransferError) as error:
            await ctx.send(str(error))
            return
        safe_format = format_name.casefold().replace("-", "")
        from datetime import date
        filename = (f"plurapack-backup-{date.today().isoformat()}.json" if safe_format == "plurapack"
                    else f"plurapack-{safe_format}-export-{date.today().isoformat()}.json")
        await ctx.send(
            f"Export ready. Members: {len(store.export_system(ctx.author.id)[1])}. Warnings: {len(report.warnings)}. Store it privately.",
            attachments=[(filename, document)],
        )

    @bot.command(aliases=[COMMAND_SHORTCUTS["link"]])
    async def link(ctx: commands.Context) -> None:
        """Create a short-lived, single-use account connection code."""
        try:
            token = store.create_link(ctx.author.id)
        except PermissionError as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"Single-use code: `{token}` (expires in 15 minutes). Send it privately to the other owner.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["color"]])
    async def color(ctx: commands.Context, member_id: str, value: str) -> None:
        """Associate a hex username color with an owned member ID."""
        try:
            configured = store.configure_color(ctx.author.id, member_id, value)
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"Username color for **{configured.name}** (`{configured.id}`) is `{configured.color}`.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["pronouns"]])
    async def pronouns(ctx: commands.Context, selector: str, *, value: str = "") -> None:
        """Set member pronouns, or omit the value to clear them."""
        try:
            configured = store.configure_pronouns(ctx.author.id, selector, value or None)
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"Pronouns for **{configured.name}** are {configured.pronouns or 'now cleared'}.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["formpronouns"]])
    async def formpronouns(ctx: commands.Context, selector: str, *, value: str = "") -> None:
        """Set a form-specific override, or clear it to inherit member pronouns."""
        try:
            configured = store.configure_form_pronouns(ctx.author.id, selector, value or None)
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        result = configured.pronouns or "inherit from the member"
        await ctx.send(f"Pronouns for form **{configured.display_name}** now {result}.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["verify"]])
    async def verify(ctx: commands.Context, token: str) -> None:
        try:
            system_id = store.redeem_link(ctx.author.id, token)
        except PermissionError as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"Account connected to system `{system_id}`.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["privacy"]])
    async def privacy(ctx: commands.Context, target: str = "", *, arguments: str = "") -> None:
        """Show or change what the public API may reveal."""
        await ctx.send(privacy_reply(store, ctx.author.id, target, arguments, prefix))

    @bot.command(aliases=[COMMAND_SHORTCUTS["token"]])
    async def token(ctx: commands.Context, action: str = "", *, arguments: str = "") -> None:
        """Create, list, or revoke API tokens; secrets are only issued in DMs."""
        private_channel = action.casefold() == "create" and await _is_private_stoat_channel(ctx, stoat)
        await ctx.send(token_reply(store, ctx.author.id, action, arguments, prefix, private_channel))

    @bot.command(aliases=[COMMAND_SHORTCUTS["voice"], *COMMAND_ALIASES["voice"]])
    async def voice(ctx: commands.Context, *, arguments: str = "") -> None:
        """Manage private UUID-named voices through the shared voice service."""
        words = arguments.split()
        if words and words[0].casefold() == "server":
            try:
                reply = _voice_server_reply(store, ctx.author.id, words[1:],
                                            _stoat_server_id(ctx.message), prefix)
            except (PermissionError, ValueError) as error:
                reply = str(error)
            await ctx.send(reply); return
        if words and words[0].casefold() in VOICE_OFF_OR_FORMAT_WORDS:
            try:
                reply = _voice_off_or_format_reply(store, ctx.author.id, arguments, prefix)
            except (PermissionError, ValueError) as error:
                reply = str(error)
            await ctx.send(reply); return
        if words and words[0].casefold() in GROUP_CHAT_WORDS:
            try:
                reply = _voice_group_chat_reply(store, ctx.author.id, words,
                                                _stoat_group_chat_id(ctx.message, stoat), prefix)
            except (PermissionError, ValueError) as error:
                reply = str(error)
            await ctx.send(reply); return
        if voice_service is None:
            await ctx.send("Custom voice storage is not configured.")
            return
        try:
            parts = shlex.split(arguments)
        except ValueError as error:
            await ctx.send(str(error)); return
        action = parts.pop(0).casefold() if parts and parts[0].casefold() in {"upload", "list", "default", "rename", "delete", "settings", "generic", *SHORTCUT_ACTIONS} else "upload"
        if action in SHORTCUT_ACTIONS:
            try:
                await ctx.send(voice_shortcut_reply(store, voice_service, ctx.author.id, action, parts, prefix))
            except (PermissionError, ValueError) as error:
                await ctx.send(str(error))
            return
        if not parts:
            await ctx.send(f"Use `{prefix}voice upload MEMBER VOICE_NAME` with a WAV/MP3 attachment, or list/default/rename/delete/shortcut."); return
        selector = parts.pop(0)
        try:
            member = store.member_selected(ctx.author.id, selector)
            if member is None: raise PermissionError("Member not found or permission denied.")
            if action == "list":
                listed = voice_service.list_member_voices(str(ctx.author.id), member.id)
                await ctx.send("\n".join(f"{'★ ' if item.is_default else ''}{item.name} (`{item.id}`)" for item in listed) or "No custom voices.")
                return
            if action == "settings":
                if len(parts) != 1: raise ValueError(f"Use `{prefix}voice settings MEMBER JSON` (quote the JSON).")
                configured = store.configure_voice(ctx.author.id, member.id, member.voice_reference,
                                                   parts[0], member.playback)
                await ctx.send(f"Voice settings for **{configured.name}** were updated.")
                return
            if action == "generic":
                if len(parts) != 1: raise ValueError(f"Use `{prefix}voice generic MEMBER FILENAME.wav`.")
                configured = voice_service.select_generic_voice(str(ctx.author.id), member.id, parts[0])
                await ctx.send(f"Generic voice `{configured.voice_reference}` is now selected.")
                return
            if action in {"default", "delete"}:
                if len(parts) > 1: raise ValueError(f"Use `{prefix}voice {action} MEMBER [VOICE]`.")
                selected = voice_service.select_member_voice(str(ctx.author.id), member.id, parts[0] if parts else None)
                result = (voice_service.set_default_member_voice(str(ctx.author.id), member.id, selected.id)
                          if action == "default" else voice_service.delete_member_voice(str(ctx.author.id), member.id, selected.id))
                await ctx.send(f"Voice **{result.name}** {'is now default' if action == 'default' else 'was deleted'}.")
                return
            if action == "rename":
                if len(parts) not in {1, 2}: raise ValueError(f"Use `{prefix}voice rename MEMBER [VOICE] NEW_NAME` (quote names containing spaces).")
                selected = voice_service.select_member_voice(str(ctx.author.id), member.id, parts[0] if len(parts) == 2 else None)
                renamed = voice_service.rename_member_voice(str(ctx.author.id), member.id, selected.id, parts[-1])
                await ctx.send(f"Voice renamed to **{renamed.name}**."); return
            if not parts: raise ValueError(f"Use `{prefix}voice upload MEMBER VOICE_NAME` (quote names containing spaces).")
            voice_name = parts.pop(0)
            playback = parts.pop(0) if parts else "send"
            settings = "{}"
            if parts: raise ValueError("Too many voice upload arguments.")
        except (PermissionError, ValueError, VoiceStorageError) as error:
            await ctx.send(str(error)); return
        attachments = list(getattr(ctx.message, "attachments", ()) or ())
        if len(attachments) != 1:
            await ctx.send("Attach exactly one WAV or MP3 voice reference.")
            return
        try:
            audio = await asyncio.to_thread(_download_voice_attachment, attachments[0], voice_service.max_bytes)
            uploaded = await asyncio.to_thread(voice_service.upload_member_voice,
                str(ctx.author.id), member.id, voice_name, audio, make_default=True)
            configured = store.configure_voice(ctx.author.id, selector, uploaded.storage_id + ".wav", settings, playback)
        except (OSError, TimeoutError, PermissionError, ValueError, VoiceStorageError, json.JSONDecodeError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"Voice for **{configured.name}** is configured for `{configured.playback}` playback.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["voiceoff"]])
    async def voiceoff(ctx: commands.Context, selector: str) -> None:
        try:
            configured = store.configure_voice(ctx.author.id, selector, None, "{}", "off")
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"Voice for **{configured.name}** is Off.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["voiceformat"]])
    async def voiceformat(ctx: commands.Context, selector: str, enabled: str = "on",
                          strikethrough: str = "normal") -> None:
        """Opt into semantic Markdown speech and choose crossed-out delivery."""
        if enabled.lower() not in {"on", "off"}:
            await ctx.send("Formatting must be on or off.")
            return
        try:
            configured = store.configure_speech_formatting(
                ctx.author.id, selector, enabled.lower() == "on", strikethrough.lower()
            )
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        state = "On" if configured.speech_formatting else "Off"
        await ctx.send(f"Speech formatting for **{configured.name}** is {state}; crossed-out text is "
                       f"`{configured.strikethrough_speech}`.")

    @bot.command(name="alias", aliases=[COMMAND_SHORTCUTS["alias"]])
    async def member_alias(ctx: commands.Context, selector: str, alias: str = "") -> None:
        """Set a short selector while retaining the member's full display name."""
        try:
            configured = store.configure_alias(ctx.author.id, selector, alias or None)
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        status = f"`{configured.alias}`" if configured.alias else "cleared"
        await ctx.send(f"Alias for **{configured.name}** is {status}; their full name remains on proxies.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["memberproxy"]])
    async def memberproxy(ctx: commands.Context, selector: str, member_prefix: str = "",
                          suffix: str = "") -> None:
        """Add a member proxy tag, or list tags when one is omitted."""
        if not member_prefix and not suffix:
            member = store.member_selected(ctx.author.id, selector)
            if member is None:
                await ctx.send("Member not found or not owned by this account.")
                return
            tags = store.proxy_tags(member_id=member.id)
            listing = "\n".join(f"{index}. `{tag.prefix}text{tag.suffix}`"
                                for index, tag in enumerate(tags, 1)) or "No proxy tags are configured."
            await ctx.send(f"Proxy tags for **{member.name}** ({len(tags)}/100):\n{listing}")
            return
        member_prefix, suffix = proxy_tag_arguments(member_prefix, suffix)
        try:
            configured = store.configure_member_proxy(ctx.author.id, selector, member_prefix, suffix)
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"Added proxy tag `{member_prefix}text{suffix}` for **{configured.name}**.")

    @bot.command(name="memberproxy-clear", aliases=[COMMAND_SHORTCUTS["memberproxy-clear"]])
    async def memberproxy_clear(ctx: commands.Context, selector: str) -> None:
        try:
            configured = store.configure_member_proxy(ctx.author.id, selector, None)
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"All proxy tags for **{configured.name}** are cleared.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["form"]])
    async def form(ctx: commands.Context, selector: str, display_name: str, picture: str = "", *,
                   soma: str = "") -> None:
        """Add a form: ``form MEMBER DISPLAY_NAME [PICTURE_URL] [SOMA]``."""
        try:
            created = store.create_form(ctx.author.id, selector, display_name, picture or None, soma)
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(
            f"Created form **{created.display_name}** (`{created.id}`) for member `{created.member_id}`. "
            f"Use `{prefix}formproxy {created.id} PREFIX [SUFFIX]` (or `text-a` for a suffix only) to give it a proxy tag, or "
            f"`{prefix}front {created.id}` to switch both member and form."
        )

    @bot.command(aliases=[COMMAND_SHORTCUTS["formnickname"]])
    async def formnickname(ctx: commands.Context, selector: str, nickname: str = "") -> None:
        """Set a form nickname, or omit it to clear the nickname."""
        try:
            configured = store.configure_form_nickname(ctx.author.id, selector, nickname or None)
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(form_nickname_reply(configured, prefix))

    @bot.command(aliases=[COMMAND_SHORTCUTS["formproxy"]])
    async def formproxy(ctx: commands.Context, selector: str, form_prefix: str = "",
                        suffix: str = "") -> None:
        """Add a form tag, or list tags when the tag is omitted."""
        if not form_prefix and not suffix:
            selected = store.form_selected(ctx.author.id, selector)
            if selected is None:
                await ctx.send("Form not found or not owned by this account.")
                return
            configured = selected[0]
            tags = store.proxy_tags(form_id=configured.id)
            listing = "\n".join(f"{index}. `{tag.prefix}text{tag.suffix}`"
                                for index, tag in enumerate(tags, 1)) or "No proxy tags are configured."
            await ctx.send(f"Proxy tags for **{configured.display_name}** ({len(tags)}/100):\n{listing}")
            return
        form_prefix, suffix = proxy_tag_arguments(form_prefix, suffix)
        try:
            configured = store.configure_form_proxy(
                ctx.author.id, selector, form_prefix, suffix
            )
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(
            f"Added proxy tag for **{configured.display_name}**: "
            f"`{form_prefix}text{suffix}`."
        )

    @bot.command(name="formproxy-clear", aliases=[COMMAND_SHORTCUTS["formproxy-clear"]])
    async def formproxy_clear(ctx: commands.Context, selector: str) -> None:
        try:
            configured = store.configure_form_proxy(ctx.author.id, selector, None)
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"All proxy tags for **{configured.display_name}** are cleared.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["front"], *COMMAND_ALIASES["front"]])
    async def front(ctx: commands.Context, *, arguments: str = "") -> None:
        """Show the front, switch it (several members co-front), add, remove, or clear."""
        await ctx.send(front_reply(store, ctx.author.id, arguments, prefix))

    @bot.command(aliases=[COMMAND_SHORTCUTS["defaultform"]])
    async def defaultform(ctx: commands.Context, member_selector: str,
                          form_selector: str = "off") -> None:
        """Set a member's default form by name/ID, or clear it with ``off``."""
        try:
            configured = store.configure_default_form(
                ctx.author.id, member_selector,
                None if form_selector.casefold() in {"off", "none"} else form_selector,
            )
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        if configured.default_form_id:
            selected = store.form_selected(ctx.author.id, configured.default_form_id)
            await ctx.send(
                f"Default form for **{configured.name}** is **{selected[0].display_name}** "
                f"(`{configured.default_form_id}`)."
            )
        else:
            await ctx.send(f"Default form for **{configured.name}** is cleared.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["autoproxy"]])
    async def autoproxy(ctx: commands.Context, selector: str) -> None:
        """Set an untagged-message proxy member, follow the front with ``on``, or turn it off."""
        try:
            if selector.casefold() in AUTOPROXY_FOLLOW_FRONT:
                configured = store.configure_autofront(ctx.author.id, True)
            else:
                configured = store.configure_autoproxy(ctx.author.id, _autoproxy_selector(selector))
        except PermissionError as error:
            await ctx.send(str(error))
            return
        await ctx.send(_autoproxy_reply(configured))

    @bot.command(aliases=[COMMAND_SHORTCUTS["autofront"]])
    async def autofront(ctx: commands.Context, enabled: str) -> None:
        """Make autoproxy follow whoever is fronting (``on``), or stop following (``off``)."""
        if enabled.casefold() not in {"on", "off"}:
            await ctx.send("Autofront must be on or off.")
            return
        try:
            configured = store.configure_autofront(ctx.author.id, enabled.casefold() == "on")
        except PermissionError as error:
            await ctx.send(str(error))
            return
        await ctx.send(_autofront_reply(configured))

    @bot.command(aliases=[COMMAND_SHORTCUTS["edit"]])
    async def edit(ctx: commands.Context, *, text: str = "") -> None:
        """Registered so help lists it and it is not "Command not found".

        The work happens in ``proxy_listener`` through the shared ProxyService,
        which is the one place that sees ``p;edit``, ``pk;edit`` and
        ``tul!edit`` alike (plus the reply). Doing it here too would edit twice.
        """

    @bot.command(aliases=[COMMAND_SHORTCUTS["reproxy"]])
    async def reproxy(ctx: commands.Context, *, selector: str = "") -> None:
        """Registered for help and lookup only; ``proxy_listener`` does the work.

        Like ``edit``, every spelling (p;reproxy, p;rp, pk;reproxy) goes through
        the shared ProxyService so it runs exactly once.
        """

    @bot.command(aliases=[COMMAND_SHORTCUTS["systemtag"]])
    async def systemtag(ctx: commands.Context, *, tag: str = "") -> None:
        """Set the tag appended to every member and form name, or clear it."""
        try:
            configured = store.configure_system_tag(ctx.author.id, tag or None)
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        if configured.system_tag:
            await ctx.send(f"System tag is now **{configured.system_tag}**.")
        else:
            await ctx.send("System tag is cleared.")

    @bot.command(aliases=[COMMAND_SHORTCUTS["systemtagshow"]])
    async def systemtagshow(ctx: commands.Context, scope: str, setting: str) -> None:
        """Control tag visibility system-wide or override it here."""
        scope, setting = scope.casefold(), setting.casefold()
        if scope not in {"system", "server", "channel"}:
            await ctx.send("Scope must be system, server, or channel.")
            return
        if setting not in {"on", "off", "default"} or (scope == "system" and setting == "default"):
            await ctx.send("Setting must be on or off; server/channel also accept default.")
            return
        message = ctx.message
        scope_id = None
        if scope == "channel":
            scope_id = message.channel_id
        elif scope == "server":
            scope_id = _stoat_server_id(message)
            if scope_id is None:
                await ctx.send("This command must be used in a server to set a server override.")
                return
        try:
            if setting == "default":
                store.clear_system_tag_visibility_override(ctx.author.id, scope, scope_id)
            else:
                store.configure_system_tag_visibility(
                    ctx.author.id, setting == "on", scope, scope_id
                )
        except (PermissionError, ValueError) as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"System tag visibility for this {scope} is now **{setting.title()}**.")

    @bot.listen(stoat.MessageCreateEvent)
    async def proxy_listener(event: stoat.MessageCreateEvent) -> None:
        message = event.message
        author = message.get_author()
        if author is None:
            return
        incoming = _incoming_from_stoat_message(message, author, stoat)
        reply_id = incoming.reply_to_id
        confirmation = delete_confirmations.get(reply_id) if reply_id else None
        if confirmation and confirmation[0] == author.id:
            try:
                members = store.members_for_system(confirmation[1])
                if any(store.member_voices(member.id) for member in members):
                    if voice_service is None: raise VoiceStorageError("Custom voice storage is unavailable.")
                    voice_service.delete_system(str(author.id), message.content.strip())
                else:
                    store.delete_system(author.id, message.content.strip())
            except (PermissionError, VoiceStorageError) as error:
                await message.reply(f"Deletion cancelled: {error}")
            else:
                delete_confirmations.pop(reply_id, None)
                await message.reply(f"System `{confirmation[1]}` and all associated data were permanently deleted.")
            return
        platform.messages[message.id] = message
        try:
            try:
                await service.handle(incoming)
            except EditCommandError as error:
                await message.reply(str(error))
            except tuple(
                error_type for error_type in (
                    getattr(stoat, "HTTPException", None), getattr(stoat, "Forbidden", None)
                ) if isinstance(error_type, type)
            ) as error:
                notice = _stoat_proxy_failure_message(error)
                logging.getLogger(__name__).warning(
                    "Stoat proxy rejected for source %s (%s): %s",
                    message.id, type(error).__name__, str(error),
                )
                try:
                    await message.reply(notice)
                except Exception as reply_error:
                    logging.getLogger(__name__).warning(
                        "Could not report Stoat proxy failure for source %s (%s)",
                        message.id, type(reply_error).__name__,
                    )
        finally:
            platform.messages.pop(message.id, None)

    @bot.listen(stoat.MessageReactEvent)
    async def reaction_listener(event: stoat.MessageReactEvent) -> None:
        pager = info_pages.get(event.message_id)
        previous_values = {PREVIOUS_EMOJI, os.environ.get("PLURAPACK_PREVIOUS_EMOJI_ID")}
        next_values = {NEXT_EMOJI, os.environ.get("PLURAPACK_NEXT_EMOJI_ID")}
        if pager and event.user_id == pager[0] and event.emoji in previous_values | next_values:
            owner, channel_id, pages, index = pager
            direction = -1 if event.emoji in previous_values else 1
            index = (index + direction) % len(pages)
            await bot.state.http.edit_message(channel_id, event.message_id, embeds=pages[index])
            info_pages[event.message_id] = (owner, channel_id, pages, index)
            return
        message = event.message
        if message is not None:
            platform.messages[message.id] = message
        try:
            await service.handle_reaction(event.channel_id, event.message_id, event.user_id, event.emoji)
        finally:
            if message is not None:
                platform.messages.pop(message.id, None)

    return bot


def main() -> None:
    stoat_token = os.environ.get("STOAT_BOT_TOKEN")
    fluxer_token = os.environ.get("FLUXER_BOT_TOKEN")
    if not stoat_token and not fluxer_token:
        raise SystemExit("STOAT_BOT_TOKEN or FLUXER_BOT_TOKEN is required (never commit tokens).")
    prefix = os.environ.get("PLURAPACK_PREFIX", "p;")
    try:
        database = resolve_database_path()
    except StorageConfigurationError as error:
        raise SystemExit(f"Persistent storage error: {error}") from None
    runners: list[tuple[str, Any, str]] = []
    try:
        if stoat_token:
            runners.append(("Stoat", create_bot(prefix, database), stoat_token))
        if fluxer_token:
            from .fluxer_bot import create_fluxer_bot

            runners.append(("Fluxer", create_fluxer_bot(prefix, database), fluxer_token))
    except (StoatDependencyError, RuntimeError) as error:
        raise SystemExit(str(error)) from None

    def run(platform: str, client: Any, token: str) -> None:
        _print_cli_status(f"Connecting to {platform}...")
        watchdog = getattr(client, "connection_watchdog", None)
        if isinstance(watchdog, StoatConnectionWatchdog):
            watchdog.connecting()
        client.run(token)

    if len(runners) == 1:
        run(*runners[0])
        return
    with ThreadPoolExecutor(max_workers=len(runners), thread_name_prefix="plurapack") as pool:
        futures = [pool.submit(run, *runner) for runner in runners]
        for future in futures:
            future.result()


if __name__ == "__main__":
    main()
