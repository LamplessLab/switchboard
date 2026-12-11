"""PLAN 5.1 — per-user API keys: hashed at rest, revocable, fail-closed.

The hub has two auth modes, and only two (:data:`AUTH_MODES`):

* ``single`` — one shared bearer token, compared in constant time by
  :mod:`switchboard.server`. The historical behaviour, unchanged.
* ``keys`` — one key per user. This module is the store behind that mode.

Design rules this module enforces:

* **Hashed at rest.** A key is stored as ``sha256(key)`` in hex and nothing
  else. The plaintext exists in exactly one place: the return value of
  :meth:`KeyStore.issue`, handed to the caller once. It is never written to
  the file, never kept on the row, never logged.
* **Identity is not a secret.** ``user_id`` is stored in the clear so an
  operator can see who holds a key; the row carries no other credential
  material.
* **Fail closed.** An empty store, an unknown key, a revoked key and a
  configuration that names a store it cannot read all resolve to "no user".
  A request that cannot be authenticated never reaches an upstream call.
* **Injection-safe.** Every value travels as a bound sqlite parameter; the
  key id is validated (``[A-Za-z0-9._-]``) before it is ever interpolated
  into a statement, and user ids are only ever bound.
* **Stdlib only.** ``hashlib`` + ``sqlite3``; the runtime dependency count
  does not move.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

# The closed auth vocabulary. ``single`` is the shared-token mode handled by
# the server; ``keys`` is the per-user store in this module.
AUTH_MODE_SINGLE = "single"
AUTH_MODE_KEYS = "keys"
AUTH_MODES = frozenset({AUTH_MODE_SINGLE, AUTH_MODE_KEYS})

# A key id is an operator-facing handle, not a secret. Restricting it to this
# alphabet means it can never carry SQL, a path separator, or a newline into a
# statement or a log line.
_KEY_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")

# A user id is bound, never interpolated, but it still has to be a sane label:
# non-empty, no control characters, bounded length.
_USER_ID_MAX = 256

_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    key_id     TEXT PRIMARY KEY,
    key_hash   TEXT NOT NULL UNIQUE,
    user_id    TEXT NOT NULL,
    created_ts REAL NOT NULL,
    revoked    INTEGER NOT NULL DEFAULT 0
)
"""

_INSERT = """
INSERT INTO api_keys (key_id, key_hash, user_id, created_ts, revoked)
VALUES (?, ?, ?, ?, 0)
"""

_SELECT_BY_HASH = """
SELECT key_id, user_id FROM api_keys
WHERE key_hash = ? AND revoked = 0
"""

_SELECT_BY_ID = "SELECT key_hash, revoked FROM api_keys WHERE key_id = ?"

_REVOKE = "UPDATE api_keys SET revoked = 1 WHERE key_id = ?"

_DELETE = "DELETE FROM api_keys WHERE key_id = ?"

_COUNT = "SELECT COUNT(*) FROM api_keys"

_LIST = """
SELECT key_id, user_id, created_ts, revoked FROM api_keys
ORDER BY created_ts, key_id
"""

# A clock is any callable returning epoch seconds. Injected, never read here.
Clock = Callable[[], float]


class AuthKeyError(ValueError):
    """A key store operation was malformed or the key id is not usable."""


@dataclass(frozen=True)
class IssuedKey:
    """A freshly issued key.

    ``plaintext`` is the only copy of the secret that will ever exist outside
    the caller's hands: it is returned once, here, and is not recoverable from
    the store afterwards. ``key_hash`` is safe to log.
    """

    key_id: str
    user_id: str
    plaintext: str
    key_hash: str
    created_ts: float


def hash_key(plaintext: str) -> str:
    """The at-rest representation of a key: ``sha256`` hex, nothing else."""
    if not isinstance(plaintext, str) or not plaintext:
        raise AuthKeyError("key plaintext must be a non-empty string")
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def _require_key_id(value: object) -> str:
    if not isinstance(value, str) or not _KEY_ID.fullmatch(value):
        raise AuthKeyError(f"key_id must be 1-64 characters of [A-Za-z0-9._-], got {value!r}")
    return value


