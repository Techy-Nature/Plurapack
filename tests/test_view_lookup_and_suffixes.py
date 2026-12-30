"""p;view / p;viewinfo lookups by name, and suffix proxy tags with stray whitespace."""
from types import SimpleNamespace

import pytest

from plurapack.bot import create_bot
from plurapack.storage import Store, strip_proxy_tag
from plurapack.web_models import MemberPatch


def _recorder():
    sent = []

    async def send(*args, **kwargs):
        sent.append((args, kwargs))
        return SimpleNamespace(id="posted", channel_id="channel")

    return sent, send


# --- suffix proxies -------------------------------------------------------

@pytest.mark.parametrize("content", [
    "a:hello -a", "a:hello -a ", "a:hello -a\n", " a:hello -a", "a:hello -a​", "a:hello -a ",
])
def test_suffix_tag_matches_despite_invisible_edges(content):
    assert strip_proxy_tag(content, "a:", "-a") == "hello"


def test_suffix_tag_still_requires_the_suffix():
    assert strip_proxy_tag("a:hello", "a:", "-a") is None
    assert strip_proxy_tag("a:hello -b ", "a:", "-a") is None


def test_store_matches_a_suffix_member_with_a_trailing_space(tmp_path):
    store = Store(tmp_path / "suffix.sqlite3")
    store.create_system("owner", "Crew")
    alice = store.add_member("owner", "Alice", "{", "}")
    member, body, _ = store.match_proxy("owner", "{hi there} ")
    assert (member.id, body) == (alice.id, "hi there")


# --- names as selectors ---------------------------------------------------

def test_member_without_alias_is_found_by_name(tmp_path):
    store = Store(tmp_path / "name.sqlite3")
    store.create_system("owner", "Crew")
    alice = store.add_member("owner", "Alice", "a:")
    assert alice.alias is None
    assert store.member_selected("owner", "Alice").id == alice.id
    assert store.member_selected("owner", "alice").id == alice.id
    assert store.public_info_selected("owner", "Alice").id == alice.id
    assert store.viewable_member_selected("owner", "alice").id == alice.id


def test_another_members_proxy_prefix_never_hides_a_name(tmp_path):
    store = Store(tmp_path / "shadow.sqlite3")
    store.create_system("owner", "Crew")
    store.add_member("owner", "Morana", "Alice")  # a prefix that happens to spell a name
    alice = store.add_member("owner", "Alice", "a:")
    assert store.member_selected("owner", "Alice").id == alice.id
    assert store.public_info_selected("owner", "Alice").id == alice.id


def test_alias_still_wins_over_another_members_name(tmp_path):
    store = Store(tmp_path / "alias.sqlite3")
    store.create_system("owner", "Crew")
    store.add_member("owner", "Al", "x:")
    alice = store.add_member("owner", "Alice", "a:", alias="Al2")
    store.update_member("owner", alice.id, alias="al")
    assert store.member_selected("owner", "al").id == alice.id


def test_dashboard_name_edits_are_trimmed(tmp_path):
    assert MemberPatch(name="Alice ").name == "Alice"
    with pytest.raises(ValueError):
        MemberPatch(name="   ")
    store = Store(tmp_path / "trim.sqlite3")
    store.create_system("owner", "Crew")
    alice = store.add_member("owner", "Alice", "a:")
    assert store.update_member("owner", alice.id, name="Alice\n").name == "Alice"


def test_names_saved_with_spaces_are_repaired_and_still_found(tmp_path):
    database = tmp_path / "legacy.sqlite3"
    store = Store(database)
    store.create_system("owner", "Crew")
    alice = store.add_member("owner", "Alice", "a:")
    with store.connect() as db:  # what an older dashboard edit could save
        db.execute("UPDATE members SET name='Alice ' WHERE id=?", (alice.id,))
    assert store.member_selected("owner", "Alice").id == alice.id  # found even before repair
    repaired = Store(database)  # startup migration
    assert repaired.member_selected("owner", alice.id).name == "Alice"


def test_view_names_stay_inside_your_own_system(tmp_path):
    store = Store(tmp_path / "scoped.sqlite3")
    store.create_system("friend", "Friend System")
    mine = store.add_member("friend", "Alice", "a:")
    store.create_system("stranger", "Elsewhere")
    theirs = store.add_member("stranger", "Alice", "b:")
    # A shared name is not ambiguous: each person sees their own Alice.
    assert store.viewable_member_selected("friend", "Alice").id == mine.id
    assert store.viewable_member_selected("stranger", "Alice").id == theirs.id
    # Stable IDs still reach anyone's member.
    assert store.viewable_member_selected("friend", theirs.id).id == theirs.id


# --- the Stoat commands ---------------------------------------------------

