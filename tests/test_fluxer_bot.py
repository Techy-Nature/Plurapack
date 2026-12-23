from types import SimpleNamespace

import pytest

from plurapack.fluxer_bot import FluxerPlatform, create_fluxer_bot
from plurapack.bot import COMMAND_ALIASES, COMMAND_HELP, COMMAND_SHORTCUTS
from plurapack.login import LoginService
from plurapack.storage import Store
from plurapack.proxy import Incoming


async def test_fluxer_platform_proxies_with_webhook_identity():
    sent = {}

    class Webhook:
        name = "Plurapack Proxy"

        async def send(self, content, **kwargs):
            sent.update(content=content, **kwargs)
            return SimpleNamespace(id=42)

    webhook = Webhook()
    client = SimpleNamespace(fetch_channel_webhooks=lambda channel_id: None)
    platform = FluxerPlatform(client, webhooks={"20": webhook})
    member = SimpleNamespace(name="Alex", avatar="https://example.test/a.png")

    proxy_id = await platform.send_proxy(Incoming("10", "20", "30", "[a] hi"), member, "hi")

    assert proxy_id == "42"
    assert sent == {
        "content": "hi",
        "username": "Alex",
        "avatar_url": "https://example.test/a.png",
        "wait": True,
    }
    assert platform.proxy_webhooks["42"] is webhook


async def test_fluxer_platform_deletes_source_message():
    deleted = False

    async def delete():
        nonlocal deleted
        deleted = True

    platform = FluxerPlatform(SimpleNamespace(), messages={"10": SimpleNamespace(delete=delete)})
    await platform.delete_source(Incoming("10", "20", "30", "hello"))

    assert deleted
    assert platform.messages == {}


async def test_fluxer_login_command_approves_dashboard_attempt(tmp_path, monkeypatch):
    commands = {}

    class Bot:
        def __init__(self, **kwargs):
            pass

        def command(self, name):
            def register(callback):
                commands[name] = callback
                return callback
            return register

        def event(self, callback):
            return callback

    fluxer = SimpleNamespace(
        Bot=Bot,
        Intents=SimpleNamespace(default=lambda: 0, MESSAGE_CONTENT=1),
    )
    monkeypatch.setattr("plurapack.fluxer_bot._load_fluxer", lambda: fluxer)
    database = tmp_path / "fluxer-login.sqlite3"
    create_fluxer_bot("p;", str(database))
    attempt = LoginService(Store(database)).start()
    replies = []

    async def send(message):
        replies.append(message)

    ctx = SimpleNamespace(
        author=SimpleNamespace(id="fluxer-user", display_name="Fluxer User"),
        send=send,
    )

    await commands["login"](ctx, attempt.code)

    user = LoginService(Store(database)).complete(attempt.id, attempt.browser_secret)
    assert (user.id, user.username) == ("fluxer-user", "Fluxer User")
    assert replies == ["Dashboard login approved. You can return to your browser."]
    assert commands["lg"] is commands["login"]


def make_fluxer_commands(monkeypatch, database):
    commands = {}

    class Bot:
        def __init__(self, **kwargs): pass
        def command(self, name):
            def register(callback):
                commands[name] = callback
                return callback
            return register
        def event(self, callback): return callback

    monkeypatch.setattr(
        "plurapack.fluxer_bot._load_fluxer",
        lambda: SimpleNamespace(Bot=Bot, Intents=SimpleNamespace(default=lambda: 0, MESSAGE_CONTENT=1),
                                File=lambda data, filename: SimpleNamespace(data=data, filename=filename)),
    )
    create_fluxer_bot("p;", str(database))
    return commands


def test_every_public_fluxer_command_and_alias_is_registered(tmp_path, monkeypatch):
    commands = make_fluxer_commands(monkeypatch, tmp_path / "registration.sqlite3")

    assert set(COMMAND_HELP) <= commands.keys()
    for name, shortcut in COMMAND_SHORTCUTS.items():
        assert commands[shortcut] is commands[name]
    for name, aliases in COMMAND_ALIASES.items():
        for alias in aliases:
            assert commands[alias] is commands[name]


