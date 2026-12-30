"""Suffix-only proxy tags such as ``text-a`` work everywhere a prefix tag does."""
from types import SimpleNamespace

import httpx
import pytest

from plurapack import bot
from plurapack.proxy import Incoming, ProxyService
from plurapack.storage import ProxyTag, Store, proxy_tag_arguments, strip_proxy_tag
from plurapack.voice_shortcuts import voice_shortcut_reply
from plurapack.web import create_app
from plurapack.web_auth import COOKIE_NAME, WebUser, create_session_cookie

from tests.test_fluxer_bot import make_fluxer_commands
from tests.test_proxy import FakePlatform


@pytest.fixture
def store(tmp_path):
    value = Store(tmp_path / "suffix-only.sqlite3")
    value.create_system("owner", "Crew")
    return value


def _replies():
    sent = []

    async def send(message, **kwargs):
        sent.append(message)

    return sent, send


# --- matching one message against one tag ---------------------------------

@pytest.mark.parametrize("content", [
    "hello-a", "hello -a", "hello -a ", "hello -a\n", " hello -a", "hello -a\u200b",
    "hello \\-a",          # Markdown-escaped by the chat client
    "hello -A",            # capitalization is ignored on the second pass
])
def test_suffix_only_tag_matches(content):
    expected = "hello"
    assert strip_proxy_tag(content, "", "-a", ignore_case=True) == expected


def test_suffix_only_tag_needs_the_suffix_at_the_end():
    assert strip_proxy_tag("hello", "", "-a") is None
    assert strip_proxy_tag("-a hello", "", "-a") is None
    assert strip_proxy_tag("hello -ab", "", "-a") is None


def test_message_that_is_only_the_suffix_is_not_proxied():
    assert strip_proxy_tag("-a", "", "-a") is None
    assert strip_proxy_tag("  -a \n", "", "-a") is None


def test_empty_tag_never_matches():
    assert strip_proxy_tag("hello", "", "") is None


def test_suffix_only_keeps_multiline_bodies():
    assert strip_proxy_tag("line one\nline two -a", "", "-a") == "line one\nline two"


def test_emoji_and_markdown_suffixes():
    assert strip_proxy_tag("hi there 🌙", "", "🌙") == "hi there"
    assert strip_proxy_tag("hi there **", "", "**") == "hi there"
    assert strip_proxy_tag("hi there >", "", ">") == "hi there"
    assert strip_proxy_tag("hi there &gt;", "", ">") == "hi there"  # HTML-escaped by the client


# --- typing a tag in a command ---------------------------------------------

@pytest.mark.parametrize("first, second, expected", [
    ("text-a", "", ("", "-a")),
    ("TEXT-a", "", ("", "-a")),
    ("a:text", "", ("a:", "")),
    ("[text]", "", ("[", "]")),
    ("a-text-a", "", ("a-", "-a")),
    ("a:", "", ("a:", "")),            # an ordinary prefix stays as typed
    ("a:", "-a", ("a:", "-a")),        # PREFIX SUFFIX stays as typed
    ("text:", ":text", ("text:", ":text")),
    ("context:", "", ("context:", "")),  # "text" inside a word is not the placeholder
    ("texts:", "", ("texts:", "")),
    ("text", "", ("text", "")),          # nothing around it: a literal prefix
    ("text text", "", ("text text", "")),
    ("", "-a", ("", "-a")),
    (" text-a ", "", ("", "-a")),
])
def test_proxy_tag_arguments(first, second, expected):
    assert proxy_tag_arguments(first, second) == expected


# --- storing and matching in a whole system --------------------------------

def test_member_with_only_a_suffix_proxies(store):
    ash = store.add_member("owner", "Ash", "", "-a")
    member, body, _ = store.match_proxy("owner", "hello there -a ")
    assert (member.id, body) == (ash.id, "hello there")
    assert store.match_proxy("owner", "hello there") is None
    assert store.match_proxy("owner", "-a") is None


def test_member_needs_some_tag(store):
    with pytest.raises(ValueError, match="prefix, a suffix, or both"):
        store.add_member("owner", "Ash", "", "")
    with pytest.raises(ValueError, match="no more than 32"):
        store.add_member("owner", "Ash", "", "x" * 33)


def test_suffix_only_tag_added_to_existing_member(store):
    ash = store.add_member("owner", "Ash", "a:")
    store.configure_member_proxy("owner", ash.id, "", "-a")
    assert store.proxy_tags(member_id=ash.id) == [ProxyTag("a:"), ProxyTag("", "-a")]
    assert store.match_member("owner", "hi -a")[1] == "hi"
    assert store.match_member("owner", "a:hi")[1] == "hi"


