"""Several members fronting at once (co-fronting)."""
import sqlite3

import pytest

from plurapack.storage import Store


@pytest.fixture
def store(tmp_path):
    value = Store(tmp_path / "cofront.sqlite3")
    value.create_system("owner", "Crew")
    value.add_member("owner", "Alex", "[alex]", "")
    value.add_member("owner", "Sam", "[sam]", "")
    value.add_member("owner", "Kit", "[kit]", "")
    return value


def ids(fronts):
    return [front.member.id for front in fronts]


def members(store):
    return (store.member_named("owner", "Alex"), store.member_named("owner", "Sam"),
            store.member_named("owner", "Kit"))


def test_switch_fronts_keeps_everyone_in_the_order_given(store):
    alex, sam, kit = members(store)
    fronts = store.switch_fronts("owner", [sam.id, alex.id])
    assert ids(fronts) == [sam.id, alex.id]
    assert ids(store.current_fronts("owner")) == [sam.id, alex.id]
    # The first one listed is the primary fronter for single-fronter callers.
    assert store.current_front("owner").member.id == sam.id

    # Switching again replaces the whole front.
    assert ids(store.switch_fronts("owner", [kit.id])) == [kit.id]


def test_switch_front_with_one_member_still_replaces_everyone(store):
    alex, sam, kit = members(store)
    store.switch_fronts("owner", [alex.id, sam.id])
    front = store.switch_front("owner", kit.id)
    assert front.member.id == kit.id
    assert ids(store.current_fronts("owner")) == [kit.id]


def test_add_and_remove_co_fronters_keep_the_rest(store):
    alex, sam, kit = members(store)
    store.switch_front("owner", alex.id)
    assert ids(store.add_fronters("owner", [sam.id, kit.id])) == [alex.id, sam.id, kit.id]
    # Adding someone already fronting keeps their place.
    assert ids(store.add_fronters("owner", [alex.id])) == [alex.id, sam.id, kit.id]
    assert ids(store.remove_fronters("owner", [sam.id])) == [alex.id, kit.id]
    assert ids(store.remove_fronters("owner", [alex.id, kit.id])) == []
    assert store.current_front("owner") is None


def test_adding_a_form_for_someone_fronting_switches_their_form(store):
    alex, sam, _ = members(store)
    form = store.create_form("owner", alex.id, "Sea")
    store.switch_fronts("owner", [alex.id, sam.id])
    fronts = store.add_fronters("owner", [form.id])
    assert ids(fronts) == [alex.id, sam.id]
    assert fronts[0].form.id == form.id and fronts[1].form is None


def test_forms_and_default_forms_apply_to_each_fronter(store):
    alex, sam, _ = members(store)
    sea = store.create_form("owner", alex.id, "Sea")
    sky = store.create_form("owner", sam.id, "Sky")
    store.configure_default_form("owner", sam.id, sky.id)
    fronts = store.switch_fronts("owner", [sea.id, sam.id])
    assert [front.form.id for front in fronts] == [sea.id, sky.id]


def test_bad_front_lists_change_nothing(store):
    alex, sam, _ = members(store)
    store.switch_fronts("owner", [alex.id, sam.id])
    with pytest.raises(PermissionError, match="nobody"):
        store.switch_fronts("owner", [alex.id, "nobody"])
    with pytest.raises(ValueError, match="more than once"):
        store.switch_fronts("owner", [alex.id, alex.id])
    with pytest.raises(ValueError, match="at least one"):
        store.switch_fronts("owner", [])
    with pytest.raises(ValueError, match="not fronting"):
        store.remove_fronters("owner", [store.member_named("owner", "Kit").id])
    assert ids(store.current_fronts("owner")) == [alex.id, sam.id]


def test_a_member_and_their_form_count_as_the_same_fronter(store):
    alex, _, _ = members(store)
    form = store.create_form("owner", alex.id, "Sea")
    with pytest.raises(ValueError, match="more than once"):
        store.switch_fronts("owner", [alex.id, form.id])


def test_autofront_follows_the_first_fronter(store):
    alex, sam, kit = members(store)
    store.configure_autofront("owner", True)
    store.switch_fronts("owner", [sam.id, alex.id])
    assert store.autoproxy("owner").member.id == sam.id
    # Adding a co-fronter leaves the primary fronter alone.
    store.add_fronters("owner", [kit.id])
    assert store.autoproxy("owner").member.id == sam.id
    # Removing the primary fronter passes autoproxy to the next one.
    store.remove_fronters("owner", [sam.id])
    assert store.autoproxy("owner").member.id == alex.id
    store.remove_fronters("owner", [alex.id, kit.id])
    assert store.autoproxy("owner").member is None
    # Adding to an empty front makes the new fronter primary.
    store.add_fronters("owner", [kit.id])
    assert store.autoproxy("owner").member.id == kit.id


def test_pinned_autoproxy_ignores_co_front_changes(store):
    alex, sam, _ = members(store)
    store.configure_autoproxy("owner", alex.id)
    store.switch_fronts("owner", [sam.id, alex.id])
    store.remove_fronters("owner", [alex.id])
    assert store.autoproxy("owner").member.id == alex.id