async def test_fluxer_profile_form_front_and_link_commands_share_storage(tmp_path, monkeypatch):
    database = tmp_path / "commands.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database)
    store.create_system("owner", "Our system")
    store.add_member("owner", "Alex", "[a]", "")
    replies = []

    async def send(message, **kwargs): replies.append(message)
    owner = SimpleNamespace(author=SimpleNamespace(id=123), send=send)
    # Numeric platform IDs are always normalized before entering Store.
    store.create_system("123", "Fluxer system")
    created = store.add_member("123", "River", "[r]", "")

    await commands["alias"](owner, created.id, "Riv")
    await commands["pronouns"](owner, "Riv", value="they/them")
    await commands["memberproxy"](owner, "Riv", "<r>", "")
    await commands["form"](owner, "Riv", "Formal", "", soma="At work")
    form = store.forms_for_member(created.id)[0]
    await commands["formproxy"](owner, form.id, "{", "}")
    await commands["formpronouns"](owner, form.id, value="")
    await commands["front"](owner, arguments=form.id)
    await commands["autoproxy"](owner, "Riv")
    await commands["autofront"](owner, "on")
    await commands["voiceformat"](owner, "Riv", "on", "skip")
    await commands["voiceoff"](owner, "Riv")

    updated = store.member_selected("123", "Riv")
    assert updated.alias == "Riv"
    assert updated.pronouns == "they/them"
    assert store.current_front("123").form.id == form.id
    assert store.autoproxy("123").member.id == created.id
    assert updated.id == created.id

    await commands["link"](owner)
    token = replies[-1].split("`")[1]
    other_replies = []
    other = SimpleNamespace(author=SimpleNamespace(id=456),
                            send=lambda message, **kwargs: _append(other_replies, message))
    await commands["verify"](other, token)
    assert store.system_for("456") == store.system_for("123")


async def test_fluxer_autoproxy_on_follows_whoever_is_fronting(tmp_path, monkeypatch):
    database = tmp_path / "follow-front.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database)
    replies = []

    async def send(message, **kwargs): replies.append(message)
    owner = SimpleNamespace(author=SimpleNamespace(id=123), send=send)
    store.create_system("123", "Crew")
    river = store.add_member("123", "River", "[r]", "")
    sky = store.add_member("123", "Sky", "[s]", "")

    await commands["ap"](owner, "on")
    assert store.autoproxy("123").autofront is True
    assert "next front switch" in replies[-1]

    await commands["front"](owner, arguments=river.id)
    assert store.autoproxy("123").member.id == river.id
    await commands["front"](owner, arguments=sky.id)
    assert store.autoproxy("123").member.id == sky.id

    await commands["autofront"](owner, "off")
    assert "stays on **Sky**" in replies[-1]
    await commands["af"](owner, "on")
    assert "**Sky**" in replies[-1] and "follow whoever is fronting" in replies[-1]

    await commands["autoproxy"](owner, "off")
    assert replies[-1] == "Autoproxy is Off."


async def test_fluxer_front_takes_several_members_at_once(tmp_path, monkeypatch):
    database = tmp_path / "co-front.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database)
    replies = []

    async def send(message, **kwargs): replies.append(message)
    owner = SimpleNamespace(author=SimpleNamespace(id=123), send=send)
    store.create_system("123", "Crew")
    river = store.add_member("123", "River", "[r]", "")
    sky = store.add_member("123", "Sky", "[s]", "")

    await commands["front"](owner, arguments="River Sky")
    assert [front.member.id for front in store.current_fronts("123")] == [river.id, sky.id]
    assert replies[-1] == "Front switched to **River** and **Sky**, co-fronting."
    await commands["sw"](owner, arguments="remove River")
    assert [front.member.id for front in store.current_fronts("123")] == [sky.id]
    await commands["fr"](owner, arguments="add River")
    await commands["front"](owner)
    assert replies[-1].startswith("Fronting now (2):\n1. **Sky**")
    await commands["front"](owner, arguments="out")
    assert store.current_fronts("123") == []


