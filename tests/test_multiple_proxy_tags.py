import pytest

from plurapack.storage import ProxyTag, Store


def test_member_can_match_multiple_proxy_tags(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    store.create_system("owner", "System")
    member = store.add_member("owner", "Alex", "[a]", "")
    store.configure_member_proxy("owner", member.id, "A:", ":A")

    assert [(tag.prefix, tag.suffix) for tag in store.proxy_tags(member_id=member.id)] == [
        ("[a]", ""), ("A:", ":A")
    ]
    assert store.match_member("owner", "[a] first")[1] == "first"
    assert store.match_member("owner", "A: second :A")[1] == "second"
    assert store.member_selected("owner", "A:").id == member.id


def test_form_can_match_multiple_tags_and_remove_one(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    store.create_system("owner", "System")
    member = store.add_member("owner", "Alex", "[a]")
    form = store.create_form("owner", member.id, "Formal", prefix="F:")
    store.configure_form_proxy("owner", form.id, "formal:", ":formal")

    assert store.match_member("owner", "F: hello")[0].name == "Formal"
    assert store.match_member("owner", "formal: hello :formal")[0].name == "Formal"
    store.remove_proxy_tag("owner", form.id, "F:", form=True)
    assert store.match_member("owner", "F: hello") is None
    assert store.match_member("owner", "formal: hello :formal")[1] == "hello"


def test_proxy_tag_limit_and_atomic_replacement(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    store.create_system("owner", "System")
    member = store.add_member("owner", "Alex", "tag-0:")
    store.replace_proxy_tags("owner", member.id, [ProxyTag(f"tag-{index}:") for index in range(100)])

    assert len(store.proxy_tags(member_id=member.id)) == 100
    with pytest.raises(ValueError, match="at most 100"):
        store.configure_member_proxy("owner", member.id, "overflow:")
    with pytest.raises(ValueError, match="at most 100"):
        store.replace_proxy_tags("owner", member.id, [ProxyTag(f"new-{index}:") for index in range(101)])
    assert len(store.proxy_tags(member_id=member.id)) == 100


def test_reopening_legacy_columns_does_not_duplicate_or_self_collide(tmp_path):
    database = tmp_path / "db.sqlite3"
    store = Store(database)
    store.create_system("owner", "System")
    member = store.add_member("owner", "Alex", "member:")
    form = store.create_form("owner", member.id, "Formal", prefix="form:")

    # Simulate an old database whose denormalized primary column is stale. The
    # normalized rows remain authoritative once proxy_tags exists.
    with store.connect() as db:
        db.execute("UPDATE forms SET prefix='stale:',suffix='' WHERE id=?", (form.id,))

    reopened = Store(database)
    assert [(tag.prefix, tag.suffix) for tag in reopened.proxy_tags(form_id=form.id)] == [("form:", "")]
    reopened.replace_proxy_tags("owner", form.id, [ProxyTag("form:")], form=True)
    assert [(tag.prefix, tag.suffix) for tag in reopened.proxy_tags(form_id=form.id)] == [("form:", "")]
    assert reopened.form_selected("owner", form.id)[0].prefix == "form:"


@pytest.mark.parametrize("content", [
    "M< hello",
    "M<hello",
    "M&lt; hello",   # clients that send HTML entities
    "M\\< hello",    # clients that send Markdown escapes
])
def test_angle_bracket_prefix_matches_plain_and_escaped_content(tmp_path, content):
    store = Store(tmp_path / "db.sqlite3")
    store.create_system("owner", "System")
    member = store.add_member("owner", "Morana", "x:", "")
    store.replace_proxy_tags("owner", member.id, [ProxyTag("M<")])

    assert store.proxy_tags(member_id=member.id) == [ProxyTag("M<", "")]
    matched = store.match_member("owner", content)
    assert matched is not None
    assert matched[0].name == "Morana"
    assert matched[1] == "hello"


@pytest.mark.parametrize("content", ["<&hi&>", "&lt;&amp;hi&amp;&gt;", "\\<&hi&\\>"])
def test_special_character_prefix_and_suffix_match(tmp_path, content):
    store = Store(tmp_path / "db.sqlite3")
    store.create_system("owner", "System")
    member = store.add_member("owner", "Alex", "<&", "&>")

    assert store.match_member("owner", content)[1] == "hi"


def test_escaped_spelling_does_not_match_a_different_tag(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    store.create_system("owner", "System")
    store.add_member("owner", "Morana", "M<", "")

    assert store.match_member("owner", "M hello") is None
    assert store.match_member("owner", "M< ") is None