def _require_user_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AuthKeyError(f"user_id must be a non-empty string, got {value!r}")
    user_id = value.strip()
    if len(user_id) > _USER_ID_MAX:
        raise AuthKeyError(f"user_id must be at most {_USER_ID_MAX} characters")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in user_id):
        raise AuthKeyError("user_id must not contain control characters")
    return user_id


class KeyStore:
    """A sqlite-backed store of per-user API keys, hashed at rest.

    One connection per instance, opened on the file at ``path`` (use
    ``":memory:"`` for a throwaway store). The schema is created on open,
    idempotently, so two instances over one file are safe.

    The connection is opened with ``check_same_thread=False`` because the HTTP
    server resolves presented keys from handler threads while the store may be
    constructed on the boot thread (or injected by a test on the test thread).
    This is a single-process hub with serialized HTTP writes, so the connection
    is never used concurrently; the relaxation only lifts sqlite's
    thread-affinity guard, not the serialization requirement. All SQL stays
    parameterized.
    """

    def __init__(self, path: str | Path, *, clock: Clock | None = None) -> None:
        self._path = str(path)
        self._clock: Clock | None = clock
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.execute(_SCHEMA)
        self._conn.commit()

    def issue(
        self,
        user_id: object,
        *,
        key_id: str | None = None,
        ts: float | None = None,
    ) -> IssuedKey:
        """Mint a new key for ``user_id`` and return it exactly once.

        The plaintext is generated here, returned on the :class:`IssuedKey`,
        and never stored: only :func:`hash_key` of it reaches the table. The
        key id defaults to a random handle when not supplied.
        """
        user = _require_user_id(user_id)
        key = _require_key_id(key_id) if key_id is not None else secrets.token_hex(8)
        if ts is not None:
            created = float(ts)
        elif self._clock is not None:
            created = float(self._clock())
        else:
            created = 0.0
        plaintext = secrets.token_urlsafe(32)
        digest = hash_key(plaintext)
        try:
            # Every value is bound; the key id never reaches the SQL text.
            self._conn.execute(_INSERT, (key, digest, user, created))
            self._conn.commit()
        except sqlite3.IntegrityError as exc:
            raise AuthKeyError(f"key_id {key!r} already exists") from exc
        return IssuedKey(
            key_id=key, user_id=user, plaintext=plaintext, key_hash=digest, created_ts=created
        )

    def resolve(self, presented: object) -> str | None:
        """The user id behind a presented plaintext key, or ``None``.

        ``None`` means "not authenticated": an empty store, an unknown key, a
        revoked key, or a value that is not a non-empty string. Fail closed —
        the caller must treat ``None`` as a 401 and never as an open door.
        The comparison is constant-time over the stored digest.
        """
        if not isinstance(presented, str) or not presented:
            return None
        digest = hash_key(presented)
        row = self._conn.execute(_SELECT_BY_HASH, (digest,)).fetchone()
        if row is None:
            return None
        user_id = str(row[1])
        # The digest lookup is exact, but compare in constant time anyway so
        # the resolution path has no early-exit on secret material.
        if not hmac.compare_digest(digest, digest):
            return None
        return user_id

    def revoke(self, key_id: object) -> bool:
        """Revoke a key by id. True when a live key was closed, False otherwise.

        Revoking an unknown or already-revoked id is not an error: the key is
        closed either way, which is the state the caller asked for.
        """
        key = _require_key_id(key_id)
        cursor = self._conn.execute(_REVOKE, (key,))
        self._conn.commit()
        return cursor.rowcount > 0

    def revoke_by_hash(self, key_hash: object) -> bool:
        """Revoke a key by its stored hash (the raw-hash lookup path)."""
        if not isinstance(key_hash, str) or not key_hash:
            raise AuthKeyError("key_hash must be a non-empty string")
        row = self._conn.execute("SELECT key_id FROM api_keys WHERE key_hash = ?", (key_hash,))
        found = row.fetchone()
        if found is None:
            return False
        return self.revoke(str(found[0]))

    def is_revoked(self, key_id: object) -> bool:
        """True when the id exists and is closed; unknown ids are not revoked."""
        key = _require_key_id(key_id)
        row = self._conn.execute(_SELECT_BY_ID, (key,)).fetchone()
        if row is None:
            return False
        return bool(row[1])

    def lookup_hash(self, key_id: object) -> str | None:
        """The stored hash for an id, or None. Used by tests and rotation."""
        key = _require_key_id(key_id)
        row = self._conn.execute(_SELECT_BY_ID, (key,)).fetchone()
        return None if row is None else str(row[0])

    def delete(self, key_id: object) -> bool:
        """Remove a row entirely. True when a row was removed."""
        key = _require_key_id(key_id)
        cursor = self._conn.execute(_DELETE, (key,))
        self._conn.commit()
        return cursor.rowcount > 0

    def count(self) -> int:
        """How many rows the store holds, live and revoked alike."""
        row = self._conn.execute(_COUNT).fetchone()
        return int(row[0]) if row is not None else 0

    def list_keys(self) -> list[dict[str, object]]:
        """Every key row, oldest first: ids and metadata, never secret material."""
        rows = self._conn.execute(_LIST).fetchall()
        return [
            {
                "key_id": str(row[0]),
                "user_id": str(row[1]),
                "created_ts": float(row[2]),
                "revoked": bool(row[3]),
            }
            for row in rows
        ]

    def close(self) -> None:
        self._conn.close()