async def test_fluxer_info_can_show_a_group_and_its_members(tmp_path, monkeypatch):
    database = tmp_path / "group-info.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database)
    store.create_system("owner", "Crew")
    member = store.add_member("owner", "Alex", "[a]", "", pronouns="they/them")
    group = store.create_group("owner", "Friends", "pals")
    store.add_group_members("owner", [member.id])
    replies = []

    async def send(message, **kwargs):
        replies.append(message)

    ctx = SimpleNamespace(author=SimpleNamespace(id="owner"), send=send)
    await commands["info"](ctx, selector="pals")

    assert len(replies) == 1
    assert replies[0].startswith(f"**Friends**\n-# Group ID: `{group.id}`")
    assert f"**Alex** (`{member.id}`)" in replies[0]
    assert "Pronouns: they/them" in replies[0]
    assert "Proxies: `[a]text`" in replies[0]


async def test_fluxer_info_includes_groups_with_a_system(tmp_path, monkeypatch):
    database = tmp_path / "system-info.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database)
    system_id = store.create_system("owner", "Crew")
    group = store.create_group("owner", "Friends", "pals")
    replies = []

    async def send(message, **kwargs):
        replies.append(message)

    ctx = SimpleNamespace(author=SimpleNamespace(id="owner"), send=send)
    await commands["info"](ctx, selector=system_id)

    assert len(replies) == 1
    assert replies[0].startswith("**Crew**")
    assert f"**Friends**\n-# Group ID: `{group.id}`" in replies[0]
    assert "Members:\nNone" in replies[0]


async def test_fluxer_group_select_and_add_multiple_quoted_members(tmp_path, monkeypatch):
    database = tmp_path / "group-select.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database)
    store.create_system("owner", "Crew")
    kellin = store.add_member("owner", "Kellin Jaden", "[k]")
    varinn = store.add_member("owner", "Varinn Toft", "[v]")
    mereid = store.add_member("owner", "Mereid", "[m]")
    selected = store.create_group("owner", "Drakongaru", "dragon")
    store.create_group("owner", "Other", "other")
    replies = []

    async def send(message, **kwargs):
        replies.append(message)

    ctx = SimpleNamespace(author=SimpleNamespace(id="owner"), send=send)
    await commands["group"](ctx, "select", arguments="dragon")
    await commands["g"](
        ctx, "add", arguments='"Kellin Jaden" "Varinn Toft" Mereid'
    )

    assert store.active_group("owner") == selected
    assert {member.id for member in store.group_members("owner", selected.id)} == {
        kellin.id, varinn.id, mereid.id
    }
    assert replies == [
        f"Selected group **Drakongaru** (`{selected.id}`).",
        "Added 3 member(s) to **Drakongaru**.",
    ]


async def test_fluxer_group_select_reports_usage_and_unknown_group(tmp_path, monkeypatch):
    database = tmp_path / "group-select-errors.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    Store(database).create_system("owner", "Crew")
    replies = []

    async def send(message, **kwargs):
        replies.append(message)

    ctx = SimpleNamespace(author=SimpleNamespace(id="owner"), send=send)
    await commands["group"](ctx, "select")
    await commands["group"](ctx, "select", arguments="missing")

    assert replies == [
        "Usage: `p;group select GROUP`",
        "Group not found or not owned by this account.",
    ]


async def _append(values, value):
    values.append(value)