def test_suffix_only_tag_becomes_the_primary_tag_when_alone(store):
    ash = store.add_member("owner", "Ash", "a:")
    store.replace_proxy_tags("owner", ash.id, [ProxyTag("", "-a")])
    updated = store.member_selected("owner", ash.id)
    assert (updated.prefix, updated.suffix) == ("", "-a")


def test_replacing_tags_accepts_suffix_only_and_rejects_empty(store):
    ash = store.add_member("owner", "Ash", "a:")
    tags = store.replace_proxy_tags("owner", ash.id, [ProxyTag("", "-a"), ProxyTag("a:", "")])
    assert tags == [ProxyTag("", "-a"), ProxyTag("a:")]
    with pytest.raises(ValueError, match="prefix, a suffix, or both"):
        store.replace_proxy_tags("owner", ash.id, [ProxyTag("", "")])
    with pytest.raises(ValueError, match="prefix, a suffix, or both"):
        store.replace_proxy_tags("owner", ash.id, [ProxyTag("  ", "  ")])


def test_suffix_only_tags_cannot_collide(store):
    store.add_member("owner", "Ash", "", "-a")
    birch = store.add_member("owner", "Birch", "b:")
    with pytest.raises(ValueError, match="already"):
        store.configure_member_proxy("owner", birch.id, "", "-a")
    with pytest.raises(ValueError, match="already"):
        store.replace_proxy_tags("owner", birch.id, [ProxyTag("", "-a")])


def test_form_with_only_a_suffix_proxies(store):
    ash = store.add_member("owner", "Ash", "a:")
    form = store.create_form("owner", ash.id, "Ash at Night", suffix="-n")
    member, body, _ = store.match_proxy("owner", "good evening -n")
    assert (member.name, body) == ("Ash at Night", "good evening")
    other = store.create_form("owner", ash.id, "Ash at Work")
    store.configure_form_proxy("owner", other.id, None, "-w")
    assert store.match_member("owner", "on it -w")[0].name == "Ash at Work"
    assert store.form_selected("owner", form.id)[0].suffix == "-n"


def test_longer_tag_wins_over_overlapping_suffix(store):
    ash = store.add_member("owner", "Ash", "", "-a")
    birch = store.add_member("owner", "Birch", "", "b-a")
    cedar = store.add_member("owner", "Cedar", "{", "}")
    dove = store.add_member("owner", "Dove", "", "}")
    assert store.match_member("owner", "hi -a")[0].id == ash.id
    assert store.match_member("owner", "hi b-a")[0].id == birch.id
    assert store.match_member("owner", "{hi}")[0].id == cedar.id
    assert store.match_member("owner", "hi}")[0].id == dove.id


def test_member_tag_with_prefix_and_suffix_beats_a_shorter_form_suffix(store):
    ash = store.add_member("owner", "Ash", "a:", "-a")
    birch = store.add_member("owner", "Birch", "b:")
    store.create_form("owner", birch.id, "Birch Formal", suffix="-a")
    member, body = store.match_member("owner", "a:hello-a")
    assert (member.id, body) == (ash.id, "hello")
    assert store.match_member("owner", "hello-a")[0].name == "Birch Formal"


def test_exact_case_suffix_wins_before_case_insensitive(store):
    lower = store.add_member("owner", "Lower", "", "-a")
    upper = store.add_member("owner", "Upper", "", "-A")
    assert store.match_member("owner", "hi -A")[0].id == upper.id
    assert store.match_member("owner", "hi -a")[0].id == lower.id


async def test_proxy_service_sends_suffix_only_messages(store):
    ash = store.add_member("owner", "Ash", "", "-a")
    platform = FakePlatform()
    service = ProxyService(store, platform)
    assert await service.handle(Incoming("source-1", "channel", "owner", "hello -a ")) == "proxy-1"
    assert platform.sent == [(ash.id, "hello")]
    assert platform.deleted == ["source-1"]
    assert await service.handle(Incoming("source-2", "channel", "owner", "-a")) is None


def test_voice_shortcut_on_a_suffix_only_tag(store):
    ash = store.add_member("owner", "Ash", "", "-a")
    with pytest.raises(ValueError, match="needs a proxy tag"):
        store.configure_tag_voice("owner", ash.id, "", "", None)
    # Clearing a shortcut on an existing suffix-only tag is accepted.
    store.configure_tag_voice("owner", ash.id, "", "-a", None)

    class NoVoices:
        def select_member_voice(self, *args):
            raise AssertionError("no voice is chosen when clearing")

    reply = voice_shortcut_reply(store, NoVoices(), "owner", "shortcut", ["Ash", "off", "text-a"], "p;")
    assert "-a" in reply


# --- bot commands on both platforms ----------------------------------------

