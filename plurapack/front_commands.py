"""Platform-neutral replies for the front command, including co-fronting.

``p;front`` shows who is fronting. ``p;front A B C`` makes those members the
whole front, in that order; the first one listed is the primary fronter that
autofront follows. ``p;front add A`` and ``p;front remove A`` change one part
of the front and keep everyone else, and ``p;front out`` clears it.
"""
from __future__ import annotations

import shlex

from .storage import Front, Store

FRONT_ADD = frozenset({"add", "+"})
FRONT_REMOVE = frozenset({"remove", "rm", "-"})
FRONT_OUT = frozenset({"out", "clear", "none"})


def front_usage(prefix: str) -> str:
    return (f"Usage: `{prefix}front` to see who is fronting, `{prefix}front MEMBER...` to switch "
            f"(several members co-front), `{prefix}front add MEMBER...`, "
            f"`{prefix}front remove MEMBER...`, or `{prefix}front out`.")


def _words(arguments: str) -> list[str]:
    """Split selectors, letting quotes keep a name with spaces together."""
    try:
        return shlex.split(arguments)
    except ValueError:
        return arguments.split()


def _name(front: Front) -> str:
    if front.form:
        return f"**{front.member.name}** as **{front.form.display_name}**"
    return f"**{front.member.name}**"


def _names(fronts: list[Front]) -> str:
    names = [_name(front) for front in fronts]
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _detail(front: Front) -> str:
    if front.form:
        return f"{_name(front)} (form `{front.form.id}`, member `{front.member.id}`)"
    return f"{_name(front)} (`{front.member.id}`)"


def fronters_summary(fronts: list[Front], prefix: str) -> str:
    """Describe the current front, listing every co-fronter."""
    if not fronts:
        return f"Nobody is fronting. Use `{prefix}front MEMBER...` to switch in."
    if len(fronts) == 1:
        return f"Fronting: {_detail(fronts[0])}."
    lines = "\n".join(f"{number}. {_detail(front)}" for number, front in enumerate(fronts, 1))
    return (f"Fronting now ({len(fronts)}):\n{lines}\n"
            "The first one listed is the primary fronter, which autofront follows.")


def _switched(fronts: list[Front]) -> str:
    if len(fronts) == 1:
        return f"Front switched to {_detail(fronts[0])}."
    return f"Front switched to {_names(fronts)}, co-fronting."


def _now(fronts: list[Front]) -> str:
    return f" Fronting now: {_names(fronts)}." if fronts else " Nobody is fronting now."


def _resolve(call, account_id: str, words: list[str]) -> list[Front]:
    """Run a front change, falling back to the whole text as one unquoted name."""
    try:
        return call(account_id, words)
    except PermissionError:
        if len(words) < 2:
            raise
        try:
            return call(account_id, [" ".join(words)])
        except (PermissionError, ValueError):
            pass
        raise


def front_reply(store: Store, account_id: str, arguments: str, prefix: str) -> str:
    """Show, switch, add to, take from, or clear the front, and say what happened."""
    words = _words(arguments.strip())
    try:
        if not words:
            return fronters_summary(store.current_fronts(account_id), prefix)
        action, rest = words[0].casefold(), words[1:]
        if action in FRONT_OUT and not rest:
            if store.system_for(account_id) is None:
                raise PermissionError("Create a system first.")
            store.clear_front(account_id)
            return "Front cleared. Nobody is fronting now."
        if action in FRONT_ADD and rest:
            before = {front.member.id for front in store.current_fronts(account_id)}
            fronts = _resolve(store.add_fronters, account_id, rest)
            added = [front for front in fronts if front.member.id not in before]
            changed = "Added " + _names(added) + " to the front." if added else "Front updated."
            return changed + _now(fronts)
        if action in FRONT_REMOVE and rest:
            before = store.current_fronts(account_id)
            fronts = _resolve(store.remove_fronters, account_id, rest)
            kept = {front.member.id for front in fronts}
            removed = [front for front in before if front.member.id not in kept]
            return f"Took {_names(removed)} out of the front." + _now(fronts)
        return _switched(_resolve(store.switch_fronts, account_id, words))
    except (PermissionError, ValueError) as error:
        return str(error)