async def test_fluxer_sanitizes_voice_storage_errors(tmp_path, monkeypatch):
    from plurapack.voice_storage import StoredVoice, VoiceStorageError

    class FailedStorage:
        def put_voice(self, voice_id, audio): raise VoiceStorageError("Custom voice storage is unavailable.")
        def get_voice(self, voice_id): raise VoiceStorageError("Custom voice storage is unavailable.")
        def delete_voice(self, voice_id): raise VoiceStorageError("Custom voice storage is unavailable.")
        def exists(self, voice_id): raise VoiceStorageError("Custom voice storage is unavailable.")

    monkeypatch.setattr("plurapack.fluxer_bot.ForgejoVoiceStorage.configured", lambda: FailedStorage())
    monkeypatch.setattr("plurapack.fluxer_bot._download_voice_attachment", lambda attachment, maximum: __import__("tests.test_custom_voices", fromlist=["wav_bytes"]).wav_bytes())
    database = tmp_path / "voice-error.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database); store.create_system("owner", "System")
    member = store.add_member("owner", "Member", "m:")
    replies = []
    async def send(message, **kwargs): replies.append(message)
    ctx = SimpleNamespace(author=SimpleNamespace(id="owner"), send=send,
                          message=SimpleNamespace(attachments=[SimpleNamespace(url="https://invalid", filename="x.wav")]))
    await commands["voice"](ctx, arguments=f'upload {member.id} Normal')
    # VoiceStorageError is converted into a sanitized chat response.
    assert replies == ["Custom voice storage is unavailable."]


async def test_fluxer_speech_attachment_is_wav_and_uses_sdk_channel_signature():
    fluxer = pytest.importorskip("fluxer")  # optional: installed with `.[fluxer]`
    from tests.test_custom_voices import wav_bytes
    sent = []

    async def send(content=None, *, file=None, message_reference=None):
        sent.append((file, message_reference))

    async def fetch_channel(channel_id):
        assert channel_id == "channel"
        return SimpleNamespace(send=send)

    platform = FluxerPlatform(SimpleNamespace(fetch_channel=fetch_channel), sdk=fluxer)
    audio = wav_bytes()
    await platform.deliver_speech("channel", "proxy-id", audio)
    file, reference = sent[0]
    assert file.filename == "speech-proxy-id.wav"
    assert file.to_dict()["data"] == audio
    assert reference == {"message_id": "proxy-id", "channel_id": "channel"}


async def test_fluxer_queue_workers_route_shared_audio_and_close(tmp_path, monkeypatch):
    import asyncio
    from plurapack.speech import SpeechJob
    from tests.test_custom_voices import wav_bytes
    events = {}

    class Bot:
        def __init__(self, **kwargs): self.setup_called = self.closed = False
        def command(self, name): return lambda callback: callback
        def event(self, callback):
            events[callback.__name__] = callback
            return callback
        async def setup_hook(self): self.setup_called = True
        async def close(self): self.closed = True

    sdk = SimpleNamespace(Bot=Bot, Intents=SimpleNamespace(default=lambda: 0, MESSAGE_CONTENT=1))
    monkeypatch.setattr("plurapack.fluxer_bot._load_fluxer", lambda: sdk)
    monkeypatch.setenv("PLURAPACK_TTS_URL", "https://modal.example")
    monkeypatch.setenv("PLURAPACK_TTS_WORKERS", "2")
    database = tmp_path / "speech.sqlite3"
    client = create_fluxer_bot("p;", str(database))
    store = Store(database)
    store.create_system("owner", "Crew")
    member = store.add_member("owner", "Alex", "a:")
    member = store.configure_voice("owner", member.id, "Jordan.wav", {}, "both", "generic")
    calls, sent, browser = [], [], []
    audio = wav_bytes()

    def request(path, body, headers):
        import json
        calls.append(json.loads(body))
        return 200, audio, "audio/wav"

    monkeypatch.setattr(client.speech_queue.backend, "_raw_request", request)
    client.speech_queue.deliver = lambda job, result: sent.append(result)
    client.speech_queue.deliver_local = lambda job, result: browser.append(result)
    await client.setup_hook()
    assert client.setup_called and len(client._speech_tasks) == 2
    try:
        client.speech_queue.submit(SpeechJob("c", "p", "hello", member, account_id="owner"))
        await asyncio.wait_for(client.speech_queue.queue.join(), 1)
        assert calls == [{"text": "hello", "voice_id": "generic:Jordan"}]
        assert sent == browser == [audio]
        assert sent[0] is browser[0]
    finally:
        tasks = client._speech_tasks.copy()
        await client.close()
    assert client.closed and not client._speech_tasks
    assert all(task.done() for task in tasks)