def test_deleting_a_fronter_keeps_the_other_fronters(store):
    alex, sam, _ = members(store)
    store.configure_autofront("owner", True)
    store.switch_fronts("owner", [alex.id, sam.id])
    store.delete_member("owner", alex.id)
    assert ids(store.current_fronts("owner")) == [sam.id]
    assert store.autoproxy("owner").member.id == sam.id


def test_deleting_a_form_keeps_its_member_fronting(store):
    alex, sam, _ = members(store)
    form = store.create_form("owner", alex.id, "Sea")
    store.switch_fronts("owner", [form.id, sam.id])
    store.delete_form("owner", form.id)
    fronts = store.current_fronts("owner")
    assert ids(fronts) == [alex.id, sam.id] and fronts[0].form is None


def test_system_fronts_lists_everyone_by_system_id(store):
    alex, sam, _ = members(store)
    system_id = store.system_for("owner")
    store.switch_fronts("owner", [sam.id, alex.id])
    assert ids(store.system_fronts(system_id)) == [sam.id, alex.id]
    assert store.system_front(system_id).member.id == sam.id


def test_an_older_single_front_database_keeps_its_front(tmp_path):
    path = tmp_path / "old.sqlite3"
    store = Store(path)
    store.create_system("owner", "Crew")
    alex = store.add_member("owner", "Alex", "[alex]", "")
    form = store.create_form("owner", alex.id, "Sea")
    system_id = store.system_for("owner")
    # Put back the table as it was before co-fronting: one fronter per system.
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE current_fronts")
        db.execute("""CREATE TABLE current_fronts (
            system_id TEXT PRIMARY KEY REFERENCES systems(id) ON DELETE CASCADE,
            member_id TEXT NOT NULL REFERENCES members(id),
            form_id TEXT REFERENCES forms(id))""")
        db.execute("INSERT INTO current_fronts VALUES (?,?,?)", (system_id, alex.id, form.id))

    reopened = Store(path)
    fronts = reopened.current_fronts("owner")
    assert ids(fronts) == [alex.id] and fronts[0].form.id == form.id
    sam = reopened.add_member("owner", "Sam", "[sam]", "")
    assert ids(reopened.add_fronters("owner", [sam.id])) == [alex.id, sam.id]
    # Opening again leaves the new table alone.
    assert ids(Store(path).current_fronts("owner")) == [alex.id, sam.id]


def test_front_command_switches_adds_removes_and_clears(store):
    from plurapack.front_commands import front_reply
    alex, sam, kit = members(store)

    assert front_reply(store, "owner", "", "p;").startswith("Nobody is fronting")
    reply = front_reply(store, "owner", "Alex Sam", "p;")
    assert reply == "Front switched to **Alex** and **Sam**, co-fronting."
    assert ids(store.current_fronts("owner")) == [alex.id, sam.id]

    listing = front_reply(store, "owner", "", "p;")
    assert listing.startswith("Fronting now (2):\n1. **Alex**")
    assert f"2. **Sam** (`{sam.id}`)" in listing

    reply = front_reply(store, "owner", "add Kit", "p;")
    assert reply == "Added **Kit** to the front. Fronting now: **Alex**, **Sam** and **Kit**."
    reply = front_reply(store, "owner", "remove Alex", "p;")
    assert reply == "Took **Alex** out of the front. Fronting now: **Sam** and **Kit**."
    assert ids(store.current_fronts("owner")) == [sam.id, kit.id]

    assert front_reply(store, "owner", "out", "p;") == "Front cleared. Nobody is fronting now."
    assert store.current_fronts("owner") == []


def test_front_command_with_one_member_keeps_the_old_reply(store):
    from plurapack.front_commands import front_reply
    alex, _, _ = members(store)
    form = store.create_form("owner", alex.id, "Sea")
    assert front_reply(store, "owner", form.id, "p;") == (
        f"Front switched to **Alex** as **Sea** (form `{form.id}`, member `{alex.id}`).")
    assert front_reply(store, "owner", "", "p;") == (
        f"Fronting: **Alex** as **Sea** (form `{form.id}`, member `{alex.id}`).")


def test_front_command_accepts_names_with_spaces(tmp_path):
    from plurapack.front_commands import front_reply
    store = Store(tmp_path / "spaces.sqlite3")
    store.create_system("owner", "Crew")
    mary = store.add_member("owner", "Mary Ann", "[m]", "")
    sam = store.add_member("owner", "Sam", "[s]", "")
    # Unquoted, the whole text is tried as one name when the words don't all match.
    front_reply(store, "owner", "Mary Ann", "p;")
    assert ids(store.current_fronts("owner")) == [mary.id]
    # Quotes keep a name together beside other members.
    front_reply(store, "owner", '"Mary Ann" Sam', "p;")
    assert ids(store.current_fronts("owner")) == [mary.id, sam.id]


def test_front_command_errors_leave_the_front_alone(store):
    from plurapack.front_commands import front_reply
    alex, sam, _ = members(store)
    store.switch_fronts("owner", [alex.id, sam.id])
    assert "not found" in front_reply(store, "owner", "Alex Nobody", "p;")
    assert "more than once" in front_reply(store, "owner", "Alex Alex", "p;")
    assert "not fronting" in front_reply(store, "owner", "remove Kit", "p;")
    assert ids(store.current_fronts("owner")) == [alex.id, sam.id]