async def test_stoat_commands_accept_a_suffix_only_template(tmp_path):
    database = tmp_path / "stoat.sqlite3"
    client = bot.create_bot("p;", str(database))
    store = Store(database)
    store.create_system("owner", "Crew")
    sent, send = _replies()
    ctx = SimpleNamespace(author=SimpleNamespace(id="owner"), send=send)

    await client.get_command("member").callback(ctx, "Ash", "text-a")
    ash = store.member_selected("owner", "Ash")
    assert store.proxy_tags(member_id=ash.id) == [ProxyTag("", "-a")]

    await client.get_command("memberproxy").callback(ctx, "Ash", "text-ash")
    assert sent[-1] == "Added proxy tag `text-ash` for **Ash**."
    await client.get_command("memberproxy").callback(ctx, "Ash", "", "-x")
    assert ProxyTag("", "-x") in store.proxy_tags(member_id=ash.id)

    form = store.create_form("owner", ash.id, "Night")
    await client.get_command("formproxy").callback(ctx, form.id, "text-n")
    assert store.proxy_tags(form_id=form.id) == [ProxyTag("", "-n")]
    assert store.match_member("owner", "hi -n")[0].name == "Night"

    await client.get_command("memberproxy").callback(ctx, "Ash")
    assert "`text-a`" in sent[-1] and "`text-ash`" in sent[-1]


async def test_fluxer_commands_accept_a_suffix_only_template(tmp_path, monkeypatch):
    database = tmp_path / "fluxer.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database)
    store.create_system("123", "Crew")
    sent, send = _replies()
    ctx = SimpleNamespace(author=SimpleNamespace(id=123), send=send)

    await commands["member"](ctx, "Ash", "text-a")
    ash = store.member_selected("123", "Ash")
    assert store.proxy_tags(member_id=ash.id) == [ProxyTag("", "-a")]

    await commands["memberproxy"](ctx, "Ash", "text-ash")
    assert sent[-1] == "Added proxy tag `text-ash` for **Ash**."

    form = store.create_form("123", ash.id, "Night")
    await commands["formproxy"](ctx, form.id, "text-n")
    assert store.proxy_tags(form_id=form.id) == [ProxyTag("", "-n")]


# --- dashboard API ---------------------------------------------------------

@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("PLURAPACK_SESSION_SECRET", "test-secret-that-is-longer-than-thirty-two-bytes")
    monkeypatch.setenv("PLURAPACK_COOKIE_SECURE", "false")
    value = Store(tmp_path / "web.sqlite3")
    system_id = value.create_system("owner", "Test System")
    return value, system_id, httpx.ASGITransport(app=create_app(value, static_root=None))


def _cookie():
    return {COOKIE_NAME: create_session_cookie(WebUser("owner", "Owner"))}


async def test_dashboard_saves_suffix_only_tags(api):
    store, system_id, transport = api
    member = store.add_member("owner", "Ash", "a:")
    form = store.create_form("owner", member.id, "Night")
    async with httpx.AsyncClient(transport=transport, base_url="http://test", cookies=_cookie()) as client:
        path = f"/api/systems/{system_id}/members/{member.id}"
        response = await client.put(f"{path}/proxy-tags", json={"proxyTags": [
            {"prefix": "", "suffix": "-a"}, {"prefix": "a:", "suffix": ""}]})
        assert response.status_code == 200
        assert response.json()["proxyTags"] == [{"prefix": "", "suffix": "-a"}, {"prefix": "a:", "suffix": ""}]

        response = await client.patch(path, json={"prefix": "", "suffix": "-a"})
        assert response.status_code == 200

        response = await client.put(f"{path}/forms/{form.id}/proxy-tags",
                                    json={"proxyTags": [{"suffix": "-n"}]})
        assert response.status_code == 200
        assert response.json()["proxyTags"] == [{"prefix": "", "suffix": "-n"}]

        response = await client.post(f"{path}/proxy-tags", json={"suffix": "-z"})
        assert response.status_code == 201

        empty = await client.put(f"{path}/proxy-tags", json={"proxyTags": [{"prefix": "", "suffix": ""}]})
        assert empty.status_code == 422
    assert store.match_member("owner", "hi -a")[0].id == member.id
    assert store.match_member("owner", "hi -n")[0].name == "Night"
    assert store.match_member("owner", "hi -z")[0].id == member.id


async def test_dashboard_creates_a_member_with_only_a_suffix(api):
    store, system_id, transport = api
    async with httpx.AsyncClient(transport=transport, base_url="http://test", cookies=_cookie()) as client:
        path = f"/api/systems/{system_id}/members"
        response = await client.post(path, json={"name": "Ash", "suffix": "-a"})
        assert response.status_code == 201
        response = await client.post(path, json={"name": "Birch", "proxy": "text-b"})
        assert response.status_code == 201
        assert (await client.post(path, json={"name": "Cedar"})).status_code == 422
    assert store.match_member("owner", "hi -a")[0].name == "Ash"
    assert store.match_member("owner", "hi -b")[0].name == "Birch"