async def test_fluxer_proxy_enqueues_speech_after_proxied_text(tmp_path, monkeypatch):
    events = {}
    class Bot:
        def __init__(self, **kwargs): pass
        def command(self, name): return lambda callback: callback
        def event(self, callback):
            events[callback.__name__] = callback
            return callback
    sdk = SimpleNamespace(Bot=Bot, Intents=SimpleNamespace(default=lambda: 0, MESSAGE_CONTENT=1))
    monkeypatch.setattr("plurapack.fluxer_bot._load_fluxer", lambda: sdk)
    monkeypatch.setenv("PLURAPACK_TTS_URL", "https://modal.example")
    async def send_proxy(self, incoming, member, content): return "proxy"
    async def delete_source(self, incoming): return True
    monkeypatch.setattr(FluxerPlatform, "send_proxy", send_proxy)
    monkeypatch.setattr(FluxerPlatform, "delete_source", delete_source)
    database = tmp_path / "proxy-speech.sqlite3"
    client = create_fluxer_bot("p;", str(database))
    store = Store(database)
    store.create_system("owner", "Crew")
    member = store.add_member("owner", "Alex", "a:")
    store.configure_voice("owner", member.id, "Jordan.wav", {}, "send", "generic")
    await events["on_message"](SimpleNamespace(id="source", channel_id="c", content="a:hello",
        author=SimpleNamespace(id="owner", bot=False), referenced_message=None, guild_id=None))
    assert store.proxy_owned_by("proxy", "owner")
    job = client.speech_queue.queue.get_nowait()
    assert (job.text, job.account_id, job.member.voice_reference) == ("hello", "owner", "Jordan.wav")


async def test_fluxer_viewgroup_includes_member_id_color_and_description(tmp_path, monkeypatch):
    database = tmp_path / "viewgroup.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database)
    store.create_system("owner", "Crew")
    member = store.add_member("owner", "Alex", "[a]", "", "Loves the sea.", pronouns="they/them")
    store.update_member("owner", member.id, color="7b68ee")
    group = store.create_group("owner", "Friends", "pals")
    store.add_group_members("owner", [member.id])
    replies = []

    async def send(message, **kwargs):
        replies.append(message)

    ctx = SimpleNamespace(author=SimpleNamespace(id="owner"), send=send)
    await commands["viewgroup"](ctx, selector="pals")
    assert commands["view"] is commands["info"] and commands["vg"] is commands["viewgroup"]

    assert len(replies) == 1
    assert replies[0].startswith(f"**Friends**\n-# Group ID: `{group.id}`")
    assert f"**ID:** `{member.id}`" in replies[0]
    assert "**Color:** `7b68ee`" in replies[0]
    assert "Loves the sea." in replies[0]


async def test_fluxer_viewgroup_splits_long_groups_into_several_messages(tmp_path, monkeypatch):
    database = tmp_path / "viewgroup-long.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database)
    store.create_system("owner", "Crew")
    store.create_group("owner", "Big", "big")
    ids = [store.add_member("owner", f"M{n}", f"[{n}]", "", "x" * 900).id for n in range(5)]
    store.add_group_members("owner", ids)
    replies = []

    async def send(message, **kwargs):
        replies.append(message)

    ctx = SimpleNamespace(author=SimpleNamespace(id="owner"), send=send)
    await commands["viewgroup"](ctx, selector="big")
    assert len(replies) > 1 and all(len(reply) <= 2000 for reply in replies)
    assert all(member_id in "".join(replies) for member_id in ids)


@pytest.mark.parametrize(("content", "prefix"), [
    ("p;front Alex", "p;"), ("pk;front Alex", "pk;"), ("tul;front Alex", "tul;"),
    ("tup;fr Alex", "tup;"), ("hello", None),
])
async def test_fluxer_accepts_every_command_prefix(tmp_path, content, prefix):
    client = create_fluxer_bot("p;", str(tmp_path / "prefixes.sqlite3"))
    assert await client._check_prefix(SimpleNamespace(content=content)) == prefix


