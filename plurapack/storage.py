from __future__ import annotations

import hashlib
import html
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Iterator

from .voice import normalize_voice_settings


MAX_PROXY_TAGS = 100
MAX_API_TOKENS = 25
API_TOKEN_SCOPES = ("read:public", "read:private", "write")
# Member fields that can be hidden from the public API while the member stays visible.
PRIVACY_FIELDS = ("description", "pronouns", "avatar", "banner", "color", "forms")


def short_hash(length: int) -> str:
    """Return a cryptographically random, lowercase SHA-256 fragment."""
    return hashlib.sha256(secrets.token_bytes(32)).hexdigest()[:length]


def new_profile_id(db: sqlite3.Connection) -> str:
    """Return an unused ID from the namespace shared by members and forms."""
    while True:
        value = short_hash(5)
        member = db.execute("SELECT 1 FROM members WHERE id=?", (value,)).fetchone()
        form = db.execute("SELECT 1 FROM forms WHERE id=?", (value,)).fetchone()
        if member is None and form is None:
            return value


def new_group_id(db: sqlite3.Connection) -> str:
    """Return an unused eight-character group code."""
    while True:
        value = short_hash(8)
        if db.execute("SELECT 1 FROM groups WHERE id=?", (value,)).fetchone() is None:
            return value



_MARKDOWN_ESCAPABLE = frozenset("\\`*_{}[]<>()#+-.!|~:")


def _tag_spellings(tag: str) -> list[str]:
    """The ways a chat client may send *tag* in a message's raw content.

    Some clients escape characters like ``<`` ``>`` and ``&`` before sending,
    either as HTML entities (``&lt;``) or as Markdown escapes (``\\<``). The
    plain spelling always comes first so it wins when several match.
    """
    entities = html.escape(tag, quote=False)
    markdown = "".join("\\" + char if char in _MARKDOWN_ESCAPABLE else char for char in tag)
    return list(dict.fromkeys((tag, entities, markdown)))


# Whitespace a phone keyboard or chat client can leave around a message without the
# writer seeing it: ordinary spaces and newlines, plus zero-width characters.
_INVISIBLE_EDGES = " \t\r\n\u00a0\u200b\u200c\u200d\u2060\ufeff"


def _starts_with(text: str, start: str, ignore_case: bool) -> bool:
    if not ignore_case:
        return text.startswith(start)
    return text[:len(start)].casefold() == start.casefold()


def _ends_with(text: str, end: str, ignore_case: bool) -> bool:
    if not ignore_case:
        return text.endswith(end)
    return len(text) >= len(end) and text[len(text) - len(end):].casefold() == end.casefold()


def strip_proxy_tag(content: str, prefix: str, suffix: str = "", *,
                    ignore_case: bool = False) -> str | None:
    """Return the trimmed body when *content* uses this proxy tag, else ``None``.

    A tag may have a prefix, a suffix, or both, so ``hello-a`` uses the
    suffix-only tag ``text-a``. Invisible characters around the message are
    ignored first, so a trailing space left by a phone keyboard does not stop a
    suffix like ``-a`` from matching. With *ignore_case*, ``A-text`` matches the
    tag ``a-``. A message that is only the tag has no body and is not proxied.
    """
    if not prefix and not suffix:
        return None
    content = content.strip(_INVISIBLE_EDGES)
    for start in _tag_spellings(prefix):
        if not _starts_with(content, start, ignore_case):
            continue
        rest = content[len(start):]
        if not suffix:
            return rest.strip() or None
        # Longest spelling first: "hi \-a" must lose the whole escaped "\-a", not
        # leave a stray backslash behind after matching the plain "-a".
        for end in sorted(_tag_spellings(suffix), key=len, reverse=True):
            if _ends_with(rest, end, ignore_case):
                return rest[:len(rest) - len(end)].strip() or None
    return None

# The placeholder people type for the message body, as in ``a:text`` or ``text-a``.
# "text" only counts when it is not part of a longer word, so a prefix like
# ``context:`` is never split.
_TEXT_PLACEHOLDER = re.compile(r"(?<![^\W_])text(?![^\W_])", re.IGNORECASE)


def proxy_tag_arguments(first: str, second: str = "") -> tuple[str, str]:
    """Turn command arguments into a ``(prefix, suffix)`` pair.

    ``PREFIX [SUFFIX]`` is used as typed. A single argument written as a
    template, the way Plurapack shows tags back (``text-a``, ``a:text``,
    ``[text]``), is split around ``text`` so a suffix-only tag can be typed.
    An argument without ``text``, or with it more than once, stays a prefix.
    """
    first, second = (first or "").strip(), (second or "").strip()
    if second or len(_TEXT_PLACEHOLDER.findall(first)) != 1:
        return first, second
    prefix, suffix = (part.strip() for part in _TEXT_PLACEHOLDER.split(first, maxsplit=1))
    if not prefix and not suffix:
        return first, second
    return prefix, suffix


@dataclass(frozen=True)
class Member:
    id: str
    system_id: str
    name: str
    prefix: str
    suffix: str
    avatar: str | None
    color: str | None
    voice_reference: str | None
    voice_source: str
    voice_settings: str
    playback: str
    speech_formatting: int
    strikethrough_speech: str
    alias: str | None
    default_form_id: str | None
    description: str
    pronouns: str | None
    banner: str | None


@dataclass(frozen=True)
class System:
    id: str
    display_name: str
    description: str
    logo: str | None
    system_tag: str | None
    show_system_tag: int
    banner: str | None


@dataclass(frozen=True)
class Form:
    """An alternate presentation connected to one permanent member ID."""
    id: str
    member_id: str
    display_name: str
    avatar: str | None
    soma: str
    pronouns: str | None
    prefix: str
    suffix: str
    banner: str | None
    nickname: str | None = None


# Nicknames and aliases are short selectors typed in commands.
SELECTOR_NAME = re.compile(r"[^\s:]{1,24}")


@dataclass(frozen=True)
class Front:
    member: Member
    form: Form | None


@dataclass(frozen=True)
class Autoproxy:
    """A system's independent autoproxy selection and front-following preference."""
    member: Member | None
    autofront: bool


@dataclass(frozen=True)
class ProxyTag:
    """One of the proxy tags assigned to a member or form."""
    prefix: str
    suffix: str = ""


@dataclass(frozen=True)
class Group:
    id: str
    system_id: str
    name: str
    alias: str
    avatar: str | None
    banner: str | None = None


@dataclass(frozen=True)
class Voice:
    id: str
    member_id: str
    name: str
    storage_id: str
    storage_provider: str
    is_default: bool
    created_at: int
    updated_at: int
    created_by: str


@dataclass(frozen=True)
class SystemPrivacy:
    """What the public API may show for a whole system; everything starts private."""
    system_public: bool = False
    front_public: bool = False


