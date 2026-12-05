"""Tiny subtext written as "-# text"."""
from types import SimpleNamespace

import pytest

import plurapack.bot as bot
from plurapack.proxy import Incoming
from plurapack.speech import speech_parts
from plurapack.storage import Store
from plurapack.subtext import (markdown_to_stoat_subtext, stoat_subtext_to_markdown,
                               strip_subtext_markers)
from tests.test_fluxer_bot import make_fluxer_commands

SMALL = r"$\color{gray}\scriptsize\textsf{"


@pytest.mark.parametrize("content", [
    "-# hello world",
    "big line\n-# small line\nbig again",
    "-# 100% of $5 a_b {x} \\ ^~ #1 &",
    "> -# quoted subtext",
    "-# hi <@01ABCDEF> see https://example.test/page :smile: 😀 and **bold** done",
])
def test_stoat_subtext_round_trips(content):
    sent = markdown_to_stoat_subtext(content)
    assert sent != content and SMALL in sent
    assert stoat_subtext_to_markdown(sent) == content


def test_mentions_links_and_emoji_stay_outside_the_small_text():
    sent = markdown_to_stoat_subtext("-# ping <@01ABCDEF> at https://example.test :wave: 😀")
    for piece in ("<@01ABCDEF>", "https://example.test", ":wave:", "😀"):
        assert piece in sent
        assert SMALL + piece not in sent
    assert "-#" not in sent


@pytest.mark.parametrize("content", [
    "plain text", "-#nospace", "a -# b", "```\n-# code\n```", "",
])
def test_other_messages_are_left_alone(content):
    assert markdown_to_stoat_subtext(content) == content
    assert stoat_subtext_to_markdown(content) == content


def test_a_message_that_would_get_too_long_is_sent_as_written():
    content = "-# " + "x" * 1990
    assert markdown_to_stoat_subtext(content) == content


async def test_stoat_proxy_sends_small_text_and_reads_back_the_original():
    sent = {}

    class Masquerade:
        def __init__(self, **kwargs):
            pass

    class Channel:
        async def send(self, content, *, masquerade):
            sent["content"] = content
            return SimpleNamespace(id="proxy-id")

    async def edit_message(channel_id, proxy_id, *, content):
        sent["edited"] = content

    async def get_message(channel_id, proxy_id):
        return SimpleNamespace(content=sent["content"])

    state = SimpleNamespace(http=SimpleNamespace(edit_message=edit_message, get_message=get_message))
    platform = bot.StoatPlatform({"source": SimpleNamespace(get_channel=lambda: Channel())}, state,
                                 SimpleNamespace(MessageMasquerade=Masquerade))
    member = SimpleNamespace(name="Alex", avatar=None, color=None)
    await platform.send_proxy(Incoming("source", "c", "owner", "a:-# hi"), member, "hello\n-# psst")
    assert sent["content"].startswith("hello\n") and SMALL in sent["content"]
    assert await platform.proxy_content("c", "proxy-id") == "hello\n-# psst"
    await platform.edit_proxy("c", "proxy-id", "-# edited")
    assert SMALL + "edited}$" in sent["edited"]


def test_speech_does_not_read_the_subtext_marker():
    member = SimpleNamespace(speech_formatting=0)
    assert [part.text for part in speech_parts("hello\n-# quietly", member)] == ["hello\nquietly"]
    assert strip_subtext_markers("```\n-# code\n```") == "```\n-# code\n```"


async def test_fluxer_member_card_puts_details_in_subtext(tmp_path, monkeypatch):
    database = tmp_path / "card.sqlite3"
    commands = make_fluxer_commands(monkeypatch, database)
    store = Store(database)
    store.create_system("owner", "Crew")
    member = store.add_member("owner", "Alice", "a:")
    store.update_member("owner", member.id, alias="Ali")
    replies = []

    async def send(message, **kwargs):
        replies.append(message)

    ctx = SimpleNamespace(author=SimpleNamespace(id="owner"), send=send)
    await commands["viewmember"](ctx, selector="Alice")
    assert replies[0].startswith("**Alice**\n")
    assert f"\n-# ID: `{member.id}` | Nickname: `Ali`" in replies[0]
    assert "\n-# Avatar: None | Banner: None" in replies[0]