async def test_fluxer_token_create_requires_a_direct_message(tmp_path, monkeypatch):
    database = tmp_path / "tokens.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database)
    store.create_system("123", "Fluxer system")
    replies = []

    async def send(message, **kwargs): replies.append(message)
    in_server = SimpleNamespace(author=SimpleNamespace(id=123), send=send,
                                channel=SimpleNamespace(type=0))
    in_dm = SimpleNamespace(author=SimpleNamespace(id=123), send=send,
                            channel=SimpleNamespace(type=1))

    await commands["token"](in_server, "create", arguments="read:private Viewer")
    assert "Nothing was created" in replies[-1]
    await commands["tk"](in_dm, "create", arguments="read:private Viewer")
    assert "ppk_" in replies[-1]
    assert [token.scope for token in store.api_tokens("123")] == ["read:private"]
    await commands["pv"](in_server, "system", arguments="public")
    assert replies[-1] == "Your system card is now public in the API."


async def test_fluxer_viewsystem_only_matches_systems(tmp_path, monkeypatch):
    database = tmp_path / "viewsystem.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database)
    own = store.create_system("owner", "Crew")
    member = store.add_member("owner", "Jaden", "[j]", "")
    replies = []

    async def send(message, **kwargs):
        replies.append(message)

    ctx = SimpleNamespace(author=SimpleNamespace(id="owner"), send=send)
    assert commands["vs"] is commands["viewsystem"]
    await commands["viewsystem"](ctx)
    assert replies[-1].startswith("**Crew**") and f"`{own}`" in replies[-1]
    await commands["vs"](ctx, system_selector=member.id)
    assert replies[-1] == "System not found. Use an exact system name or stable system ID."


async def test_fluxer_proxied_reply_ends_with_member_colored_quote():
    sent = {}

    class Webhook:
        name = "Plurapack Proxy"

        async def send(self, content, **kwargs):
            sent.update(content=content, **kwargs)
            return SimpleNamespace(id=43)

    replied = SimpleNamespace(
        id=9, content="Are we going out?", attachments=[],
        author=SimpleNamespace(display_name="Remi", username="remi"),
    )
    platform = FluxerPlatform(
        SimpleNamespace(), webhooks={"20": Webhook()},
        messages={"10": SimpleNamespace(referenced_message=replied)},
    )
    member = SimpleNamespace(name="Alex", avatar=None, color="#7b68ee")

    await platform.send_proxy(Incoming("10", "20", "30", "[a] yes", reply_to_id="9"), member, "yes")

    assert sent["content"] == "yes"
    assert sent["embeds"] == [{
        "title": "↩ Replying to Remi",
        "description": "Are we going out?",
        "color": 0x7B68EE,
    }]


def _reproxy_platform(sent, old_data):
    class Webhook:
        name = "Plurapack Proxy"

        async def send(self, content, **kwargs):
            sent.update(content=content, **kwargs)
            return SimpleNamespace(id=44)

    platform = FluxerPlatform(
        SimpleNamespace(), webhooks={"20": Webhook()},
        messages={"10": SimpleNamespace(referenced_message=SimpleNamespace(
            content="old", attachments=[], author=SimpleNamespace(display_name="Alex")))},
    )

    async def request(method, channel_id, proxy_id, **kwargs):
        assert (method, channel_id, proxy_id) == ("GET", "20", "9")
        return old_data

    platform._request_webhook_message = request
    return platform


async def test_fluxer_reproxy_does_not_quote_the_proxy_it_replaces():
    sent = {}
    platform = _reproxy_platform(sent, {"content": "old", "embeds": []})
    member = SimpleNamespace(name="Remi", avatar=None, color="#123456")

    await platform.send_reproxy(Incoming("10", "20", "30", "remi", reply_to_id="9"), "9", member)

    assert sent["content"] == "old"
    assert "embeds" not in sent