@dataclass(frozen=True)
class MemberPrivacy:
    public: bool = False
    hidden_fields: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ApiToken:
    """A hashed, system-scoped credential for outside tools; the secret is never stored."""
    id: str
    system_id: str
    name: str
    scope: str
    created_by: str
    created_at: int
    last_used_at: int | None


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            try:
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                raise RuntimeError(
                    f"Cannot create database parent directory for '{self.path}': {error}"
                ) from error
        self._initialize()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 5000")
        try:
            yield db
        except BaseException:
            db.rollback()
            raise
        else:
            db.commit()
        finally:
            db.close()

    def _initialize(self) -> None:
        with self.connect() as db:
            # WAL lets the bot and short-lived web requests read concurrently
            # while retaining SQLite's single-writer safety.
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS systems (
                    id TEXT PRIMARY KEY CHECK(length(id)=10), display_name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '', logo TEXT,
                    system_tag TEXT, show_system_tag INTEGER NOT NULL DEFAULT 1,
                    banner TEXT,
                        CHECK(show_system_tag IN (0,1))
                );
                CREATE TABLE IF NOT EXISTS owners (
                    account_id TEXT PRIMARY KEY, system_id TEXT NOT NULL REFERENCES systems(id)
                );
                CREATE TABLE IF NOT EXISTS members (
                    id TEXT PRIMARY KEY CHECK(length(id)=5), system_id TEXT NOT NULL REFERENCES systems(id),
                    name TEXT NOT NULL COLLATE NOCASE, prefix TEXT NOT NULL, suffix TEXT NOT NULL,
                    avatar TEXT, color TEXT, voice_reference TEXT,
                    voice_source TEXT NOT NULL DEFAULT 'legacy_clone'
                        CHECK(voice_source IN ('generic','custom','legacy_clone')),
                    voice_settings TEXT NOT NULL DEFAULT '{}',
                    playback TEXT NOT NULL DEFAULT 'off' CHECK(playback IN ('off','local','send','both')),
                    speech_formatting INTEGER NOT NULL DEFAULT 0,
                    strikethrough_speech TEXT NOT NULL DEFAULT 'normal',
                    default_form_id TEXT REFERENCES forms(id) ON DELETE SET NULL,
                    description TEXT NOT NULL DEFAULT '',
                    pronouns TEXT,
                    banner TEXT,
                    UNIQUE(system_id, name), UNIQUE(system_id, prefix, suffix)
                );
                CREATE TABLE IF NOT EXISTS links (
                    token_hash TEXT PRIMARY KEY, system_id TEXT NOT NULL REFERENCES systems(id),
                    created_by TEXT NOT NULL, expires_at INTEGER NOT NULL, used_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS login_attempts (
                    id TEXT PRIMARY KEY, code_hash TEXT NOT NULL UNIQUE,
                    browser_secret_hash TEXT NOT NULL,
                    created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
                    verified_account_id TEXT, verified_username TEXT,
                    consumed_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS login_attempts_expiry
                    ON login_attempts(expires_at);
                CREATE TABLE IF NOT EXISTS proxied_messages (
                    proxy_message_id TEXT PRIMARY KEY, source_message_id TEXT NOT NULL UNIQUE,
                    channel_id TEXT NOT NULL, system_id TEXT NOT NULL, member_id TEXT NOT NULL,
                    owner_account_id TEXT NOT NULL, created_at INTEGER NOT NULL DEFAULT (unixepoch()),
                    deleted_at INTEGER, voice_id TEXT, FOREIGN KEY(member_id) REFERENCES members(id)
                );
                CREATE TABLE IF NOT EXISTS forms (
                    id TEXT PRIMARY KEY CHECK(length(id)=5),
                    member_id TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
                    display_name TEXT NOT NULL, avatar TEXT, soma TEXT NOT NULL DEFAULT '', pronouns TEXT,
                    prefix TEXT NOT NULL DEFAULT '', suffix TEXT NOT NULL DEFAULT '', banner TEXT,
                    nickname TEXT,
                    UNIQUE(member_id, display_name)
                );
                -- One row per member fronting; position keeps the order they were
                -- listed in, and the first one is the primary fronter.
                CREATE TABLE IF NOT EXISTS current_fronts (
                    system_id TEXT NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
                    member_id TEXT NOT NULL REFERENCES members(id),
                    form_id TEXT REFERENCES forms(id),
                    position INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(system_id, member_id)
                );
                CREATE TABLE IF NOT EXISTS autoproxy_settings (
                    system_id TEXT PRIMARY KEY REFERENCES systems(id) ON DELETE CASCADE,
                    member_id TEXT REFERENCES members(id) ON DELETE SET NULL,
                    autofront INTEGER NOT NULL DEFAULT 0 CHECK(autofront IN (0,1))
                );
                CREATE TABLE IF NOT EXISTS system_tag_overrides (
                    system_id TEXT NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
                    scope_type TEXT NOT NULL CHECK(scope_type IN ('server','channel')),
                    scope_id TEXT NOT NULL,
                    show_system_tag INTEGER NOT NULL CHECK(show_system_tag IN (0,1)),
                    PRIMARY KEY(system_id, scope_type, scope_id)
                );
                -- Servers where a system's speech is never generated.
                CREATE TABLE IF NOT EXISTS voice_muted_servers (
                    system_id TEXT NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
                    server_id TEXT NOT NULL,
                    PRIMARY KEY(system_id, server_id)
                );
                -- Group chats where a system's speech is never generated; '*' means every group chat.
                CREATE TABLE IF NOT EXISTS voice_muted_group_chats (
                    system_id TEXT NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
                    channel_id TEXT NOT NULL,
                    PRIMARY KEY(system_id, channel_id)
                );
                CREATE TABLE IF NOT EXISTS proxy_tags (
                    id INTEGER PRIMARY KEY,
                    system_id TEXT NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
                    member_id TEXT REFERENCES members(id) ON DELETE CASCADE,
                    form_id TEXT REFERENCES forms(id) ON DELETE CASCADE,
                    prefix TEXT NOT NULL,
                    suffix TEXT NOT NULL DEFAULT '',
                    voice_id TEXT,
                    CHECK((member_id IS NOT NULL) <> (form_id IS NOT NULL)),
                    UNIQUE(system_id, prefix, suffix)
                );
                CREATE TABLE IF NOT EXISTS groups (
                    id TEXT PRIMARY KEY CHECK(length(id)=8),
                    system_id TEXT NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
                    name TEXT NOT NULL COLLATE NOCASE, alias TEXT NOT NULL COLLATE NOCASE,
                    avatar TEXT, banner TEXT, UNIQUE(system_id,name), UNIQUE(system_id,alias)
                );
                CREATE TABLE IF NOT EXISTS group_members (
                    group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                    member_id TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
                    PRIMARY KEY(group_id,member_id)
                );
                CREATE TABLE IF NOT EXISTS active_groups (
                    system_id TEXT PRIMARY KEY REFERENCES systems(id) ON DELETE CASCADE,
                    group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS voices (
                    id TEXT PRIMARY KEY, member_id TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
                    name TEXT NOT NULL, storage_id TEXT NOT NULL UNIQUE,
                    storage_provider TEXT NOT NULL, is_default INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, created_by TEXT NOT NULL,
                    CHECK(is_default IN (0,1)), UNIQUE(member_id, name COLLATE NOCASE)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_default_voice_per_member
                    ON voices(member_id) WHERE is_default=1;
                -- Public API visibility. A missing row means private.
                CREATE TABLE IF NOT EXISTS system_privacy (
                    system_id TEXT PRIMARY KEY REFERENCES systems(id) ON DELETE CASCADE,
                    system_public INTEGER NOT NULL DEFAULT 0 CHECK(system_public IN (0,1)),
                    front_public INTEGER NOT NULL DEFAULT 0 CHECK(front_public IN (0,1))
                );
                CREATE TABLE IF NOT EXISTS member_privacy (
                    member_id TEXT PRIMARY KEY REFERENCES members(id) ON DELETE CASCADE,
                    public INTEGER NOT NULL DEFAULT 0 CHECK(public IN (0,1)),
                    hidden_fields TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS group_privacy (
                    group_id TEXT PRIMARY KEY REFERENCES groups(id) ON DELETE CASCADE,
                    public INTEGER NOT NULL DEFAULT 0 CHECK(public IN (0,1))
                );
                CREATE TABLE IF NOT EXISTS api_tokens (
                    id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE,
                    system_id TEXT NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    scope TEXT NOT NULL CHECK(scope IN ('read:public','read:private','write')),
                    created_by TEXT NOT NULL, created_at INTEGER NOT NULL, last_used_at INTEGER
                );
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(members)")}
            if "color" not in columns:
                db.execute("ALTER TABLE members ADD COLUMN color TEXT")
            if "voice_source" not in columns:
                # Existing non-null references predate source tracking and were
                # historically Chatterbox clone references.
                db.execute("ALTER TABLE members ADD COLUMN voice_source TEXT NOT NULL DEFAULT 'legacy_clone'")
                db.execute("""UPDATE members SET voice_source='custom'
                    WHERE EXISTS (SELECT 1 FROM voices v WHERE v.member_id=members.id
                    AND members.voice_reference=v.storage_id || '.wav')""")
            if "speech_formatting" not in columns:
                db.execute("ALTER TABLE members ADD COLUMN speech_formatting INTEGER NOT NULL DEFAULT 0")
            if "strikethrough_speech" not in columns:
                db.execute("ALTER TABLE members ADD COLUMN strikethrough_speech TEXT NOT NULL DEFAULT 'normal'")
            if "alias" not in columns:
                db.execute("ALTER TABLE members ADD COLUMN alias TEXT")
            if "default_form_id" not in columns:
                db.execute("ALTER TABLE members ADD COLUMN default_form_id TEXT")
            if "description" not in columns:
                db.execute("ALTER TABLE members ADD COLUMN description TEXT NOT NULL DEFAULT ''")
            if "pronouns" not in columns:
                db.execute("ALTER TABLE members ADD COLUMN pronouns TEXT")
            if "banner" not in columns:
                db.execute("ALTER TABLE members ADD COLUMN banner TEXT")
            self._trim_member_names(db)
            form_columns = {row[1] for row in db.execute("PRAGMA table_info(forms)")}
            if "pronouns" not in form_columns:
                db.execute("ALTER TABLE forms ADD COLUMN pronouns TEXT")
            if "prefix" not in form_columns:
                db.execute("ALTER TABLE forms ADD COLUMN prefix TEXT NOT NULL DEFAULT ''")
            if "suffix" not in form_columns:
                db.execute("ALTER TABLE forms ADD COLUMN suffix TEXT NOT NULL DEFAULT ''")
            if "banner" not in form_columns:
                db.execute("ALTER TABLE forms ADD COLUMN banner TEXT")
            if "nickname" not in form_columns:
                db.execute("ALTER TABLE forms ADD COLUMN nickname TEXT")
            system_columns = {row[1] for row in db.execute("PRAGMA table_info(systems)")}
            if "description" not in system_columns:
                db.execute("ALTER TABLE systems ADD COLUMN description TEXT NOT NULL DEFAULT ''")
            if "logo" not in system_columns:
                db.execute("ALTER TABLE systems ADD COLUMN logo TEXT")
            if "system_tag" not in system_columns:
                db.execute("ALTER TABLE systems ADD COLUMN system_tag TEXT")
            if "show_system_tag" not in system_columns:
                db.execute("ALTER TABLE systems ADD COLUMN show_system_tag INTEGER NOT NULL DEFAULT 1")
            if "banner" not in system_columns:
                db.execute("ALTER TABLE systems ADD COLUMN banner TEXT")
            groups_sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='groups'"
            ).fetchone()[0]
            if "length(id)=5" in groups_sql.replace(" ", ""):
                groups = db.execute("SELECT * FROM groups").fetchall()
                memberships = db.execute("SELECT * FROM group_members").fetchall()
                active = db.execute("SELECT * FROM active_groups").fetchall()
                replacements: dict[str, str] = {}
                for row in groups:
                    replacement = short_hash(8)
                    while replacement in replacements.values():
                        replacement = short_hash(8)
                    replacements[row["id"]] = replacement
                db.execute("DELETE FROM active_groups")
                db.execute("DELETE FROM group_members")
                db.execute("DROP TABLE groups")
                db.execute("""CREATE TABLE groups (
                    id TEXT PRIMARY KEY CHECK(length(id)=8),
                    system_id TEXT NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
                    name TEXT NOT NULL COLLATE NOCASE, alias TEXT NOT NULL COLLATE NOCASE,
                    avatar TEXT, UNIQUE(system_id,name), UNIQUE(system_id,alias)
                )""")
                db.executemany("INSERT INTO groups VALUES (?,?,?,?,?)", (
                    (replacements[row["id"]], row["system_id"], row["name"], row["alias"], row["avatar"])
                    for row in groups
                ))
                db.executemany("INSERT INTO group_members VALUES (?,?)", (
                    (replacements[row["group_id"]], row["member_id"]) for row in memberships
                ))
                db.executemany("INSERT INTO active_groups VALUES (?,?)", (
                    (row["system_id"], replacements[row["group_id"]]) for row in active
                ))
            # After the legacy rebuild above, so a rebuilt table gains it too.
            group_columns = {row[1] for row in db.execute("PRAGMA table_info(groups)")}
            if "banner" not in group_columns:
                db.execute("ALTER TABLE groups ADD COLUMN banner TEXT")
            # Voice shortcuts. Deliberately not foreign keys: every read joins
            # voices and ignores a link whose voice is gone, so a voice restored
            # after a failed storage delete keeps its shortcuts.
            tag_columns = {row[1] for row in db.execute("PRAGMA table_info(proxy_tags)")}
            if "voice_id" not in tag_columns:
                db.execute("ALTER TABLE proxy_tags ADD COLUMN voice_id TEXT")
            proxied_columns = {row[1] for row in db.execute("PRAGMA table_info(proxied_messages)")}
            if "voice_id" not in proxied_columns:
                db.execute("ALTER TABLE proxied_messages ADD COLUMN voice_id TEXT")
            tokens_sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='api_tokens'"
            ).fetchone()[0]
            if "'write'" not in tokens_sql:
                # The first API release only allowed read scopes in its CHECK constraint.
                db.execute("ALTER TABLE api_tokens RENAME TO api_tokens_read_only")
                db.execute("""CREATE TABLE api_tokens (
                    id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE,
                    system_id TEXT NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    scope TEXT NOT NULL CHECK(scope IN ('read:public','read:private','write')),
                    created_by TEXT NOT NULL, created_at INTEGER NOT NULL, last_used_at INTEGER
                )""")
                db.execute("INSERT INTO api_tokens SELECT * FROM api_tokens_read_only")
                db.execute("DROP TABLE api_tokens_read_only")
            front_columns = {row[1] for row in db.execute("PRAGMA table_info(current_fronts)")}
            if "position" not in front_columns:
                # Before co-fronting the table held one fronter per system, keyed by
                # system. Rebuild it keyed by system and member, keeping every front.
                db.execute("ALTER TABLE current_fronts RENAME TO current_fronts_single")
                db.execute("""CREATE TABLE current_fronts (
                    system_id TEXT NOT NULL REFERENCES systems(id) ON DELETE CASCADE,
                    member_id TEXT NOT NULL REFERENCES members(id),
                    form_id TEXT REFERENCES forms(id),
                    position INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(system_id, member_id)
                )""")
                db.execute("""INSERT INTO current_fronts(system_id,member_id,form_id,position)
                    SELECT system_id,member_id,form_id,0 FROM current_fronts_single""")
                db.execute("DROP TABLE current_fronts_single")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS member_system_alias ON members(system_id, alias) WHERE alias IS NOT NULL")
            # Seed the normalized table when opening an older database. The
            # legacy columns remain as the primary tag for API compatibility.
            # Once an identity has normalized tags, those rows are authoritative;
            # otherwise a stale legacy primary would be appended on every open.
            db.execute("""INSERT OR IGNORE INTO proxy_tags(system_id,member_id,prefix,suffix)
                SELECT m.system_id,m.id,m.prefix,m.suffix FROM members m
                WHERE m.prefix<>'' AND NOT EXISTS (
                    SELECT 1 FROM proxy_tags t WHERE t.member_id=m.id
                )""")
            db.execute("""INSERT OR IGNORE INTO proxy_tags(system_id,form_id,prefix,suffix)
                SELECT m.system_id,f.id,f.prefix,f.suffix FROM forms f
                JOIN members m ON m.id=f.member_id WHERE f.prefix<>'' AND NOT EXISTS (
                    SELECT 1 FROM proxy_tags t WHERE t.form_id=f.id
                )""")

    def systems_for_account(self, account_id: str) -> list[System]:
        """Return the account's linked system as a list (the schema permits at most one)."""
        with self.connect() as db:
            rows = db.execute("""SELECT s.* FROM systems s JOIN owners o ON o.system_id=s.id
                WHERE o.account_id=? ORDER BY s.display_name""", (account_id,)).fetchall()
        return [System(**dict(row)) for row in rows]

    def account_has_system(self, account_id: str, system_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM owners WHERE account_id=? AND system_id=?",
                              (account_id, system_id)).fetchone() is not None

    def update_system(self, account_id: str, system_id: str, **changes: Any) -> System:
        if not self.account_has_system(account_id, system_id):
            raise PermissionError("System not owned by this account.")
        allowed = {"display_name", "description", "logo", "system_tag", "show_system_tag", "banner"}
        if not changes or not set(changes) <= allowed:
            raise ValueError("No supported system fields were supplied.")
        if "description" in changes and changes["description"] is None:
            changes["description"] = ""
        if "display_name" in changes:
            name = (changes["display_name"] or "").strip()
            if not name:
                raise ValueError("System name cannot be blank.")
            changes["display_name"] = name
        if "show_system_tag" in changes and changes["show_system_tag"] is None:
            raise ValueError("Choose whether to show the system tag.")
        with self.connect() as db:
            db.execute(f"UPDATE systems SET {','.join(f'{key}=?' for key in changes)} WHERE id=?",
                       (*changes.values(), system_id))
        return self.system_info(system_id)  # type: ignore[return-value]

    @staticmethod
    def _trim_member_names(db: sqlite3.Connection) -> None:
        """Remove spaces saved around member names, unless that would clash.

        Older dashboard edits stored names exactly as typed, so a phone keyboard's
        trailing space made ``Alice `` unreachable as ``Alice``. A name whose trimmed
        spelling is already taken in its system is left as it is.
        """
        rows = db.execute("SELECT id, system_id, name FROM members WHERE name <> trim(name)").fetchall()
        for row in rows:
            trimmed = row["name"].strip()
            if not trimmed:
                continue
            taken = db.execute("SELECT 1 FROM members WHERE system_id=? AND name=? AND id<>?",
                               (row["system_id"], trimmed, row["id"])).fetchone()
            if taken is None:
                db.execute("UPDATE members SET name=? WHERE id=?", (trimmed, row["id"]))

    def update_member(self, account_id: str, member_id: str, **changes: Any) -> Member:
        member = self.member_selected(account_id, member_id)
        if member is None:
            raise PermissionError("Member not found or not owned by this account.")
        if isinstance(changes.get("name"), str):
            changes["name"] = changes["name"].strip()
            if not changes["name"]:
                raise ValueError("Member name cannot be blank.")
        allowed = {"name", "prefix", "suffix", "avatar", "color", "alias", "description",
                   "pronouns", "default_form_id", "banner"}
        if not changes or not set(changes) <= allowed:
            raise ValueError("No supported member fields were supplied.")
        if "prefix" in changes or "suffix" in changes:
            self._validate_proxy_tag(changes.get("prefix", member.prefix), changes.get("suffix", member.suffix))
        try:
            with self.connect() as db:
                if changes.get("name"):
                    self._check_member_selector(db, member.system_id, changes["name"], "member name")
                if changes.get("alias"):
                    self._check_member_selector(db, member.system_id, changes["alias"], "alias")
                db.execute(f"UPDATE members SET {','.join(f'{key}=?' for key in changes)} WHERE id=?",
                           (*changes.values(), member.id))
        except sqlite3.IntegrityError as error:
            raise ValueError("The member name, alias, or proxy tag is already in use.") from error
        return self.member_selected(account_id, member.id)  # type: ignore[return-value]

    def update_form(self, account_id: str, form_id: str, **changes: Any) -> Form:
        selected = self.form_selected(account_id, form_id)
        if selected is None:
            raise PermissionError("Form not found or not owned by this account.")
        allowed = {"display_name", "avatar", "soma", "pronouns", "prefix", "suffix", "banner", "nickname"}
        if not changes or not set(changes) <= allowed:
            raise ValueError("No supported form fields were supplied.")
        form, member = selected
        if "nickname" in changes:
            changes["nickname"] = self._normalize_selector_name(changes["nickname"], "Form nickname")
        try:
            with self.connect() as db:
                if "nickname" in changes:
                    self._check_form_nickname(db, member.system_id, changes["nickname"], form.id)
                db.execute(f"UPDATE forms SET {','.join(f'{key}=?' for key in changes)} WHERE id=?",
                           (*changes.values(), form.id))
        except sqlite3.IntegrityError as error:
            raise ValueError("That form name or proxy tag is already in use.") from error
        return self.form_selected(account_id, form.id)[0]  # type: ignore[index]

    def delete_form(self, account_id: str, form_id: str) -> Form:
        selected = self.form_selected(account_id, form_id)
        if selected is None:
            raise PermissionError("Form not found or not owned by this account.")
        form, _ = selected
        with self.connect() as db:
            db.execute("UPDATE members SET default_form_id=NULL WHERE default_form_id=?", (form.id,))
            db.execute("UPDATE current_fronts SET form_id=NULL WHERE form_id=?", (form.id,))
            db.execute("DELETE FROM forms WHERE id=?", (form.id,))
        return form

    def clear_front(self, account_id: str) -> None:
        system_id = self.system_for(account_id)
        if system_id:
            with self.connect() as db:
                db.execute("DELETE FROM current_fronts WHERE system_id=?", (system_id,))
                # A front-following autoproxy follows an empty front too, so it
                # stops proxying until someone switches in again.
                self._follow_front(db, system_id)

    def create_system(self, account_id: str, name: str, description: str = "") -> str:
        description = description.strip()
        if len(description) > 1000:
            raise ValueError("System description must be no more than 1000 characters.")
        with self.connect() as db:
            existing = db.execute("SELECT system_id FROM owners WHERE account_id=?", (account_id,)).fetchone()
            if existing:
                return str(existing[0])
            while True:
                system_id = short_hash(10)
                try:
                    db.execute(
                        "INSERT INTO systems(id,display_name,description) VALUES (?,?,?)",
                        (system_id, name, description),
                    )
                    db.execute("INSERT INTO owners VALUES (?,?)", (account_id, system_id))
                    return system_id
                except sqlite3.IntegrityError:
                    continue

    def system_for(self, account_id: str) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT system_id FROM owners WHERE account_id=?", (account_id,)).fetchone()
            return str(row[0]) if row else None

    def system_info(self, selector: str) -> System | None:
        """Resolve a system by stable ID or exact name for its public card."""
        with self.connect() as db:
            rows = db.execute("""SELECT * FROM systems WHERE id=? OR display_name=?
                ORDER BY CASE WHEN id=? THEN 0 ELSE 1 END""", (selector, selector, selector)).fetchall()
        if not rows:
            return None
        if len(rows) > 1 and rows[0]["id"] != selector:
            raise ValueError("More than one system has that name; use the system ID instead.")
        return System(**dict(rows[0]))

    def system_by_id(self, system_id: str) -> System | None:
        """Resolve a public system using only its globally stable ID."""
        with self.connect() as db:
            row = db.execute("SELECT * FROM systems WHERE id=?", (system_id.strip(),)).fetchone()
        return System(**dict(row)) if row else None

    def system_named_for(self, account_id: str, display_name: str) -> System | None:
        """Resolve an exact display name only within the caller's linked system."""
        with self.connect() as db:
            row = db.execute("""SELECT s.* FROM systems s JOIN owners o ON o.system_id=s.id
                WHERE o.account_id=? AND s.display_name=?""",
                (account_id, display_name.strip())).fetchone()
        return System(**dict(row)) if row else None

    def configure_system_tag(self, account_id: str, tag: str | None) -> System:
        """Set the tag owned by a system's stable ID, or clear it."""
        system_id = self.system_for(account_id)
        if system_id is None:
            raise PermissionError("Create a system first.")
        normalized = tag.strip() if tag else None
        if normalized and len(normalized) > 32:
            raise ValueError("System tags must be no more than 32 characters.")
        with self.connect() as db:
            db.execute("UPDATE systems SET system_tag=? WHERE id=?", (normalized, system_id))
        return self.system_info(system_id)  # type: ignore[return-value]

    def configure_system_tag_visibility(self, account_id: str, show: bool,
                                        scope_type: str = "system",
                                        scope_id: str | None = None) -> None:
        """Set system-wide visibility or a server/channel override."""
        system_id = self.system_for(account_id)
        if system_id is None:
            raise PermissionError("Create a system first.")
        if scope_type == "system":
            with self.connect() as db:
                db.execute("UPDATE systems SET show_system_tag=? WHERE id=?", (int(show), system_id))
            return
        if scope_type not in {"server", "channel"} or not scope_id:
            raise ValueError("A server or channel visibility setting requires its ID.")
        with self.connect() as db:
            db.execute("""INSERT INTO system_tag_overrides
                (system_id,scope_type,scope_id,show_system_tag) VALUES (?,?,?,?)
                ON CONFLICT(system_id,scope_type,scope_id) DO UPDATE SET
                    show_system_tag=excluded.show_system_tag""",
                (system_id, scope_type, scope_id, int(show)))

    def clear_system_tag_visibility_override(self, account_id: str, scope_type: str,
                                             scope_id: str) -> None:
        if scope_type not in {"server", "channel"}:
            raise ValueError("Only server and channel settings are overrides.")
        system_id = self.system_for(account_id)
        if system_id is None:
            raise PermissionError("Create a system first.")
        with self.connect() as db:
            db.execute("DELETE FROM system_tag_overrides WHERE system_id=? AND scope_type=? AND scope_id=?",
                       (system_id, scope_type, scope_id))

    def set_voice_server_muted(self, account_id: str, server_id: str, muted: bool) -> bool:
        """Turn the system's speech off (or back on) in one server; return whether it changed."""
        system_id = self.system_for(account_id)
        if system_id is None:
            raise PermissionError("Create a system first.")
        server_id = server_id.strip()
        if not server_id or len(server_id) > 64:
            raise ValueError("Give a valid server ID.")
        with self.connect() as db:
            if muted:
                changed = db.execute("INSERT OR IGNORE INTO voice_muted_servers VALUES (?,?)",
                                     (system_id, server_id)).rowcount
            else:
                changed = db.execute("DELETE FROM voice_muted_servers WHERE system_id=? AND server_id=?",
                                     (system_id, server_id)).rowcount
        return bool(changed)

    def voice_muted_servers(self, account_id: str) -> list[str]:
        system_id = self.system_for(account_id)
        if system_id is None:
            raise PermissionError("Create a system first.")
        with self.connect() as db:
            rows = db.execute("SELECT server_id FROM voice_muted_servers WHERE system_id=? ORDER BY server_id",
                              (system_id,)).fetchall()
        return [str(row[0]) for row in rows]

    def set_voice_group_chat_muted(self, account_id: str, channel_id: str, muted: bool) -> bool:
        """Turn speech off (or back on) in one group chat, or in all of them with ``*``.

        Turning every group chat back on also clears single-chat entries, so
        ``on`` always means voice plays in group chats again. Returns whether
        anything changed.
        """
        system_id = self.system_for(account_id)
        if system_id is None:
            raise PermissionError("Create a system first.")
        channel_id = channel_id.strip()
        if not channel_id or len(channel_id) > 64:
            raise ValueError("Give a valid group chat ID.")
        with self.connect() as db:
            if muted:
                changed = db.execute("INSERT OR IGNORE INTO voice_muted_group_chats VALUES (?,?)",
                                     (system_id, channel_id)).rowcount
            elif channel_id == "*":
                changed = db.execute("DELETE FROM voice_muted_group_chats WHERE system_id=?",
                                     (system_id,)).rowcount
            else:
                changed = db.execute("DELETE FROM voice_muted_group_chats WHERE system_id=? AND channel_id=?",
                                     (system_id, channel_id)).rowcount
        return bool(changed)

    def voice_muted_group_chats(self, account_id: str) -> list[str]:
        """List muted group chat IDs; ``*`` (every group chat) sorts first when present."""
        system_id = self.system_for(account_id)
        if system_id is None:
            raise PermissionError("Create a system first.")
        with self.connect() as db:
            rows = db.execute("SELECT channel_id FROM voice_muted_group_chats WHERE system_id=? "
                              "ORDER BY channel_id!='*', channel_id", (system_id,)).fetchall()
        return [str(row[0]) for row in rows]

    def voice_muted_in(self, system_id: str, server_id: str | None,
                       group_chat_id: str | None = None) -> bool:
        """Whether speech is off for this system in a server or a group chat."""
        if not server_id and not group_chat_id:
            return False
        with self.connect() as db:
            if server_id and db.execute(
                    "SELECT 1 FROM voice_muted_servers WHERE system_id=? AND server_id=?",
                    (system_id, server_id)).fetchone() is not None:
                return True
            if group_chat_id and db.execute(
                    "SELECT 1 FROM voice_muted_group_chats WHERE system_id=? AND channel_id IN ('*',?)",
                    (system_id, group_chat_id)).fetchone() is not None:
                return True
        return False

    def proxy_name(self, member: Member, server_id: str | None = None,
                   channel_id: str | None = None) -> str:
        """Return a presentation name with the most-specific visible system tag."""
        with self.connect() as db:
            system = db.execute(
                "SELECT system_tag,show_system_tag FROM systems WHERE id=?", (member.system_id,)
            ).fetchone()
            if system is None or not system["system_tag"]:
                return member.name
            show = bool(system["show_system_tag"])
            if server_id:
                row = db.execute("""SELECT show_system_tag FROM system_tag_overrides
                    WHERE system_id=? AND scope_type='server' AND scope_id=?""",
                    (member.system_id, server_id)).fetchone()
                if row is not None:
                    show = bool(row[0])
            if channel_id:
                row = db.execute("""SELECT show_system_tag FROM system_tag_overrides
                    WHERE system_id=? AND scope_type='channel' AND scope_id=?""",
                    (member.system_id, channel_id)).fetchone()
                if row is not None:
                    show = bool(row[0])
        return f"{member.name} {system['system_tag']}" if show else member.name

    def members_for_system(self, system_id: str) -> list[Member]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM members WHERE system_id=? ORDER BY name", (system_id,)).fetchall()
        return [Member(**dict(row)) for row in rows]

    def public_member_selected(self, selector: str, system_id: str | None = None) -> Member | None:
        """Resolve a card selector without granting any mutation permissions."""
        query = "SELECT * FROM members WHERE (id=? OR name=? OR alias=?)"
        parameters: list[str] = [selector.strip(), selector.strip(), selector.strip()]
        if system_id:
            query += " AND system_id=?"
            parameters.append(system_id)
        query += " ORDER BY CASE WHEN id=? THEN 0 ELSE 1 END"
        parameters.append(selector.strip())
        with self.connect() as db:
            rows = db.execute(query, parameters).fetchall()
        if not rows:
            return None
        if len(rows) > 1 and rows[0]["id"] != selector.strip():
            raise ValueError("More than one member has that name; use the member ID instead.")
        return Member(**dict(rows[0]))

    def public_member_by_id(self, member_id: str) -> Member | None:
        """Resolve a public member using only its globally stable ID."""
        with self.connect() as db:
            row = db.execute("SELECT * FROM members WHERE id=?", (member_id.strip(),)).fetchone()
        return Member(**dict(row)) if row else None

    def forms_for_member(self, member_id: str) -> list[Form]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM forms WHERE member_id=? ORDER BY display_name", (member_id,)).fetchall()
        return [Form(**dict(row)) for row in rows]

    def delete_member(self, account_id: str, selector: str) -> Member:
        """Delete an owned member and every form and attribution tied to it."""
        member = self.member_selected(account_id, selector)
        if member is None:
            raise PermissionError("Member not found or not owned by this account.")
        with self.connect() as db:
            db.execute("DELETE FROM proxied_messages WHERE member_id=?", (member.id,))
            db.execute("DELETE FROM current_fronts WHERE member_id=?", (member.id,))
            db.execute("UPDATE autoproxy_settings SET member_id=NULL WHERE member_id=?", (member.id,))
            # A front-following autoproxy moves on to whoever is still fronting.
            self._follow_front(db, member.system_id)
            db.execute("DELETE FROM members WHERE id=?", (member.id,))
        return member

    def delete_system(self, account_id: str, confirmation: str) -> str:
        """Irreversibly erase an owned system after its exact ID is supplied."""
        system_id = self.system_for(account_id)
        if system_id is None or confirmation.strip() != system_id:
            raise PermissionError("The confirmation must exactly match your system ID.")
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM owners WHERE account_id=? AND system_id=?",
                              (account_id, system_id)).fetchone():
                raise PermissionError("That system is not owned by this account.")
            db.execute("DELETE FROM proxied_messages WHERE system_id=?", (system_id,))
            db.execute("DELETE FROM current_fronts WHERE system_id=?", (system_id,))
            db.execute("DELETE FROM autoproxy_settings WHERE system_id=?", (system_id,))
            db.execute("DELETE FROM links WHERE system_id=?", (system_id,))
            db.execute("DELETE FROM api_tokens WHERE system_id=?", (system_id,))
            db.execute("DELETE FROM members WHERE system_id=?", (system_id,))
            db.execute("DELETE FROM owners WHERE system_id=?", (system_id,))
            db.execute("DELETE FROM systems WHERE id=?", (system_id,))
        return system_id

    def add_member(self, account_id: str, name: str, prefix: str, suffix: str = "",
                   description: str = "", *, alias: str | None = None,
                   pronouns: str | None = None, color: str | None = None,
                   avatar: str | None = None) -> Member:
        system_id = self.system_for(account_id)
        if not system_id:
            raise PermissionError("Create a system first.")
        prefix, suffix = (prefix or "").strip(), (suffix or "").strip()
        if not prefix and not suffix:
            raise ValueError("A member needs a proxy prefix, a suffix, or both.")
        self._validate_proxy_tag(prefix, suffix)
        description = description.strip()
        if len(description) > 1000:
            raise ValueError("Member description must be no more than 1000 characters.")
        with self.connect() as db:
            self._check_member_selector(db, system_id, name, "member name")
            self._check_member_selector(db, system_id, alias, "alias")
            while True:
                member_id = new_profile_id(db)
                try:
                    db.execute(
                        """INSERT INTO members
                        (id,system_id,name,prefix,suffix,description,alias,pronouns,color,avatar)
                        VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (member_id, system_id, name, prefix, suffix, description,
                         alias, pronouns, color, avatar),
                    )
                    db.execute("""INSERT INTO proxy_tags(system_id,member_id,prefix,suffix)
                        VALUES (?,?,?,?)""", (system_id, member_id, prefix, suffix))
                    break
                except sqlite3.IntegrityError as error:
                    if "members.id" not in str(error):
                        raise
        return self.member_named(account_id, name)  # type: ignore[return-value]

    def import_members(self, account_id: str, members: Iterable[Any]) -> int:
        """Atomically add normalized transfer members to an existing system."""
        system_id = self.system_for(account_id)
        if not system_id:
            raise PermissionError("Create a system first.")
        values = list(members)
        with self.connect() as db:
            for member in values:
                while True:
                    try:
                        member_id = new_profile_id(db)
                        db.execute("""INSERT INTO members
                            (id,system_id,name,prefix,suffix,avatar,color,pronouns) VALUES (?,?,?,?,?,?,?,?)""",
                            (member_id, system_id, member.name, member.prefix, member.suffix,
                             member.avatar, member.color, member.pronouns))
                        db.execute("""INSERT INTO proxy_tags(system_id,member_id,prefix,suffix)
                            VALUES (?,?,?,?)""", (system_id, member_id, member.prefix, member.suffix))
                        break
                    except sqlite3.IntegrityError as error:
                        if "members.id" not in str(error):
                            raise ValueError(
                                f"Member {member.name!r} conflicts with an existing name or proxy tag. "
                                "Nothing was imported."
                            ) from error
        return len(values)

    def export_system(self, account_id: str) -> tuple[str, list[Member]]:
        """Return the owned system name and members without account or message data."""
        with self.connect() as db:
            system = db.execute("""SELECT s.id, s.display_name FROM systems s JOIN owners o
                ON o.system_id=s.id WHERE o.account_id=?""", (account_id,)).fetchone()
            if not system:
                raise PermissionError("Create a system first.")
            rows = db.execute("SELECT * FROM members WHERE system_id=? ORDER BY name", (system["id"],)).fetchall()
        return str(system["display_name"]), [Member(**dict(row)) for row in rows]

    def member_named(self, account_id: str, name: str) -> Member | None:
        with self.connect() as db:
            row = db.execute("""SELECT m.* FROM members m JOIN owners o ON o.system_id=m.system_id
                WHERE o.account_id=? AND m.name=?""", (account_id, name)).fetchone()
            return Member(**dict(row)) if row else None

    def member_selected(self, account_id: str, selector: str) -> Member | None:
        """Resolve a member's stable ID, short alias, full name, or proxy prefix.

        Checked in that order, so a member with no alias is still found by name,
        and one member's proxy prefix never hides another member's name.
        """
        selector = selector.strip()
        if not selector:
            return None
        with self.connect() as db:
            row = db.execute("""SELECT m.*, MIN(CASE
                    WHEN m.id=? THEN 0
                    WHEN m.alias=? COLLATE NOCASE THEN 1
                    WHEN trim(m.name)=? COLLATE NOCASE THEN 2
                    ELSE 3 END) match_rank
                FROM members m
                JOIN owners o ON o.system_id=m.system_id
                LEFT JOIN proxy_tags t ON t.member_id=m.id
                WHERE o.account_id=? AND (m.id=? OR m.alias=? COLLATE NOCASE
                    OR trim(m.name)=? COLLATE NOCASE OR t.prefix=?)
                GROUP BY m.id ORDER BY match_rank, m.id LIMIT 1""",
                (selector, selector, selector, account_id, selector, selector, selector, selector)).fetchone()
        if row is None:
            return None
        values = dict(row)
        values.pop("match_rank")
        return Member(**values)

    def viewable_member_selected(self, account_id: str, selector: str) -> Member | None:
        """Resolve a member for a profile card.

        A stable member ID works for anyone's member. Names and aliases only search
        the caller's own system, the same rule ``info`` uses, so a common name like
        ``Alice`` never collides with, or shows, another system's member.
        """
        selector = selector.strip()
        if not selector:
            return None
        member = self.public_member_by_id(selector)
        if member is not None:
            return member
        member = self.member_selected(account_id, selector)
        if member is not None and selector.casefold() in {
            member.name.strip().casefold(), (member.alias or "").casefold()
        }:
            return member
        return None

    def viewable_system_selected(self, account_id: str, selector: str | None) -> System | None:
        """Resolve a system for a profile card: your own with no selector, any system
        by stable ID, or a system name only within your own system."""
        selector = (selector or "").strip()
        if not selector:
            system_id = self.system_for(account_id)
            return self.system_by_id(system_id) if system_id else None
        return self.system_by_id(selector) or self.system_named_for(account_id, selector)

    @staticmethod
    def _form_and_member(values: dict[str, Any]) -> tuple[Form, Member]:
        """Split a joined ``forms``/``members`` row into its two records."""
        form = Form(values.pop("form_id"), values["member_id"], values.pop("display_name"),
                    values.pop("form_avatar"), values.pop("soma"), values.pop("form_pronouns"),
                    values.pop("form_prefix"), values.pop("form_suffix"), values.pop("form_banner"),
                    values.pop("form_nickname"))
        values.pop("member_id")
        return form, Member(**values)

    def public_form_selected(self, selector: str) -> tuple[Form, Member] | None:
        """Resolve a form publicly by stable ID or an unambiguous display name."""
        selector = selector.strip()
        with self.connect() as db:
            rows = db.execute("""SELECT f.id form_id, f.member_id, f.display_name,
                f.avatar form_avatar, f.soma, f.pronouns form_pronouns,
                f.prefix form_prefix, f.suffix form_suffix, f.banner form_banner,
                f.nickname form_nickname, m.*
                FROM forms f JOIN members m ON m.id=f.member_id
                WHERE f.id=? OR f.display_name=?
                ORDER BY CASE WHEN f.id=? THEN 0 ELSE 1 END""",
                (selector, selector, selector)).fetchall()
        if not rows:
            return None
        if len(rows) > 1 and rows[0]["form_id"] != selector:
            raise ValueError("More than one form has that name; use the form ID instead.")
        values = dict(rows[0])
        return self._form_and_member(values)

    def public_form_by_id(self, form_id: str) -> tuple[Form, Member] | None:
        """Resolve a public form using only its globally stable ID."""
        selector = form_id.strip()
        with self.connect() as db:
            row = db.execute("""SELECT f.id form_id, f.member_id, f.display_name,
                f.avatar form_avatar, f.soma, f.pronouns form_pronouns,
                f.prefix form_prefix, f.suffix form_suffix, f.banner form_banner,
                f.nickname form_nickname, m.*
                FROM forms f JOIN members m ON m.id=f.member_id WHERE f.id=?""",
                (selector,)).fetchone()
        if row is None:
            return None
        values = dict(row)
        return self._form_and_member(values)

    def public_info_selected(
        self, account_id: str, selector: str
    ) -> System | Group | Member | tuple[Form, Member] | None:
        """Resolve stable IDs globally and human-readable selectors only locally."""
        selector = selector.strip()

        # An existing stable ID always wins, regardless of who owns its profile.
        value = self.system_by_id(selector)
        if value is not None:
            return value
        group = self.public_group_by_id(selector)
        if group is not None:
            return group
        member = self.public_member_by_id(selector)
        if member is not None:
            return member
        form = self.public_form_by_id(selector)
        if form is not None:
            return form

        # Names and aliases are contextual to the caller's linked system.
        value = self.system_named_for(account_id, selector)
        if value is not None:
            return value
        group = self.group_selected(account_id, selector)
        if group is not None:
            return group
        member = self.member_selected(account_id, selector)
        if member is not None and selector.casefold() in {
            member.name.strip().casefold(), (member.alias or "").casefold()
        }:
            return member
        return self.form_selected(account_id, selector)

    def create_group(self, account_id: str, name: str, alias: str,
                     avatar: str | None = None, banner: str | None = None) -> Group:
        system_id = self.system_for(account_id)
        if system_id is None:
            raise PermissionError("Create a system first.")
        name, alias = name.strip(), alias.strip()
        if not name or len(name) > 80:
            raise ValueError("Group name must be 1–80 characters.")
        if not re.fullmatch(r"[^\s:]{1,24}", alias):
            raise ValueError("Group alias must be 1–24 characters without spaces or colons.")
        avatar = avatar.strip() if avatar else None
        if avatar and not re.fullmatch(r"https?://\S+", avatar):
            raise ValueError("Group avatar must be an HTTP or HTTPS URL.")
        banner = banner.strip() if banner else None
        if banner and not re.fullmatch(r"https?://\S+", banner):
            raise ValueError("Group banner must be an HTTP or HTTPS URL.")
        try:
            with self.connect() as db:
                while True:
                    group_id = new_group_id(db)
                    try:
                        db.execute("INSERT INTO groups(id,system_id,name,alias,avatar,banner) "
                                   "VALUES (?,?,?,?,?,?)",
                                   (group_id, system_id, name, alias, avatar, banner))
                        db.execute("""INSERT INTO active_groups(system_id,group_id) VALUES (?,?)
                            ON CONFLICT(system_id) DO UPDATE SET group_id=excluded.group_id""",
                                   (system_id, group_id))
                        break
                    except sqlite3.IntegrityError as error:
                        if "groups.id" not in str(error):
                            raise
        except sqlite3.IntegrityError as error:
            raise ValueError("That group name or alias is already in use.") from error
        return self.active_group(account_id)  # type: ignore[return-value]

    def groups_for_system(self, system_id: str) -> list[Group]:
        """List a system's groups without changing its active group."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM groups WHERE system_id=? ORDER BY name COLLATE NOCASE, id",
                (system_id,),
            ).fetchall()
        return [Group(**dict(row)) for row in rows]

    def public_group_by_id(self, group_id: str) -> Group | None:
        """Resolve a public group using only its globally stable ID."""
        with self.connect() as db:
            row = db.execute("SELECT * FROM groups WHERE id=?", (group_id.strip(),)).fetchone()
        return Group(**dict(row)) if row else None

    def group_selected(self, account_id: str, selector: str) -> Group | None:
        """Resolve an ID, name, or alias only inside the caller's system."""
        system_id = self.system_for(account_id)
        if system_id is None:
            return None
        selector = selector.strip()
        with self.connect() as db:
            row = db.execute(
                """SELECT * FROM groups WHERE system_id=? AND
                   (id=? OR name=? COLLATE NOCASE OR alias=? COLLATE NOCASE)""",
                (system_id, selector, selector, selector),
            ).fetchone()
        return Group(**dict(row)) if row else None

    def group_members(self, account_id: str, group_id: str) -> list[Member]:
        group = self.group_selected(account_id, group_id)
        if group is None or group.id != group_id:
            raise PermissionError("Group not found or not owned by this account.")
        with self.connect() as db:
            rows = db.execute(
                """SELECT m.* FROM members m JOIN group_members gm ON gm.member_id=m.id
                   WHERE gm.group_id=? ORDER BY m.name COLLATE NOCASE, m.id""",
                (group.id,),
            ).fetchall()
        return [Member(**dict(row)) for row in rows]

    def public_group_members(self, group_id: str) -> list[Member]:
        """List a group's members for public profile displays."""
        with self.connect() as db:
            rows = db.execute(
                """SELECT m.* FROM members m JOIN group_members gm ON gm.member_id=m.id
                   WHERE gm.group_id=? ORDER BY m.name COLLATE NOCASE, m.id""",
                (group_id,),
            ).fetchall()
        return [Member(**dict(row)) for row in rows]

    def set_active_group(self, account_id: str, selector: str) -> Group:
        """Select an owned group by its stable ID, name, or alias."""
        group = self.group_selected(account_id, selector)
        if group is None:
            raise PermissionError("Group not found or not owned by this account.")
        with self.connect() as db:
            db.execute("""INSERT INTO active_groups(system_id,group_id) VALUES (?,?)
                ON CONFLICT(system_id) DO UPDATE SET group_id=excluded.group_id""",
                       (group.system_id, group.id))
        return group

    def update_group(self, account_id: str, group_id: str, **changes: Any) -> Group:
        group = self.group_selected(account_id, group_id)
        if group is None or group.id != group_id:
            raise PermissionError("Group not found or not owned by this account.")
        if not changes or not set(changes) <= {"name", "alias", "avatar", "banner"}:
            raise ValueError("No supported group fields were supplied.")
        if "name" in changes:
            if changes["name"] is None:
                raise ValueError("Group name cannot be null.")
            changes["name"] = changes["name"].strip()
            if not changes["name"] or len(changes["name"]) > 80:
                raise ValueError("Group name must be 1–80 characters.")
        if "alias" in changes:
            if changes["alias"] is None:
                raise ValueError("Group alias cannot be null.")
            changes["alias"] = changes["alias"].strip()
            if not re.fullmatch(r"[^\s:]{1,24}", changes["alias"]):
                raise ValueError("Group alias must be 1–24 characters without spaces or colons.")
        for image in ("avatar", "banner"):
            if image in changes:
                changes[image] = changes[image].strip() if changes[image] else None
                if changes[image] and not re.fullmatch(r"https?://\S+", changes[image]):
                    raise ValueError(f"Group {image} must be an HTTP or HTTPS URL.")
        try:
            with self.connect() as db:
                db.execute(f"UPDATE groups SET {','.join(f'{key}=?' for key in changes)} "
                           "WHERE id=? AND system_id=?",
                           (*changes.values(), group.id, group.system_id))
        except sqlite3.IntegrityError as error:
            duplicate = "name" if "name" in changes else "alias"
            raise ValueError(f"That group {duplicate} is already in use.") from error
        return self.group_selected(account_id, group.id)  # type: ignore[return-value]

    def add_members_to_group(self, account_id: str, group_id: str,
                             selectors: Iterable[str]) -> tuple[Group, list[Member]]:
        group = self.group_selected(account_id, group_id)
        if group is None or group.id != group_id:
            raise PermissionError("Group not found or not owned by this account.")
        members = self._resolve_group_members(account_id, group, selectors)
        with self.connect() as db:
            db.executemany("INSERT OR IGNORE INTO group_members(group_id,member_id) VALUES (?,?)",
                           ((group.id, member.id) for member in members))
        return group, members

    def _resolve_group_members(self, account_id: str, group: Group,
                               selectors: Iterable[str]) -> list[Member]:
        """Resolve group member selectors without mutating membership state."""
        members: list[Member] = []
        for selector in selectors:
            member = self.member_selected(account_id, selector)
            if member is None or member.system_id != group.system_id:
                raise ValueError(f"Member `{selector}` was not found in this system.")
            members.append(member)
        return members

    def remove_members_from_group(self, account_id: str, group_id: str,
                                  selectors: Iterable[str]) -> tuple[Group, list[Member]]:
        group = self.group_selected(account_id, group_id)
        if group is None or group.id != group_id:
            raise PermissionError("Group not found or not owned by this account.")
        members = self._resolve_group_members(account_id, group, selectors)
        with self.connect() as db:
            db.executemany("DELETE FROM group_members WHERE group_id=? AND member_id=?",
                           ((group.id, member.id) for member in members))
        return group, members

    def replace_group_members(self, account_id: str, group_id: str,
                              selectors: Iterable[str]) -> tuple[Group, list[Member]]:
        group = self.group_selected(account_id, group_id)
        if group is None or group.id != group_id:
            raise PermissionError("Group not found or not owned by this account.")
        members = self._resolve_group_members(account_id, group, selectors)
        with self.connect() as db:
            db.execute("DELETE FROM group_members WHERE group_id=?", (group.id,))
            db.executemany("INSERT INTO group_members(group_id,member_id) VALUES (?,?)",
                           ((group.id, member.id) for member in members))
        return group, members

    def delete_group(self, account_id: str, group_id: str) -> Group:
        group = self.group_selected(account_id, group_id)
        if group is None or group.id != group_id:
            raise PermissionError("Group not found or not owned by this account.")
        with self.connect() as db:
            db.execute("DELETE FROM groups WHERE id=? AND system_id=?", (group.id, group.system_id))
        return group

    def active_group(self, account_id: str) -> Group | None:
        with self.connect() as db:
            row = db.execute("""SELECT g.* FROM groups g JOIN active_groups a ON a.group_id=g.id
                JOIN owners o ON o.system_id=g.system_id WHERE o.account_id=?""", (account_id,)).fetchone()
        return Group(**dict(row)) if row else None

    def add_group_members(self, account_id: str, selectors: Iterable[str]) -> tuple[Group, list[Member]]:
        group = self.active_group(account_id)
        if group is None:
            raise PermissionError(
                "No active group. Create a group or select an existing group first."
            )
        selectors = list(selectors)
        if not selectors:
            raise ValueError("Supply at least one member alias or ID.")
        return self.add_members_to_group(account_id, group.id, selectors)

    def update_active_group(self, account_id: str, **changes: Any) -> Group:
        group = self.active_group(account_id)
        if group is None:
            raise PermissionError("Create a group first.")
        return self.update_group(account_id, group.id, **changes)

    def configure_alias(self, account_id: str, member_selector: str, alias: str | None) -> Member:
        """Set a short lookup name without changing the member's full display name."""
        member = self.member_selected(account_id, member_selector)
        if member is None:
            raise PermissionError("Member not found or not owned by this account.")
        normalized = alias.strip() if alias else None
        if normalized and (len(normalized) > 24 or not re.fullmatch(r"[^\s:]{1,24}", normalized)):
            raise ValueError("Alias must be 1–24 characters without spaces or colons.")
        try:
            with self.connect() as db:
                self._check_member_selector(db, member.system_id, normalized, "alias")
                db.execute("UPDATE members SET alias=? WHERE id=?", (normalized, member.id))
        except sqlite3.IntegrityError as error:
            raise ValueError("That alias is already used by another member.") from error
        return self.member_selected(account_id, member.id)  # type: ignore[return-value]

    def create_form(self, account_id: str, member_selector: str, display_name: str,
                    avatar: str | None = None, soma: str = "", pronouns: str | None = None,
                    prefix: str = "", suffix: str = "", banner: str | None = None,
                    nickname: str | None = None) -> Form:
        """Create a form whose ID permanently resolves back to its member."""
        member = self.member_selected(account_id, member_selector)
        if member is None:
            raise PermissionError("Member not found or not owned by this account.")
        display_name, soma = display_name.strip(), soma.strip()
        avatar = avatar.strip() if avatar else None
        pronouns = self._normalize_pronouns(pronouns)
        if not display_name or len(display_name) > 80:
            raise ValueError("Form display name must be 1–80 characters.")
        if avatar and not re.fullmatch(r"https?://\S+", avatar):
            raise ValueError("Form picture must be an HTTP or HTTPS URL.")
        if len(soma) > 1000:
            raise ValueError("Form soma must be no more than 1000 characters.")
        prefix, suffix = (prefix or "").strip(), (suffix or "").strip()
        self._validate_proxy_tag(prefix, suffix)
        nickname = self._normalize_selector_name(nickname, "Form nickname")
        try:
            with self.connect() as db:
                self._check_form_nickname(db, member.system_id, nickname)
                if prefix or suffix:
                    collision = db.execute("""SELECT 1 FROM forms f JOIN members m ON m.id=f.member_id
                        WHERE m.system_id=? AND f.prefix=? AND f.suffix=?""",
                        (member.system_id, prefix, suffix)).fetchone()
                    member_collision = db.execute("""SELECT 1 FROM members
                        WHERE system_id=? AND prefix=? AND suffix=?""",
                        (member.system_id, prefix, suffix)).fetchone()
                    if collision or member_collision:
                        raise ValueError("That proxy prefix and suffix are already in use.")
                while True:
                    form_id = new_profile_id(db)
                    try:
                        db.execute("""INSERT INTO forms
                            (id,member_id,display_name,avatar,soma,pronouns,prefix,suffix,banner,nickname)
                            VALUES (?,?,?,?,?,?,?,?,?,?)""",
                            (form_id, member.id, display_name, avatar, soma, pronouns, prefix, suffix,
                             banner, nickname))
                        if prefix or suffix:
                            db.execute("""INSERT INTO proxy_tags(system_id,form_id,prefix,suffix)
                                VALUES (?,?,?,?)""", (member.system_id, form_id, prefix, suffix))
                        break
                    except sqlite3.IntegrityError as error:
                        if "forms.id" not in str(error):
                            raise
        except sqlite3.IntegrityError as error:
            raise ValueError("That member already has a form with this display name.") from error
        return self.form_selected(account_id, form_id)[0]  # type: ignore[index]

    def form_selected(self, account_id: str, selector: str) -> tuple[Form, Member] | None:
        """Resolve an owned form by stable ID, nickname, or exact display name.

        IDs win over nicknames, and nicknames win over display names.  A
        nickname is unique within its system, so only a display name shared by
        several forms is ambiguous.
        """
        selector = selector.strip()
        with self.connect() as db:
            rows = db.execute("""SELECT f.id form_id, f.member_id, f.display_name, f.avatar form_avatar,
                f.soma, f.pronouns form_pronouns, f.prefix form_prefix, f.suffix form_suffix,
                f.banner form_banner, f.nickname form_nickname,
                CASE WHEN f.id=? THEN 0 WHEN f.nickname=? COLLATE NOCASE THEN 1 ELSE 2 END match_rank,
                m.* FROM forms f JOIN members m ON m.id=f.member_id
                JOIN owners o ON o.system_id=m.system_id
                WHERE o.account_id=? AND (f.id=? OR f.nickname=? COLLATE NOCASE OR f.display_name=?)
                ORDER BY match_rank""",
                (selector, selector, account_id, selector, selector, selector)).fetchall()
        if not rows:
            return None
        if len(rows) > 1 and rows[0]["match_rank"] == 2:
            raise ValueError("More than one form has that name; use the form ID or a form nickname instead.")
        values = dict(rows[0])
        values.pop("match_rank")
        return self._form_and_member(values)

    @staticmethod
    def _normalize_selector_name(value: str | None, label: str) -> str | None:
        """Strip a nickname or alias, or return None when it is being cleared."""
        normalized = value.strip() if value else None
        if normalized and not SELECTOR_NAME.fullmatch(normalized):
            raise ValueError(f"{label} must be 1–24 characters without spaces or colons.")
        return normalized or None

    @staticmethod
    def _selector_name_conflict(db: sqlite3.Connection, system_id: str, value: str | None, *,
                                form_id: str | None = None) -> str | None:
        """Describe what already uses ``value`` in a system, ignoring case.

        Member names, member aliases, and form nicknames share one namespace
        per system so a selector always finds exactly one profile.  Other
        forms' display names are checked too, since a nickname would shadow
        them.  The form being changed (``form_id``) is skipped so it can keep,
        or re-save, its own value.
        """
        if not value:
            return None
        wanted = value.casefold()
        for row in db.execute("SELECT name, alias FROM members WHERE system_id=?", (system_id,)):
            if row["name"].casefold() == wanted:
                return f'the member name "{row["name"]}"'
            if row["alias"] and row["alias"].casefold() == wanted:
                return f'the alias of member "{row["name"]}"'
        for row in db.execute("""SELECT f.id, f.display_name, f.nickname FROM forms f
                JOIN members m ON m.id=f.member_id WHERE m.system_id=?""", (system_id,)):
            if row["id"] == form_id:
                continue
            if row["nickname"] and row["nickname"].casefold() == wanted:
                return f'the nickname of form "{row["display_name"]}"'
            if row["display_name"].casefold() == wanted:
                return f'the form name "{row["display_name"]}"'
        return None

    def _check_form_nickname(self, db: sqlite3.Connection, system_id: str, nickname: str | None,
                             form_id: str | None = None) -> None:
        conflict = self._selector_name_conflict(db, system_id, nickname, form_id=form_id)
        if conflict:
            raise ValueError(f'The nickname "{nickname}" is already used as {conflict} in this system. '
                             "Form nicknames must be unique within the system, ignoring capitalization.")

    @staticmethod
    def _check_member_selector(db: sqlite3.Connection, system_id: str, value: str | None,
                               label: str) -> None:
        """Keep member names and aliases from colliding with any form nickname."""
        if not value:
            return
        wanted = value.strip().casefold()
        for form in db.execute("""SELECT f.display_name, f.nickname FROM forms f
                JOIN members m ON m.id=f.member_id WHERE m.system_id=? AND f.nickname IS NOT NULL""",
                (system_id,)):
            if form["nickname"].casefold() == wanted:
                raise ValueError(f"That {label} is already the nickname of form "
                                 f'"{form["display_name"]}" in this system.')

    def configure_form_nickname(self, account_id: str, form_selector: str,
                                nickname: str | None) -> Form:
        """Set or clear a form's short selector, unique within its system."""
        selected = self.form_selected(account_id, form_selector)
        if selected is None:
            raise PermissionError("Form not found or not owned by this account.")
        form, member = selected
        normalized = self._normalize_selector_name(nickname, "Form nickname")
        with self.connect() as db:
            self._check_form_nickname(db, member.system_id, normalized, form.id)
            db.execute("UPDATE forms SET nickname=? WHERE id=?", (normalized, form.id))
        return self.form_selected(account_id, form.id)[0]  # type: ignore[index]

    def proxy_identity(self, account_id: str, selector: str) -> Member | None:
        """Resolve a selector to the presentation that should appear on a proxy.

        An explicit form always wins.  Selecting a member uses that member's
        configured default form, when present, rather than silently falling
        back to the base avatar and name.
        """
        selected_form = self.form_selected(account_id, selector)
        if selected_form:
            form, member = selected_form
            return replace(member, name=form.display_name,
                           avatar=form.avatar if form.avatar is not None else member.avatar,
                           pronouns=form.pronouns if form.pronouns is not None else member.pronouns)
        member = self.member_selected(account_id, selector)
        if member and member.default_form_id:
            return self.proxy_identity(account_id, member.default_form_id)
        return member

    def _front_selected(self, account_id: str, selector: str) -> Front:
        """Resolve a member or form selector, using a member's default form unless a form was explicit."""
        selected_form = self.form_selected(account_id, selector)
        if selected_form:
            form, member = selected_form
        else:
            member = self.member_selected(account_id, selector)
            form = (self.form_selected(account_id, member.default_form_id)[0]
                    if member and member.default_form_id else None)
        if member is None:
            raise PermissionError(f"Member or form `{selector}` not found or not owned by this account.")
        return Front(member, form)

    def _fronts_selected(self, account_id: str, selectors: Iterable[str]) -> list[Front]:
        """Resolve several selectors, refusing an empty list or one member twice."""
        fronts: list[Front] = []
        for selector in selectors:
            front = self._front_selected(account_id, selector)
            if any(existing.member.id == front.member.id for existing in fronts):
                raise ValueError(f"**{front.member.name}** is listed more than once.")
            fronts.append(front)
        if not fronts:
            raise ValueError("Name at least one member or form.")
        return fronts

    @staticmethod
    def _follow_front(db: sqlite3.Connection, system_id: str) -> None:
        """Point a front-following autoproxy at the first fronter, or at nobody."""
        db.execute("""UPDATE autoproxy_settings SET member_id=(
                SELECT member_id FROM current_fronts WHERE system_id=?
                ORDER BY position, rowid LIMIT 1)
            WHERE system_id=? AND autofront=1""", (system_id, system_id))

    def switch_front(self, account_id: str, selector: str) -> Front:
        """Make one member (or form) the whole front, replacing everyone else."""
        return self.switch_fronts(account_id, [selector])[0]

    def switch_fronts(self, account_id: str, selectors: Iterable[str]) -> list[Front]:
        """Replace the whole front with these members, in the order given.

        The first one listed is the primary fronter, which a front-following
        autoproxy uses.
        """
        fronts = self._fronts_selected(account_id, selectors)
        system_id = fronts[0].member.system_id
        with self.connect() as db:
            db.execute("DELETE FROM current_fronts WHERE system_id=?", (system_id,))
            db.executemany("""INSERT INTO current_fronts(system_id,member_id,form_id,position)
                VALUES (?,?,?,?)""", [(system_id, front.member.id, front.form.id if front.form else None,
                                       position) for position, front in enumerate(fronts)])
            # Fronting and autoproxy remain independent unless the system has
            # explicitly opted into autofront.
            self._follow_front(db, system_id)
        return self.current_fronts(account_id)

    def add_fronters(self, account_id: str, selectors: Iterable[str]) -> list[Front]:
        """Add co-fronters after whoever is already fronting.

        Someone already fronting keeps their place; naming a form for them
        switches them to that form.
        """
        fronts = self._fronts_selected(account_id, selectors)
        system_id = fronts[0].member.system_id
        with self.connect() as db:
            last = db.execute("SELECT coalesce(max(position), -1) FROM current_fronts WHERE system_id=?",
                              (system_id,)).fetchone()[0]
            for offset, front in enumerate(fronts, 1):
                db.execute("""INSERT INTO current_fronts(system_id,member_id,form_id,position)
                    VALUES (?,?,?,?) ON CONFLICT(system_id,member_id) DO UPDATE SET
                    form_id=excluded.form_id""",
                           (system_id, front.member.id, front.form.id if front.form else None,
                            last + offset))
            self._follow_front(db, system_id)
        return self.current_fronts(account_id)

    def remove_fronters(self, account_id: str, selectors: Iterable[str]) -> list[Front]:
        """Take members out of the front and keep everyone else fronting."""
        fronts = self._fronts_selected(account_id, selectors)
        system_id = fronts[0].member.system_id
        with self.connect() as db:
            fronting = {row[0] for row in db.execute(
                "SELECT member_id FROM current_fronts WHERE system_id=?", (system_id,))}
            missing = [front.member.name for front in fronts if front.member.id not in fronting]
            if missing:
                raise ValueError(f"**{'**, **'.join(missing)}** {'is' if len(missing) == 1 else 'are'} "
                                 "not fronting.")
            db.executemany("DELETE FROM current_fronts WHERE system_id=? AND member_id=?",
                           [(system_id, front.member.id) for front in fronts])
            self._follow_front(db, system_id)
        return self.current_fronts(account_id)

    def configure_default_form(self, account_id: str, member_selector: str,
                               form_selector: str | None) -> Member:
        """Choose the form used when a member, rather than a form, is selected."""
        member = self.member_selected(account_id, member_selector)
        if member is None:
            raise PermissionError("Member not found or not owned by this account.")
        form = None
        if form_selector is not None:
            selected = self.form_selected(account_id, form_selector)
            if selected is None:
                raise PermissionError("Form not found or not owned by this account.")
            form = selected[0]
            if form.member_id != member.id:
                raise ValueError("The default form must belong to that member.")
        with self.connect() as db:
            db.execute("UPDATE members SET default_form_id=? WHERE id=?",
                       (form.id if form else None, member.id))
        return self.member_selected(account_id, member.id)  # type: ignore[return-value]

    def current_fronts(self, account_id: str) -> list[Front]:
        """Everyone fronting for this account's system, primary fronter first."""
        system_id = self.system_for(account_id)
        if not system_id:
            return []
        with self.connect() as db:
            rows = db.execute("""SELECT member_id,form_id FROM current_fronts WHERE system_id=?
                ORDER BY position, rowid""", (system_id,)).fetchall()
        fronts: list[Front] = []
        for row in rows:
            member = self.member_selected(account_id, str(row["member_id"]))
            if member is None:
                continue
            form = self.form_selected(account_id, str(row["form_id"]))[0] if row["form_id"] else None
            fronts.append(Front(member, form))
        return fronts

    def current_front(self, account_id: str) -> Front | None:
        """The primary (first listed) fronter, kept for single-fronter callers."""
        fronts = self.current_fronts(account_id)
        return fronts[0] if fronts else None

    def configure_autoproxy(self, account_id: str, selector: str | None) -> Autoproxy:
        """Pin autoproxy to one member, or turn it off, without changing the front.

        Either choice stops front following, so ``autoproxy off`` always means off
        and ``autoproxy MEMBER`` stays on that member through later front switches.
        """
        system_id = self.system_for(account_id)
        if not system_id:
            raise PermissionError("Create a system first.")
        member = None if selector is None else self.member_selected(account_id, selector)
        if selector is not None and member is None:
            raise PermissionError("Member not found or not owned by this account.")
        with self.connect() as db:
            db.execute("""INSERT INTO autoproxy_settings(system_id,member_id,autofront) VALUES (?,?,0)
                ON CONFLICT(system_id) DO UPDATE SET member_id=excluded.member_id, autofront=0""",
                (system_id, member.id if member else None))
        return self.autoproxy(account_id)

    def configure_autofront(self, account_id: str, enabled: bool) -> Autoproxy:
        """Make autoproxy follow whoever is fronting now and after each switch."""
        system_id = self.system_for(account_id)
        if not system_id:
            raise PermissionError("Create a system first.")
        front = self.current_front(account_id) if enabled else None
        with self.connect() as db:
            db.execute("""INSERT INTO autoproxy_settings(system_id,member_id,autofront) VALUES (?,?,?)
                ON CONFLICT(system_id) DO UPDATE SET
                    member_id=CASE WHEN excluded.autofront=1 AND excluded.member_id IS NOT NULL
                        THEN excluded.member_id ELSE autoproxy_settings.member_id END,
                    autofront=excluded.autofront""",
                (system_id, front.member.id if front else None, int(enabled)))
        return self.autoproxy(account_id)

    def autoproxy(self, account_id: str) -> Autoproxy:
        """Return settings; absent rows mean both features are off by default."""
        system_id = self.system_for(account_id)
        if not system_id:
            return Autoproxy(None, False)
        with self.connect() as db:
            row = db.execute("SELECT member_id,autofront FROM autoproxy_settings WHERE system_id=?",
                             (system_id,)).fetchone()
        if not row:
            return Autoproxy(None, False)
        member = self.member_selected(account_id, str(row["member_id"])) if row["member_id"] else None
        return Autoproxy(member, bool(row["autofront"]))

    def configure_color(self, account_id: str, member_selector: str, color: str) -> Member:
        """Set the username color for an owned member using a six-digit RGB value."""
        normalized = color.strip().lower().removeprefix("#")
        if not re.fullmatch(r"[0-9a-f]{6}", normalized):
            raise ValueError("Color must be a six-digit hex value, such as #7b68ee.")
        member = self.member_selected(account_id, member_selector)
        if member is None:
            raise PermissionError("Member not found or not owned by this account.")
        with self.connect() as db:
            db.execute("UPDATE members SET color=? WHERE id=?", (f"#{normalized}", member.id))
        return self.member_selected(account_id, member.id)  # type: ignore[return-value]

    @staticmethod
    def _normalize_pronouns(pronouns: str | None) -> str | None:
        normalized = pronouns.strip() if pronouns else None
        if normalized and len(normalized) > 64:
            raise ValueError("Pronouns must be no more than 64 characters.")
        return normalized

    def configure_pronouns(self, account_id: str, member_selector: str,
                           pronouns: str | None) -> Member:
        """Set or clear the pronouns shown for an owned member."""
        member = self.member_selected(account_id, member_selector)
        if member is None:
            raise PermissionError("Member not found or not owned by this account.")
        normalized = self._normalize_pronouns(pronouns)
        with self.connect() as db:
            db.execute("UPDATE members SET pronouns=? WHERE id=?", (normalized, member.id))
        return self.member_selected(account_id, member.id)  # type: ignore[return-value]

    def configure_form_pronouns(self, account_id: str, form_selector: str,
                                pronouns: str | None) -> Form:
        """Set or clear a form override; cleared forms inherit member pronouns."""
        selected = self.form_selected(account_id, form_selector)
        if selected is None:
            raise PermissionError("Form not found or not owned by this account.")
        form, _ = selected
        normalized = self._normalize_pronouns(pronouns)
        with self.connect() as db:
            db.execute("UPDATE forms SET pronouns=? WHERE id=?", (normalized, form.id))
        return self.form_selected(account_id, form.id)[0]  # type: ignore[index]

    @staticmethod
    def _validate_proxy_tag(prefix: str, suffix: str) -> None:
        """Allow a prefix, a suffix, or both; an empty pair means no tag."""
        if len(prefix) > 32 or len(suffix) > 32:
            raise ValueError("Proxy prefixes and suffixes must each be no more than 32 characters.")

    def configure_form_proxy(self, account_id: str, form_selector: str,
                             prefix: str | None, suffix: str = "") -> Form:
        """Add a form proxy tag, or clear all of its tags when omitted."""
        selected = self.form_selected(account_id, form_selector)
        if selected is None:
            raise PermissionError("Form not found or not owned by this account.")
        form, member = selected
        normalized_prefix, suffix = (prefix or "").strip(), (suffix or "").strip()
        self._validate_proxy_tag(normalized_prefix, suffix)
        with self.connect() as db:
            if normalized_prefix or suffix:
                count = db.execute("SELECT count(*) FROM proxy_tags WHERE form_id=?", (form.id,)).fetchone()[0]
                exists = db.execute("""SELECT 1 FROM proxy_tags
                    WHERE form_id=? AND prefix=? AND suffix=?""",
                    (form.id, normalized_prefix, suffix)).fetchone()
                if count >= MAX_PROXY_TAGS and not exists:
                    raise ValueError(f"A form can have at most {MAX_PROXY_TAGS} proxy tags.")
                collision = db.execute("""SELECT 1 FROM proxy_tags
                    WHERE system_id=? AND prefix=? AND suffix=?
                    AND (form_id IS NULL OR form_id<>?)""",
                    (member.system_id, normalized_prefix, suffix, form.id)).fetchone()
                if collision:
                    raise ValueError("That proxy prefix and suffix are already in use.")
                db.execute("""INSERT OR IGNORE INTO proxy_tags(system_id,form_id,prefix,suffix)
                    VALUES (?,?,?,?)""", (member.system_id, form.id, normalized_prefix, suffix))
                if not (form.prefix or form.suffix):
                    db.execute("UPDATE forms SET prefix=?,suffix=? WHERE id=?",
                               (normalized_prefix, suffix, form.id))
            else:
                db.execute("DELETE FROM proxy_tags WHERE form_id=?", (form.id,))
                db.execute("UPDATE forms SET prefix='',suffix='' WHERE id=?", (form.id,))
        return self.form_selected(account_id, form.id)[0]  # type: ignore[index]

    def configure_member_proxy(self, account_id: str, member_selector: str,
                               prefix: str | None, suffix: str = "") -> Member:
        """Add a member proxy tag, or clear all tags when no prefix is supplied."""
        member = self.member_selected(account_id, member_selector)
        if member is None:
            raise PermissionError("Member not found or not owned by this account.")
        normalized_prefix, suffix = (prefix or "").strip(), (suffix or "").strip()
        self._validate_proxy_tag(normalized_prefix, suffix)
        with self.connect() as db:
            if normalized_prefix or suffix:
                count = db.execute("SELECT count(*) FROM proxy_tags WHERE member_id=?", (member.id,)).fetchone()[0]
                exists = db.execute("""SELECT 1 FROM proxy_tags
                    WHERE member_id=? AND prefix=? AND suffix=?""",
                    (member.id, normalized_prefix, suffix)).fetchone()
                if count >= MAX_PROXY_TAGS and not exists:
                    raise ValueError(f"A member can have at most {MAX_PROXY_TAGS} proxy tags.")
                collision = db.execute("""SELECT 1 FROM proxy_tags
                    WHERE system_id=? AND prefix=? AND suffix=?
                    AND (member_id IS NULL OR member_id<>?)""",
                    (member.system_id, normalized_prefix, suffix, member.id)).fetchone()
                if collision:
                    raise ValueError("That proxy prefix and suffix are already in use.")
                db.execute("""INSERT OR IGNORE INTO proxy_tags(system_id,member_id,prefix,suffix)
                    VALUES (?,?,?,?)""", (member.system_id, member.id, normalized_prefix, suffix))
                if not (member.prefix or member.suffix):
                    db.execute("UPDATE members SET prefix=?,suffix=? WHERE id=?",
                               (normalized_prefix, suffix, member.id))
            else:
                db.execute("DELETE FROM proxy_tags WHERE member_id=?", (member.id,))
                db.execute("UPDATE members SET prefix='',suffix='' WHERE id=?", (member.id,))
        return self.member_selected(account_id, member.id)  # type: ignore[return-value]

    def proxy_tags(self, member_id: str | None = None, form_id: str | None = None) -> list[ProxyTag]:
        """Return all tags for exactly one member or form in configured order."""
        if (member_id is None) == (form_id is None):
            raise ValueError("Specify exactly one member or form.")
        column, value = ("member_id", member_id) if member_id else ("form_id", form_id)
        with self.connect() as db:
            rows = db.execute(f"""SELECT prefix,suffix FROM proxy_tags WHERE {column}=?
                ORDER BY id""", (value,)).fetchall()
        return [ProxyTag(str(row["prefix"]), str(row["suffix"])) for row in rows]

    def remove_proxy_tag(self, account_id: str, selector: str, prefix: str,
                         suffix: str = "", *, form: bool = False) -> None:
        """Remove one owned tag while retaining every other configured tag."""
        selected = self.form_selected(account_id, selector) if form else self.member_selected(account_id, selector)
        if selected is None:
            raise PermissionError("Member or form not found or not owned by this account.")
        target = selected[0] if form else selected
        column = "form_id" if form else "member_id"
        with self.connect() as db:
            result = db.execute(f"DELETE FROM proxy_tags WHERE {column}=? AND prefix=? AND suffix=?",
                                (target.id, prefix, suffix))
            if not result.rowcount:
                raise ValueError("That proxy tag is not configured.")
            remaining = db.execute(f"""SELECT prefix,suffix FROM proxy_tags WHERE {column}=?
                ORDER BY id LIMIT 1""", (target.id,)).fetchone()
            table = "forms" if form else "members"
            db.execute(f"UPDATE {table} SET prefix=?,suffix=? WHERE id=?",
                       (remaining["prefix"], remaining["suffix"], target.id) if remaining else ("", "", target.id))

    def replace_proxy_tags(self, account_id: str, selector: str,
                           tags: Iterable[ProxyTag], *, form: bool = False) -> list[ProxyTag]:
        """Replace all tags for one owned identity in one transaction."""
        selected = self.form_selected(account_id, selector) if form else self.member_selected(account_id, selector)
        if selected is None:
            raise PermissionError("Member or form not found or not owned by this account.")
        target = selected[0] if form else selected
        member = selected[1] if form else selected
        values = [ProxyTag(tag.prefix.strip(), tag.suffix.strip()) for tag in tags]
        if len(values) > MAX_PROXY_TAGS:
            raise ValueError(f"An identity can have at most {MAX_PROXY_TAGS} proxy tags.")
        for tag in values:
            self._validate_proxy_tag(tag.prefix, tag.suffix)
            if not tag.prefix and not tag.suffix:
                raise ValueError("Each proxy tag needs a prefix, a suffix, or both.")
        pairs = {(tag.prefix, tag.suffix) for tag in values}
        if len(pairs) != len(values):
            raise ValueError("Duplicate proxy tags are not allowed.")
        column = "form_id" if form else "member_id"
        table = "forms" if form else "members"
        with self.connect() as db:
            if values:
                placeholders = ",".join("(?,?)" for _ in values)
                parameters = [part for tag in values for part in (tag.prefix, tag.suffix)]
                # Exclude the complete ownership identity rather than relying on
                # SQLite's null-safe ``IS NOT`` operator on one nullable column.
                # Rows for every other member and form must remain candidates.
                ownership = ("member_id=? AND form_id IS NULL" if not form else
                             "form_id=? AND member_id IS NULL")
                collision = db.execute(f"""SELECT prefix,suffix,member_id,form_id FROM proxy_tags
                    WHERE system_id=? AND NOT ({ownership})
                    AND (prefix,suffix) IN ({placeholders})
                    ORDER BY id LIMIT 1""",
                    (member.system_id, target.id, *parameters)).fetchone()
                if collision:
                    owner_type = "form" if collision["form_id"] is not None else "member"
                    owner_id = collision[f"{owner_type}_id"]
                    rendered = f'{collision["prefix"]}{collision["suffix"]}'
                    raise ValueError(
                        f'Proxy tag "{rendered}" is already assigned to another '
                        f'{owner_type} ({owner_id}).'
                    )
            # Tags that survive the replacement keep their voice shortcut.
            voices = {(row["prefix"], row["suffix"]): row["voice_id"] for row in db.execute(
                f"SELECT prefix,suffix,voice_id FROM proxy_tags WHERE {column}=?", (target.id,))}
            db.execute(f"DELETE FROM proxy_tags WHERE {column}=?", (target.id,))
            db.executemany(
                f"INSERT INTO proxy_tags(system_id,{column},prefix,suffix,voice_id) VALUES (?,?,?,?,?)",
                [(member.system_id, target.id, tag.prefix, tag.suffix,
                  voices.get((tag.prefix, tag.suffix))) for tag in values],
            )
            primary = values[0] if values else ProxyTag("")
            db.execute(f"UPDATE {table} SET prefix=?,suffix=? WHERE id=?",
                       (primary.prefix, primary.suffix, target.id))
        return self.proxy_tags(form_id=target.id) if form else self.proxy_tags(member_id=target.id)

    def tag_identity(self, account_id: str, selector: str,
                     form: bool | None = None) -> tuple[Member, Form | None]:
        """Resolve a member or form selector to its base member and optional form.

        ``form`` limits the lookup to forms (True) or members (False); by default
        a member wins and forms are tried second.
        """
        member = self.member_selected(account_id, selector) if form is not True else None
        if member is not None or form is False:
            if member is None:
                raise PermissionError("Member not found or not owned by this account.")
            return member, None
        selected = self.form_selected(account_id, selector)
        if selected is None:
            raise PermissionError("Member or form not found or not owned by this account.")
        form, member = selected
        return member, form

    def configure_tag_voice(self, account_id: str, selector: str, prefix: str, suffix: str = "",
                            voice_id: str | None = None, *,
                            form: bool | None = None) -> list[tuple[ProxyTag, Voice | None]]:
        """Make one proxy tag speak with a specific custom voice of its member.

        The tag is added first when the member or form does not have it yet, so a
        single command creates a working shortcut. ``voice_id=None`` returns the
        tag to the member's selected voice; the tag itself is kept.
        """
        member, form = self.tag_identity(account_id, selector, form)
        prefix, suffix = prefix.strip(), suffix.strip()
        if not prefix and not suffix:
            raise ValueError("A voice shortcut needs a proxy tag with a prefix, a suffix, or both.")
        if voice_id is not None:
            self.member_voice(account_id, member.id, voice_id)
        column, target = ("form_id", form.id) if form else ("member_id", member.id)
        with self.connect() as db:
            exists = db.execute(f"SELECT 1 FROM proxy_tags WHERE {column}=? AND prefix=? AND suffix=?",
                                (target, prefix, suffix)).fetchone()
        if not exists:
            if voice_id is None:
                raise ValueError("That proxy tag is not configured.")
            if form:
                self.configure_form_proxy(account_id, form.id, prefix, suffix)
            else:
                self.configure_member_proxy(account_id, member.id, prefix, suffix)
        with self.connect() as db:
            db.execute(f"UPDATE proxy_tags SET voice_id=? WHERE {column}=? AND prefix=? AND suffix=?",
                       (voice_id, target, prefix, suffix))
        return self.tag_voices(member_id=None if form else member.id, form_id=form.id if form else None)

    def tag_voices(self, member_id: str | None = None,
                   form_id: str | None = None) -> list[tuple[ProxyTag, Voice | None]]:
        """Every tag of one member or form, with the voice it speaks in when one is set."""
        if (member_id is None) == (form_id is None):
            raise ValueError("Specify exactly one member or form.")
        column, value = ("member_id", member_id) if member_id else ("form_id", form_id)
        owner = "t.member_id" if member_id else "(SELECT member_id FROM forms WHERE id=t.form_id)"
        with self.connect() as db:
            rows = db.execute(f"""SELECT t.prefix,t.suffix,v.* FROM proxy_tags t
                LEFT JOIN voices v ON v.id=t.voice_id AND v.member_id={owner}
                WHERE t.{column}=? ORDER BY t.id""", (value,)).fetchall()
        return [(ProxyTag(str(row["prefix"]), str(row["suffix"])),
                 self._voice(row) if row["id"] is not None else None) for row in rows]

    @staticmethod
    def _speaking_with(member: Member, storage_id: str | None) -> Member:
        """The member as it should sound when a tag or proxy carries its own voice."""
        if not storage_id:
            return member
        return replace(member, voice_reference=f"{storage_id}.wav", voice_source="custom")

    def configure_voice(self, account_id: str, member_selector: str, voice_reference: str | None,
                        voice_settings: str | dict[str, Any] = "{}", playback: str = "send",
                        source_type: str | None = None) -> Member:
        """Configure an owned member's synthesis and playback destinations."""
        if playback not in {"off", "local", "send", "both"}:
            raise ValueError("Playback must be off, local, send, or both.")
        normalized = normalize_voice_settings(voice_settings)
        member = self.member_selected(account_id, member_selector)
        if member is None:
            raise PermissionError("Member not found or not owned by this account.")
        if playback != "off" and not voice_reference:
            # Nothing is selected but the member has exactly one uploaded voice:
            # that voice is the only sensible choice, so use it rather than asking.
            only = self.member_voices(member.id)
            if len(only) != 1:
                raise ValueError("Voice playback requires a voice reference.")
            voice_reference, source_type = f"{only[0].storage_id}.wav", "custom"
        if source_type is not None and source_type not in {"generic", "custom", "legacy_clone"}:
            raise ValueError("Voice source type is invalid.")
        selected_source = source_type or member.voice_source
        with self.connect() as db:
            db.execute("UPDATE members SET voice_reference=?, voice_source=?, voice_settings=?, playback=? WHERE id=?",
                       (voice_reference, selected_source, normalized, playback, member.id))
        return self.member_selected(account_id, member.id)  # type: ignore[return-value]

    def configure_speech_formatting(self, account_id: str, member_selector: str, enabled: bool,
                                    strikethrough: str = "normal") -> Member:
        """Choose whether Markdown meaning, rather than its punctuation, reaches TTS."""
        if strikethrough not in {"mumble", "normal", "omit", "whisper"}:
            raise ValueError("Crossed-out speech must be mumble, normal, omit, or whisper.")
        member = self.member_selected(account_id, member_selector)
        if member is None:
            raise PermissionError("Member not found or not owned by this account.")
        with self.connect() as db:
            db.execute("UPDATE members SET speech_formatting=?, strikethrough_speech=? WHERE id=?",
                       (int(enabled), strikethrough, member.id))
        return self.member_selected(account_id, member.id)  # type: ignore[return-value]

    def match_member(self, account_id: str, content: str) -> tuple[Member, str] | None:
        match = self.match_proxy(account_id, content)
        return (match[0], match[1]) if match else None

    def match_proxy(self, account_id: str, content: str) -> tuple[Member, str, str | None] | None:
        """Match proxy tags, returning the identity, the body, and the tag's voice ID.

        When the matched tag is a voice shortcut, the returned member already
        speaks with that voice.
        """
        with self.connect() as db:
            form_rows = db.execute("""SELECT f.id,t.prefix,t.suffix,v.id voice_id,v.storage_id
                FROM proxy_tags t
                JOIN forms f ON f.id=t.form_id JOIN members m ON m.id=f.member_id
                JOIN owners o ON o.system_id=m.system_id
                LEFT JOIN voices v ON v.id=t.voice_id AND v.member_id=m.id
                WHERE o.account_id=?
                ORDER BY length(t.prefix)+length(t.suffix) DESC,t.id""", (account_id,)).fetchall()
            rows = db.execute("""SELECT m.*,t.prefix tag_prefix,t.suffix tag_suffix,
                v.id tag_voice_id,v.storage_id tag_storage_id FROM proxy_tags t
                JOIN members m ON m.id=t.member_id JOIN owners o ON o.system_id=m.system_id
                LEFT JOIN voices v ON v.id=t.voice_id AND v.member_id=m.id
                WHERE o.account_id=? ORDER BY length(t.prefix)+length(t.suffix) DESC,t.id""",
                (account_id,)).fetchall()
        # Forms and members compete in one list, longest tag first, so a short
        # suffix-only tag like "-a" never steals "a:hi-a" from the tag "a:…-a".
        # On equal length a form wins, as it always has.
        candidates = sorted(
            [(len(row["prefix"]) + len(row["suffix"]), 0, index, row) for index, row in enumerate(form_rows)]
            + [(len(row["tag_prefix"]) + len(row["tag_suffix"]), 1, index, row) for index, row in enumerate(rows)],
            key=lambda item: (-item[0], item[1], item[2]))
        # Tags match whatever the capitalization ("A-text" uses "a-"), but an exact
        # match is tried first so a system that tells "a-" and "A-" apart keeps working.
        for ignore_case in (False, True):
            for _, is_member, _, row in candidates:
                if not is_member:
                    body = strip_proxy_tag(content, row["prefix"], row["suffix"], ignore_case=ignore_case)
                    if body:
                        identity = self.proxy_identity(account_id, str(row["id"]))
                        if identity:
                            return self._speaking_with(identity, row["storage_id"]), body, row["voice_id"]
                    continue
                values = dict(row)
                prefix, suffix = values.pop("tag_prefix"), values.pop("tag_suffix")
                voice_id, storage_id = values.pop("tag_voice_id"), values.pop("tag_storage_id")
                body = strip_proxy_tag(content, prefix, suffix, ignore_case=ignore_case)
                if body:
                    member = Member(**values)
                    # Proxy tags select the stable member, but presentation is
                    # allowed to come from their configured default form.
                    identity = self.proxy_identity(account_id, member.id) or member
                    return self._speaking_with(identity, storage_id), body, voice_id
        return None

    def record_proxy(self, source_id: str, proxy_id: str, channel_id: str, member: Member, owner: str,
                     voice_id: str | None = None) -> bool:
        if self.system_for(owner) != member.system_id:
            raise PermissionError("Account does not own this member.")
        try:
            with self.connect() as db:
                db.execute("""INSERT INTO proxied_messages
                    (proxy_message_id,source_message_id,channel_id,system_id,member_id,owner_account_id,voice_id)
                    VALUES (?,?,?,?,?,?,?)""",
                    (proxy_id, source_id, channel_id, member.system_id, member.id, owner, voice_id))
            return True
        except sqlite3.IntegrityError:
            return False

    def source_was_processed(self, source_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM proxied_messages WHERE source_message_id=?", (source_id,)).fetchone() is not None

    def create_link(self, account_id: str, lifetime_seconds: int = 900) -> str:
        system_id = self.system_for(account_id)
        if not system_id:
            raise PermissionError("Create a system first.")
        token = short_hash(15)
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.connect() as db:
            db.execute("INSERT INTO links VALUES (?,?,?,?,NULL)",
                       (digest, system_id, account_id, int(time.time()) + lifetime_seconds))
        return token

    def redeem_link(self, account_id: str, token: str) -> str:
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.connect() as db:
            row = db.execute("SELECT * FROM links WHERE token_hash=? AND used_at IS NULL AND expires_at>=?",
                             (digest, int(time.time()))).fetchone()
            if not row:
                raise PermissionError("That link code is invalid, expired, or already used.")
            if row["created_by"] == account_id:
                raise PermissionError("The code must be redeemed by the other account.")
            existing = db.execute("SELECT system_id FROM owners WHERE account_id=?", (account_id,)).fetchone()
            if existing and existing[0] != row["system_id"]:
                raise PermissionError("This account already belongs to another system.")
            db.execute("INSERT OR IGNORE INTO owners VALUES (?,?)", (account_id, row["system_id"]))
            db.execute("UPDATE links SET used_at=? WHERE token_hash=?", (int(time.time()), digest))
            return str(row["system_id"])

    def proxy_owned_by(self, proxy_id: str, account_id: str, channel_id: str | None = None) -> bool:
        with self.connect() as db:
            return db.execute("""SELECT 1 FROM proxied_messages p JOIN owners o ON o.system_id=p.system_id
                WHERE p.proxy_message_id=? AND o.account_id=? AND p.deleted_at IS NULL
                AND (? IS NULL OR p.channel_id=?)""",
                (proxy_id, account_id, channel_id, channel_id)).fetchone() is not None

    def latest_proxy_for(self, account_id: str, channel_id: str) -> str | None:
        """Return the newest live proxy this account sent in a channel, if any."""
        with self.connect() as db:
            row = db.execute("""SELECT p.proxy_message_id FROM proxied_messages p
                JOIN owners o ON o.system_id=p.system_id AND o.account_id=p.owner_account_id
                WHERE p.owner_account_id=? AND p.channel_id=? AND p.deleted_at IS NULL
                ORDER BY p.created_at DESC, p.rowid DESC LIMIT 1""",
                (account_id, channel_id)).fetchone()
        return str(row["proxy_message_id"]) if row else None

    def proxy_identity_for(self, proxy_id: str, account_id: str) -> Member | None:
        """Return the current identity for an owned, live proxy message.

        A proxy sent through a voice shortcut keeps that voice when it is edited.
        """
        with self.connect() as db:
            row = db.execute("""SELECT p.member_id,v.storage_id FROM proxied_messages p
                JOIN owners o ON o.system_id=p.system_id
                LEFT JOIN voices v ON v.id=p.voice_id AND v.member_id=p.member_id
                WHERE p.proxy_message_id=? AND o.account_id=? AND p.deleted_at IS NULL""",
                (proxy_id, account_id)).fetchone()
        if not row:
            return None
        identity = self.proxy_identity(account_id, str(row["member_id"]))
        return self._speaking_with(identity, row["storage_id"]) if identity else None

    def replace_proxy(self, old_proxy_id: str, new_proxy_id: str, member: Member, account_id: str) -> bool:
        """Move durable attribution to a re-proxied message, if the caller owns both."""
        if self.system_for(account_id) != member.system_id:
            return False
        try:
            with self.connect() as db:
                cursor = db.execute("""UPDATE proxied_messages
                    SET proxy_message_id=?, member_id=?, owner_account_id=?, voice_id=NULL
                    WHERE proxy_message_id=? AND system_id=? AND deleted_at IS NULL""",
                    (new_proxy_id, member.id, account_id, old_proxy_id, member.system_id))
                return cursor.rowcount == 1
        except sqlite3.IntegrityError:
            return False

    def mark_proxy_deleted(self, proxy_id: str, account_id: str) -> bool:
        with self.connect() as db:
            cursor = db.execute("""UPDATE proxied_messages SET deleted_at=unixepoch()
                WHERE proxy_message_id=? AND deleted_at IS NULL AND system_id=(
                    SELECT system_id FROM owners WHERE account_id=?)""", (proxy_id, account_id))
            return cursor.rowcount == 1

    @staticmethod
    def _voice(row: sqlite3.Row) -> Voice:
        return Voice(str(row["id"]), str(row["member_id"]), str(row["name"]),
                     str(row["storage_id"]), str(row["storage_provider"]),
                     bool(row["is_default"]), int(row["created_at"]),
                     int(row["updated_at"]), str(row["created_by"]))

    def create_member_voice(self, account_id: str, member_id: str, voice_id: str,
                            name: str, storage_id: str, provider: str,
                            make_default: bool = False) -> Voice:
        member = self.member_selected(account_id, member_id)
        if member is None:
            raise PermissionError("Member not found or permission denied.")
        now = int(time.time())
        try:
            with self.connect() as db:
                has_voice = db.execute("SELECT 1 FROM voices WHERE member_id=?", (member.id,)).fetchone()
                default = make_default or has_voice is None
                if default:
                    db.execute("UPDATE voices SET is_default=0, updated_at=? WHERE member_id=?", (now, member.id))
                db.execute("""INSERT INTO voices
                    (id,member_id,name,storage_id,storage_provider,is_default,created_at,updated_at,created_by)
                    VALUES (?,?,?,?,?,?,?,?,?)""",
                    (voice_id, member.id, name, storage_id, provider, int(default), now, now, account_id))
                row = db.execute("SELECT * FROM voices WHERE id=?", (voice_id,)).fetchone()
        except sqlite3.IntegrityError as error:
            raise ValueError("That voice name is already used for this member.") from error
        return self._voice(row)

    def member_voices(self, member_id: str) -> list[Voice]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM voices WHERE member_id=? ORDER BY is_default DESC, created_at, id",
                              (member_id,)).fetchall()
        return [self._voice(row) for row in rows]

    def member_voice(self, account_id: str, member_id: str, voice_id: str) -> Voice:
        if self.member_selected(account_id, member_id) is None:
            raise PermissionError("Member not found or permission denied.")
        with self.connect() as db:
            row = db.execute("SELECT * FROM voices WHERE id=? AND member_id=?", (voice_id, member_id)).fetchone()
        if row is None:
            raise ValueError("Voice not found.")
        return self._voice(row)

    def update_member_voice(self, account_id: str, member_id: str, voice_id: str,
                            *, name: str | None = None, make_default: bool = False) -> Voice:
        self.member_voice(account_id, member_id, voice_id)
        now = int(time.time())
        try:
            with self.connect() as db:
                if make_default:
                    db.execute("UPDATE voices SET is_default=0, updated_at=? WHERE member_id=?", (now, member_id))
                if name is not None:
                    name = name.strip()
                    if not name or len(name) > 80:
                        raise ValueError("Voice name must contain 1 to 80 characters.")
                db.execute("UPDATE voices SET name=COALESCE(?,name), is_default=CASE WHEN ? THEN 1 ELSE is_default END, updated_at=? WHERE id=?",
                           (name, int(make_default), now, voice_id))
                row = db.execute("SELECT * FROM voices WHERE id=?", (voice_id,)).fetchone()
        except sqlite3.IntegrityError as error:
            raise ValueError("That voice name is already used for this member.") from error
        return self._voice(row)

    def delete_member_voice(self, account_id: str, member_id: str, voice_id: str) -> None:
        voice = self.member_voice(account_id, member_id, voice_id)
        with self.connect() as db:
            db.execute("DELETE FROM voices WHERE id=?", (voice_id,))
            if voice.is_default:
                replacement = db.execute("SELECT id FROM voices WHERE member_id=? ORDER BY created_at,id LIMIT 1",
                                         (member_id,)).fetchone()
                if replacement:
                    db.execute("UPDATE voices SET is_default=1, updated_at=? WHERE id=?",
                               (int(time.time()), replacement["id"]))

    def restore_member_voice(self, voice: Voice) -> None:
        with self.connect() as db:
            if voice.is_default:
                db.execute("UPDATE voices SET is_default=0 WHERE member_id=?", (voice.member_id,))
            db.execute("INSERT INTO voices VALUES (?,?,?,?,?,?,?,?,?)",
                       (voice.id, voice.member_id, voice.name, voice.storage_id,
                        voice.storage_provider, int(voice.is_default), voice.created_at,
                        voice.updated_at, voice.created_by))

    def _owned_system_id(self, account_id: str) -> str:
        system_id = self.system_for(account_id)
        if system_id is None:
            raise PermissionError("Create a system first.")
        return system_id

    def system_privacy(self, system_id: str) -> SystemPrivacy:
        with self.connect() as db:
            row = db.execute("SELECT system_public,front_public FROM system_privacy WHERE system_id=?",
                             (system_id,)).fetchone()
        return SystemPrivacy(bool(row[0]), bool(row[1])) if row else SystemPrivacy()

    def configure_system_privacy(self, account_id: str, target: str, public: bool) -> SystemPrivacy:
        """Make the system card or its current front public or private in the API."""
        system_id = self._owned_system_id(account_id)
        column = {"system": "system_public", "front": "front_public"}.get(target)
        if column is None:
            raise ValueError("System privacy target must be system or front.")
        with self.connect() as db:
            db.execute(f"""INSERT INTO system_privacy(system_id,{column}) VALUES (?,?)
                ON CONFLICT(system_id) DO UPDATE SET {column}=excluded.{column}""",
                       (system_id, int(public)))
        return self.system_privacy(system_id)

    @staticmethod
    def _member_privacy(row: sqlite3.Row | None) -> MemberPrivacy:
        if row is None:
            return MemberPrivacy()
        return MemberPrivacy(bool(row["public"]), frozenset(json.loads(row["hidden_fields"])))

    def member_privacy(self, member_id: str) -> MemberPrivacy:
        with self.connect() as db:
            row = db.execute("SELECT public,hidden_fields FROM member_privacy WHERE member_id=?",
                             (member_id,)).fetchone()
        return self._member_privacy(row)

    def member_privacy_for_system(self, system_id: str) -> dict[str, MemberPrivacy]:
        """Return every member's privacy, including the private default for unset members."""
        with self.connect() as db:
            rows = db.execute("""SELECT m.id, p.public, p.hidden_fields FROM members m
                LEFT JOIN member_privacy p ON p.member_id=m.id WHERE m.system_id=?""",
                              (system_id,)).fetchall()
        return {row["id"]: (self._member_privacy(row) if row["public"] is not None else MemberPrivacy())
                for row in rows}

    def configure_member_privacy(self, account_id: str, selector: str, public: bool | None = None,
                                 hide: Iterable[str] = (), show: Iterable[str] = ()
                                 ) -> tuple[Member, MemberPrivacy]:
        """Change one owned member's API visibility and hidden fields."""
        member = self.member_selected(account_id, selector)
        if member is None:
            raise PermissionError("Member not found or not owned by this account.")
        hide, show = {field.casefold() for field in hide}, {field.casefold() for field in show}
        unknown = (hide | show) - set(PRIVACY_FIELDS)
        if unknown:
            raise ValueError(f"Unknown privacy field: {', '.join(sorted(unknown))}. "
                             f"Fields are {', '.join(PRIVACY_FIELDS)}.")
        current = self.member_privacy(member.id)
        hidden = (set(current.hidden_fields) | hide) - show
        visible = current.public if public is None else public
        with self.connect() as db:
            db.execute("""INSERT INTO member_privacy(member_id,public,hidden_fields) VALUES (?,?,?)
                ON CONFLICT(member_id) DO UPDATE SET public=excluded.public,
                hidden_fields=excluded.hidden_fields""",
                       (member.id, int(visible), json.dumps(sorted(hidden))))
        return member, self.member_privacy(member.id)

    def public_group_ids(self, system_id: str) -> set[str]:
        with self.connect() as db:
            rows = db.execute("""SELECT g.id FROM groups g JOIN group_privacy p ON p.group_id=g.id
                WHERE g.system_id=? AND p.public=1""", (system_id,)).fetchall()
        return {row[0] for row in rows}

    def configure_group_privacy(self, account_id: str, selector: str, public: bool) -> Group:
        group = self.group_selected(account_id, selector)
        if group is None:
            raise PermissionError("Group not found or not owned by this account.")
        with self.connect() as db:
            db.execute("""INSERT INTO group_privacy(group_id,public) VALUES (?,?)
                ON CONFLICT(group_id) DO UPDATE SET public=excluded.public""",
                       (group.id, int(public)))
        return group

    def system_fronts(self, system_id: str) -> list[Front]:
        """Return a system's fronters by system ID rather than by owner account."""
        with self.connect() as db:
            rows = db.execute("""SELECT member_id,form_id FROM current_fronts WHERE system_id=?
                ORDER BY position, rowid""", (system_id,)).fetchall()
        fronts: list[Front] = []
        for row in rows:
            member = self.public_member_by_id(str(row["member_id"]))
            if member is None or member.system_id != system_id:
                continue
            selected = self.public_form_by_id(str(row["form_id"])) if row["form_id"] else None
            fronts.append(Front(member, selected[0] if selected else None))
        return fronts

    def system_front(self, system_id: str) -> Front | None:
        """The primary fronter by system ID, kept for single-fronter callers."""
        fronts = self.system_fronts(system_id)
        return fronts[0] if fronts else None

    @staticmethod
    def _api_token(row: sqlite3.Row) -> ApiToken:
        return ApiToken(row["id"], row["system_id"], row["name"], row["scope"],
                        row["created_by"], row["created_at"], row["last_used_at"])

    def create_api_token(self, account_id: str, scope: str = "read:public",
                         name: str = "") -> tuple[ApiToken, str]:
        """Create a token and return it with its secret, which is only available now."""
        system_id = self._owned_system_id(account_id)
        scope = scope.strip().casefold()
        if scope not in API_TOKEN_SCOPES:
            raise ValueError(f"Token scope must be {', '.join(API_TOKEN_SCOPES[:-1])} or {API_TOKEN_SCOPES[-1]}.")
        name = " ".join(name.split()) or "API token"
        if len(name) > 80:
            raise ValueError("Token name must be 80 characters or fewer.")
        with self.connect() as db:
            count = db.execute("SELECT COUNT(*) FROM api_tokens WHERE system_id=?",
                               (system_id,)).fetchone()[0]
            if count >= MAX_API_TOKENS:
                raise ValueError(f"A system can have at most {MAX_API_TOKENS} API tokens; revoke one first.")
            while True:
                token_id = short_hash(8)
                secret = f"ppk_{token_id}_{secrets.token_urlsafe(32)}"
                try:
                    db.execute("INSERT INTO api_tokens VALUES (?,?,?,?,?,?,?,NULL)",
                               (token_id, hashlib.sha256(secret.encode()).hexdigest(), system_id,
                                name, scope, account_id, int(time.time())))
                    break
                except sqlite3.IntegrityError:
                    continue
            row = db.execute("SELECT * FROM api_tokens WHERE id=?", (token_id,)).fetchone()
        return self._api_token(row), secret

    def api_tokens(self, account_id: str) -> list[ApiToken]:
        system_id = self._owned_system_id(account_id)
        with self.connect() as db:
            rows = db.execute("SELECT * FROM api_tokens WHERE system_id=? ORDER BY created_at,id",
                              (system_id,)).fetchall()
        return [self._api_token(row) for row in rows]

    def revoke_api_token(self, account_id: str, token_id: str) -> int:
        """Delete one of the system's tokens, or every token with `all`; returns the count."""
        system_id = self._owned_system_id(account_id)
        token_id = token_id.strip()
        with self.connect() as db:
            if token_id.casefold() == "all":
                deleted = db.execute("DELETE FROM api_tokens WHERE system_id=?", (system_id,)).rowcount
            else:
                deleted = db.execute("DELETE FROM api_tokens WHERE system_id=? AND id=?",
                                     (system_id, token_id)).rowcount
        if not deleted and token_id.casefold() != "all":
            raise ValueError("No API token with that ID belongs to your system.")
        return deleted

    def resolve_api_token(self, secret: str) -> ApiToken | None:
        """Look up a presented token by hash, recording use at most once a minute."""
        digest = hashlib.sha256(secret.strip().encode()).hexdigest()
        now = int(time.time())
        with self.connect() as db:
            row = db.execute("SELECT * FROM api_tokens WHERE token_hash=?", (digest,)).fetchone()
            if row is None:
                return None
            if row["last_used_at"] is None or row["last_used_at"] < now - 60:
                db.execute("UPDATE api_tokens SET last_used_at=? WHERE id=?", (now, row["id"]))
                row = db.execute("SELECT * FROM api_tokens WHERE id=?", (row["id"],)).fetchone()
        return self._api_token(row)
