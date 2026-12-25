"""Who may sign in: the users of the config, and the people and tokens an admin adds while the server runs.

The config stays the source for its own users: their name, groups and admin flag change there. What an admin does at
run time is saved in ``users.json`` in the state directory: people added, people disabled, tokens issued and revoked.
Only the hash of a token is ever kept. A person is disabled, never deleted: files, notes and formulas belong to an id,
and an id given to somebody else would hand them over.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from .config import Name, TokenSpec, parse_expiry
from .state import CorruptStateError, read_state, state_lock, write_state

MAX_TOKENS = 20  # working tokens issued to one person
TOKEN_ID_CHARS = 12
#: One lock for each users.json, for the changes made in this process, where the system may have no lock on a folder.
_WRITERS: dict[Path, threading.Lock] = {}


class PeopleError(Exception):
    """A change the current state of things does not allow (the id is taken, no admin would be left)."""


@dataclass
class User:
    id: str
    name: str
    groups: set[str]
    token_sha256: str  # "": no main token
    admin: bool = False
    token_expires: datetime | None = None  # the main token works until this time; None: no expiry
    # further (hash, expiry) pairs, so a token can be rotated: the new one is added, the old one expires
    more_tokens: tuple[tuple[str, datetime | None], ...] = ()
    device_key_env: str | None = None  # names the variable with their own device's key (kharness/egress.py)

    def tokens(self) -> list[tuple[str, datetime | None]]:
        """Every (hash, expiry) pair, expired ones too."""
        return [(h, expires) for h, expires in [(self.token_sha256, self.token_expires), *self.more_tokens] if h]

    def token_hashes(self, now: datetime) -> list[str]:
        """The token hashes this user may sign in with at ``now``: expired ones are left out."""
        return [h for h, expires in self.tokens() if expires is None or now < expires]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(24)


class Saved(BaseModel):
    """What was changed about one person at run time."""

    model_config = ConfigDict(extra="ignore")

    id: Name
    added: bool = False  # added at run time; False: a user of the config, whose own fields are not kept here
    name: Annotated[str, Field(max_length=200)] = ""
    groups: list[Name] = Field(default_factory=list)
    admin: bool = False
    disabled: bool = False
    tokens: list[TokenSpec] = Field(default_factory=list)  # issued at run time
    revoked: list[str] = Field(default_factory=list)  # hashes of config tokens that no longer work


def _saved_items(items: Any) -> dict[str, Saved]:
    people = [Saved.model_validate(i) for i in items]
    if len({p.id for p in people}) != len(people):
        raise ValueError("the same person twice")
    return {p.id: p for p in people}


def read_saved(state_dir: Path) -> dict[str, Saved]:
    """The saved changes. An unreadable file always stops the boot, also under ``allow_state_reset``: starting over
    from the config would let everyone who was disabled back in."""
    path = Path(state_dir) / "users.json"
    try:
        return read_state(path, "users", _saved_items) or {}
    except CorruptStateError as exc:
        raise CorruptStateError(
            f"{path} is unreadable ({exc.__cause__}). Restore it from a backup. Without it every added person is gone "
            "and every disabled person and revoked token of the config works again, so it is never reset by itself"
        ) from exc


class People:
    """The config's users with the saved changes applied. Each change is on disk before it counts."""

    def __init__(
        self,
        configured: Mapping[str, User],
        state_dir: Path,
        now: Callable[[], datetime],
        apply: Callable[[dict[str, User]], None],
        audit: Callable[[str, dict[str, Any]], Any],
    ) -> None:
        self.configured = dict(configured)
        self.path = Path(state_dir) / "users.json"
        self.now = now
        self._apply = apply  # gets everyone who may sign in after each change
        self._audit = audit
        self._lock = threading.Lock()
        self._writers = _WRITERS.setdefault(self.path.resolve(), threading.Lock())
        self._saved = self._on_disk()
        self._users = self._active(self._saved)

    def _on_disk(self) -> dict[str, Saved]:
        return {
            # the config has taken this person over, for good: if it drops them, what they were before must not return
            p: s.model_copy(update={"added": False, "name": "", "groups": [], "admin": False})
            if s.added and p in self.configured
            else s
            for p, s in read_saved(self.path.parent).items()
        }

    @contextmanager
    def _changing(self) -> Iterator[None]:
        """The right to change the file, on top of what it holds now: another harness on this folder, in this process or
        another, may have changed it since it was read here, and the whole file is written. A backup waits as well, so
        it gets a change with the chats it ends, or neither."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._writers, state_lock(self.path.parent, alone=True):
            saved = self._on_disk()
            if saved != self._saved:
                self._saved, self._users = saved, self._active(saved)
                self._apply(self._users)
            yield

    def save(self) -> None:
        """Keep the changes as they stand: at the end of a boot, so one that failed changed nobody."""
        with self._changing():
            self._save(self._saved)

    @property
    def users(self) -> dict[str, User]:
        """Everyone who may sign in now."""
        return self._users

    # ---------- who is there ----------
    def _user(self, person: str, saved: Mapping[str, Saved]) -> User | None:
        """One person as they stand, disabled or not; None when there is no such person."""
        s, u = saved.get(person), self.configured.get(person)
        if u is None:
            if s is None or not s.added:
                return None
            u = User(s.id, s.name or s.id, set(s.groups), "", s.admin)
        if s is None:
            return u
        kept = [(h, expires) for h, expires in u.tokens() if h not in s.revoked]
        issued = [(t.sha256, parse_expiry(t.expires) if t.expires else None) for t in s.tokens]
        return replace(u, token_sha256="", token_expires=None, more_tokens=(*kept, *issued))

    def _active(self, saved: Mapping[str, Saved]) -> dict[str, User]:
        everyone = {p: self._user(p, saved) for p in (*self.configured, *saved)}
        return {p: u for p, u in everyone.items() if u is not None and not (p in saved and saved[p].disabled)}

    def view(self) -> list[dict[str, Any]]:
        """Everyone, for an admin: never a token or its hash, only the id a token is revoked by."""
        now, out = self.now(), []
        with self._lock:
            saved = dict(self._saved)
        for person in sorted({*self.configured, *saved}):
            u = self._user(person, saved)
            if u is None:
                continue
            tokens = [
                {
                    "id": h[:TOKEN_ID_CHARS],
                    "expires": expires.isoformat() if expires else None,
                    "expired": expires is not None and now >= expires,
                }
                for h, expires in u.tokens()
            ]
            out.append(
                {
                    "id": person,
                    "name": u.name,
                    "groups": sorted(u.groups),
                    "admin": u.admin,
                    "disabled": person in saved and saved[person].disabled,
                    "from_config": person in self.configured,
                    "tokens": tokens,
                }
            )
        return out

    # ---------- changes ----------
    def _save(self, saved: Mapping[str, Saved]) -> None:
        write_state(self.path, "users", [p.model_dump() for p in saved.values()])

    def _commit(self, changed: Saved) -> None:
        """Save one person's record and let it count; `_changing` is held."""
        saved = {**self._saved, changed.id: changed}
        users = self._active(saved)
        now = self.now()
        if not any(u.admin and u.token_hashes(now) for u in users.values()):
            raise PeopleError("no admin could sign in after this; give another admin a token first")
        self._save(saved)
        self._saved, self._users = saved, users
        self._apply(users)

    def _checked(self, by: User) -> None:
        """The caller must be an admin still: another admin may have changed that since the request came in."""
        u = self._users.get(by.id)
        if u is None or not u.admin:
            raise PermissionError("admins only")

    def _found(self, person: str) -> tuple[User, Saved]:
        u = self._user(person, self._saved)
        if u is None:
            raise KeyError(person)
        return u, self._saved.get(person) or Saved(id=person)

    def _with_token(self, record: Saved, expires: str | None) -> tuple[Saved, str]:
        now = self.now()
        if expires is not None and parse_expiry(expires) <= now:
            raise ValueError("the token would already be expired")
        working = [t for t in record.tokens if t.expires is None or now < parse_expiry(t.expires)]
        if len(working) >= MAX_TOKENS:
            raise PeopleError(f"{record.id} already has {MAX_TOKENS} working tokens; revoke one first")
        token = new_token()
        spec = TokenSpec(sha256=hash_token(token), expires=expires)
        return record.model_copy(update={"tokens": [*working, spec]}), token

    def add(
        self, by: User, person: str, name: str, groups: list[str], admin: bool, expires: str | None = None
    ) -> tuple[str, str]:
        """Add a person with a first token. Returns the token, which is shown once and never kept, and its id."""
        with self._changing():
            self._checked(by)
            if self._user(person, self._saved) is not None:
                raise PeopleError(f"there is already a person with the id {person!r}")
            earlier = self._saved.get(person)  # of a user since taken out of the config: only what was revoked holds
            revoked = earlier.revoked if earlier else []
            new = Saved(id=person, added=True, name=name, groups=groups, admin=admin, revoked=revoked)
            record, token = self._with_token(new, expires)
            self._commit(record)
            token_id = hash_token(token)[:TOKEN_ID_CHARS]
            self._audit(
                "person_added",
                {"user": by.id, "person": person, "groups": record.groups, "admin": admin, "token": token_id},
            )
        return token, token_id

    def change(self, by: User, person: str, **changes: Any) -> None:
        """Change a person's name, groups, admin flag or disabled flag; a config user can only be disabled here."""
        with self._changing():
            self._checked(by)
            _, record = self._found(person)
            fixed = sorted(set(changes) - {"disabled"})
            if fixed and person in self.configured:
                raise PeopleError(f"{person} is set up in the config file: change {', '.join(fixed)} there")
            self._commit(record.model_copy(update=changes))
            self._audit("person_changed", {"user": by.id, "person": person, **changes})

    def issue_token(self, by: User, person: str, expires: str | None = None) -> tuple[str, str]:
        """Give a person one more token. Returns the token, which is shown once and never kept, and its id."""
        with self._changing():
            self._checked(by)
            record, token = self._with_token(self._found(person)[1], expires)
            self._commit(record)
            token_id = hash_token(token)[:TOKEN_ID_CHARS]
            self._audit("token_issued", {"user": by.id, "person": person, "token": token_id, "expires": expires})
        return token, token_id

    def revoke_token(self, by: User, person: str, token_id: str) -> None:
        """Stop a token from working, wherever it came from."""
        with self._changing():
            self._checked(by)
            u, record = self._found(person)
            gone = [h for h, _ in u.tokens() if h[:TOKEN_ID_CHARS] == token_id]
            if not gone:
                raise KeyError(token_id)
            config = self.configured.get(person)
            revoked = [h for h, _ in config.tokens() if h in gone] if config else []
            tokens = [t for t in record.tokens if t.sha256 not in gone]
            self._commit(record.model_copy(update={"tokens": tokens, "revoked": [*record.revoked, *revoked]}))
            self._audit("token_revoked", {"user": by.id, "person": person, "token": token_id})