async def test_fluxer_reproxy_keeps_original_quote_in_new_members_color():
    sent = {}
    platform = _reproxy_platform(sent, {"content": "yes", "embeds": [
        {"title": "\u21a9 Replying to Sam", "description": "Going out?", "color": 0x7B68EE},
    ]})
    member = SimpleNamespace(name="Remi", avatar=None, color="#123456")

    await platform.send_reproxy(Incoming("10", "20", "30", "p;rp remi"), "9", member)

    assert sent["embeds"] == [{
        "title": "\u21a9 Replying to Sam", "description": "Going out?", "color": 0x123456,
    }]


def make_fluxer_events(monkeypatch, database):
    events = {}

    class Bot:
        def __init__(self, **kwargs): pass
        def command(self, name): return lambda callback: callback
        def event(self, callback):
            events[callback.__name__] = callback
            return callback

    monkeypatch.setattr(
        "plurapack.fluxer_bot._load_fluxer",
        lambda: SimpleNamespace(Bot=Bot, Intents=SimpleNamespace(default=lambda: 0, MESSAGE_CONTENT=1)),
    )
    create_fluxer_bot("p;", str(database))
    return events


def test_fluxer_gateway_drop_is_reported_as_status_line(tmp_path, monkeypatch, capsys):
    import logging

    make_fluxer_events(monkeypatch, tmp_path / "drop.sqlite3")
    gateway_log = logging.getLogger("fluxer.gateway")

    # The same two messages fluxer.py logs when Fluxer drops the socket with 1006.
    gateway_log.info("Gateway closed with code %d", 1006)
    gateway_log.warning("Unknown close code %d, attempting reconnect", 1006)
    gateway_log.info("Connecting to gateway: %s", "wss://gateway.example.test")

    out = capsys.readouterr()
    assert out.out == "[Plurapack] Fluxer disconnected (code 1006).\n"
    assert "Unknown close code" not in out.err


def test_fluxer_gateway_fatal_close_and_failed_retry_are_reported(tmp_path, monkeypatch, capsys):
    import logging

    make_fluxer_events(monkeypatch, tmp_path / "fatal.sqlite3")
    gateway_log = logging.getLogger("fluxer.gateway")

    gateway_log.warning("Gateway connection error: %s. Reconnecting in 5s...", "timed out")
    gateway_log.error("Fatal close code %d (%s), not reconnecting", 4004, "AUTHENTICATION_FAILED")

    assert capsys.readouterr().out == (
        "[Plurapack] Fluxer reconnect attempt failed (timed out); trying again in 5s.\n"
        "[Plurapack] Fluxer closed the connection for good (code 4004, AUTHENTICATION_FAILED); "
        "it will not reconnect.\n"
    )


def test_fluxer_gateway_status_handler_is_attached_once(tmp_path, monkeypatch):
    import logging

    from plurapack.fluxer_bot import FluxerGatewayStatus

    make_fluxer_events(monkeypatch, tmp_path / "once-a.sqlite3")
    make_fluxer_events(monkeypatch, tmp_path / "once-b.sqlite3")

    handlers = [handler for handler in logging.getLogger("fluxer.gateway").handlers
                if isinstance(handler, FluxerGatewayStatus)]
    assert len(handlers) == 1
    assert logging.getLogger("fluxer.gateway").isEnabledFor(logging.INFO)


async def test_fluxer_reconnects_are_reported(tmp_path, monkeypatch, capsys):
    events = make_fluxer_events(monkeypatch, tmp_path / "reconnect.sqlite3")

    await events["on_ready"]()
    await events["on_resumed"]()
    await events["on_ready"]()

    assert capsys.readouterr().out == (
        "[Plurapack] Fluxer ready to use. Command prefix: p; (also pk;, tul;, tup;)\n"
        "[Plurapack] Fluxer reconnected (session resumed).\n"
        "[Plurapack] Fluxer reconnected with a new session; ready to use again.\n"
    )