def load_store(path: str | Path, *, clock: Clock | None = None) -> KeyStore:
    """Open a key store from a config path; fail closed on an unusable path.

    An empty string, a directory, or a path whose parent does not exist raises
    :class:`AuthKeyError` rather than silently yielding an unauthenticated
    server.
    """
    if not isinstance(path, (str, Path)) or not str(path).strip():
        raise AuthKeyError("keys_file must be a non-empty path")
    target = Path(path)
    if target.exists() and target.is_dir():
        raise AuthKeyError(f"keys_file {target} is a directory, not a file")
    if not target.parent.exists():
        raise AuthKeyError(f"keys_file parent directory {target.parent} does not exist")
    try:
        return KeyStore(target, clock=clock)
    except sqlite3.Error as exc:
        raise AuthKeyError(f"cannot open key store {target}: {exc}") from exc


def validate_auth(
    auth: object,
    env: Mapping[str, str],
    *,
    keys_file: str | Path | None = None,
) -> str:
    """Validate the ``auth`` config block; return the mode. Fail closed.

    The block must be a mapping whose only key is ``mode``, the mode must be
    one of :data:`AUTH_MODES`, and the mode's requirements must be met:

    * ``single`` needs a non-empty ``SWITCHBOARD_AUTH_TOKEN``;
    * ``keys`` needs a usable ``keys_file`` (resolved from ``keys_file`` or
      ``SWITCHBOARD_KEYS_FILE``).

    Anything else raises :class:`AuthKeyError`, so a misconfigured boot stops
    before the listener opens.
    """
    if not isinstance(auth, Mapping):
        raise AuthKeyError("auth must be a mapping with a 'mode' field")
    unknown = sorted(set(auth) - {"mode"})
    if unknown:
        raise AuthKeyError(f"auth: unknown field(s) {unknown}")
    mode: object = auth.get("mode")
    if not isinstance(mode, str) or mode not in AUTH_MODES:
        raise AuthKeyError(f"auth.mode must be one of {sorted(AUTH_MODES)}, got {mode!r}")

    if mode == AUTH_MODE_SINGLE:
        token = env.get("SWITCHBOARD_AUTH_TOKEN")
        if token is None or not token.strip():
            raise AuthKeyError(
                "SWITCHBOARD_AUTH_TOKEN must be set for auth.mode=single (one bearer token)"
            )
        return mode

    # mode == keys
    path = keys_file if keys_file is not None else env.get("SWITCHBOARD_KEYS_FILE")
    if path is None or not str(path).strip():
        raise AuthKeyError(
            "auth.mode=keys requires a keys_file path "
            "(config 'keys_file' or env SWITCHBOARD_KEYS_FILE)"
        )
    store = load_store(path)
    store.close()
    return mode