async def test_viewinfo_by_name_works_when_another_system_shares_it(tmp_path):
    database = tmp_path / "viewinfo.sqlite3"
    store = Store(database)
    store.create_system("friend", "Friend System")
    store.add_member("friend", "Alice", "a:", description="Hey..")
    store.create_system("stranger", "Elsewhere")
    store.add_member("stranger", "Alice", "b:", description="Someone else")
    sent, send = _recorder()
    ctx = SimpleNamespace(author=SimpleNamespace(id="friend"), send=send)
    bot = create_bot("p;", str(database))

    await bot.get_command("viewinfo").callback(ctx, selector="Alice")

    embed = sent[0][1]["embeds"][0]
    assert embed.title == "Alice"
    assert embed.description.startswith("Hey..")


async def test_view_with_nothing_after_it_shows_your_system(tmp_path):
    database = tmp_path / "view-own.sqlite3"
    store = Store(database)
    system_id = store.create_system("friend", "Friend System")
    sent, send = _recorder()
    ctx = SimpleNamespace(author=SimpleNamespace(id="friend"), send=send)
    bot = create_bot("p;", str(database))

    await bot.get_command("view").callback(ctx)

    embed = sent[0][1]["embeds"][0]
    assert f"`{system_id}`" in embed.description


@pytest.mark.parametrize("command", ["view", "viewinfo"])
async def test_unlinked_account_is_told_how_to_connect(tmp_path, command):
    database = tmp_path / f"{command}-unlinked.sqlite3"
    store = Store(database)
    store.create_system("friend", "Friend System")
    store.add_member("friend", "Alice", "a:")
    sent, send = _recorder()
    ctx = SimpleNamespace(author=SimpleNamespace(id="other-account"), send=send)
    bot = create_bot("p;", str(database))

    await bot.get_command(command).callback(ctx, selector="Alice")

    text = sent[0][0][0]
    assert "isn't connected to a system" in text
    assert "p;verify" in text


# --- which name each place shows -------------------------------------------

def test_cards_title_the_real_name_and_list_the_nickname_below(tmp_path):
    from plurapack.bot import _member_embed, _profile_embed
    import stoat

    store = Store(tmp_path / "cards.sqlite3")
    store.create_system("owner", "Crew")
    plain = store.add_member("owner", "Morana", "m:")
    aliased = store.add_member("owner", "Alice Whitlock", "a:")
    aliased = store.update_member("owner", aliased.id, alias="Ali")

    assert _member_embed(stoat, store, plain).title == "Morana"
    assert "**Nickname:**" not in _member_embed(stoat, store, plain).description

    for card in (_member_embed(stoat, store, aliased), _profile_embed(stoat, store, aliased)):
        assert card.title == "Alice Whitlock"
        assert "**Nickname:** `Ali`" in card.description


def test_proxies_always_use_the_normal_name_with_the_system_tag(tmp_path):
    store = Store(tmp_path / "proxy-name.sqlite3")
    store.create_system("owner", "Crew")
    store.configure_system_tag("owner", "| Crew")
    alice = store.add_member("owner", "Alice", "a:")
    alice = store.update_member("owner", alice.id, alias="Ali")
    member, body, _ = store.match_proxy("owner", "a:hi")
    assert store.proxy_name(member) == "Alice | Crew"


@pytest.mark.parametrize("content", ["A-hello", "a-hello", "  A-hello  "])
def test_prefix_tag_ignores_capitalization(content):
    assert strip_proxy_tag(content, "a-", ignore_case=True) == "hello"


def test_suffix_tag_ignores_capitalization():
    assert strip_proxy_tag("hello -A", "", "-a", ignore_case=True) == "hello"  # suffix-only tag
    assert strip_proxy_tag("hello -A", "", "-a") is None
    assert strip_proxy_tag("{hello -A", "{", "-a", ignore_case=True) == "hello"
    assert strip_proxy_tag("{hello -A", "{", "-a") is None


def test_store_matches_a_proxy_tag_in_any_capitalization(tmp_path):
    store = Store(tmp_path / "caseless.sqlite3")
    store.create_system("owner", "Crew")
    alice = store.add_member("owner", "Alice", "a-")
    for content in ("a-text", "A-text"):
        member, body = store.match_member("owner", content)
        assert (member.id, body) == (alice.id, "text")


def test_exact_capitalization_wins_when_two_tags_differ_only_by_case(tmp_path):
    store = Store(tmp_path / "exact.sqlite3")
    store.create_system("owner", "Crew")
    lower = store.add_member("owner", "Lower", "a-")
    upper = store.add_member("owner", "Upper", "A-")
    assert store.match_member("owner", "a-text")[0].id == lower.id
    assert store.match_member("owner", "A-text")[0].id == upper.id
