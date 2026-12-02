"""Persistent state for identity binding (F5).

The review found that every binding property — single-use nonces, server-issued
challenges, revocation — lived in the caller's memory. A caller that passed a fresh
set of consumed nonces could replay a challenge; a caller that constructed a
`Challenge` object could skip issuance entirely. This module is the store the service
replays against, in its own database. It is deliberately **not** part of the score
API: that service is read-only and GB.4 proves it refuses writes.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS challenges (
    nonce         TEXT PRIMARY KEY,
    evm_address   TEXT NOT NULL,
    nostr_pubkey  TEXT NOT NULL,
    issued_at     INTEGER NOT NULL,
    expires_at    INTEGER NOT NULL,
    consumed_at   INTEGER,
    -- Salted hash of the caller address that requested the challenge. Never returned
    -- and never stored raw; it exists so one client cannot hold challenges across an
    -- unbounded number of addresses (R1-F4).
    ip_hash       TEXT
);

CREATE TABLE IF NOT EXISTS bindings (
    evm_address   TEXT PRIMARY KEY,
    nostr_pubkey  TEXT NOT NULL,
    nonce         TEXT NOT NULL,
    evm_signature TEXT NOT NULL,
    nostr_signature TEXT NOT NULL,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL,
    revoked_at    INTEGER,
    revoked_by    TEXT,
    -- Monotonic per-binding counter carried in the signed rotation message. Bumped
    -- on rotate, revoke and re-create so a captured rotation signature cannot be
    -- replayed after the binding has moved on (N4).
    rotation_seq  INTEGER NOT NULL DEFAULT 0
);

-- Append-only: a binding's history is evidence, and evidence is never edited.
CREATE TABLE IF NOT EXISTS binding_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    evm_address TEXT NOT NULL,
    kind        TEXT NOT NULL,
    detail      TEXT NOT NULL,
    at          INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_binding_events_address
    ON binding_events (evm_address, at);

-- N5: the challenge table is written by an unauthenticated endpoint. These indexes
-- make the per-address cap and the expiry sweep cheap instead of full scans.
CREATE INDEX IF NOT EXISTS idx_challenges_address
    ON challenges (evm_address, consumed_at, expires_at);
CREATE INDEX IF NOT EXISTS idx_challenges_expiry
    ON challenges (expires_at);
"""


class BindingStore:
    """SQLite-backed challenge and binding state. Writable by design; separate file."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # The app runs sync endpoints on a threadpool and may be deployed with more
        # than one worker. WAL plus a busy timeout stops a concurrent writer from
        # turning a short lock into `database is locked` (N5).
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        # FastAPI runs sync endpoints on a threadpool, so two requests can reach the
        # connection at once. One lock is enough at this scale and makes every
        # read-modify-write below atomic with respect to the others.
        self._lock = threading.RLock()
        with self._lock, self.conn:
            self.conn.executescript(SCHEMA)
            # A database created before N4 has no rotation_seq column. CREATE TABLE
            # IF NOT EXISTS does not add it, so migrate in place; existing rows start
            # at 0 and every subsequent rotation requires that sequence.
            columns = {
                row["name"] for row in self.conn.execute("PRAGMA table_info(bindings)")
            }
            if "rotation_seq" not in columns:
                self.conn.execute(
                    "ALTER TABLE bindings ADD COLUMN rotation_seq INTEGER NOT NULL DEFAULT 0"
                )
            # A database created before R1-F4 has no ip_hash column. The index is
            # created after this migration, not in SCHEMA: an old table would make
            # `CREATE INDEX ... (ip_hash)` fail before the column exists.
            challenge_columns = {
                row["name"] for row in self.conn.execute("PRAGMA table_info(challenges)")
            }
            if "ip_hash" not in challenge_columns:
                self.conn.execute("ALTER TABLE challenges ADD COLUMN ip_hash TEXT")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_challenges_ip "
                "ON challenges (ip_hash, consumed_at, expires_at)"
            )
        self.conn.commit()

    # --- challenges -------------------------------------------------------- #

    def save_challenge(
        self,
        *,
        nonce: str,
        evm_address: str,
        nostr_pubkey: str,
        issued_at: int,
        expires_at: int,
        max_pending: int,
        now: int,
        ip_hash: str | None = None,
        max_pending_per_ip: int = 0,
    ) -> bool:
        """Store a challenge under the address and caller caps (N5, R1-F4).

        One client used to be able to deny a victim every challenge slot by filling
        the victim's five pending rows. The address cap now **evicts the oldest**
        pending row instead of refusing, so the owner can always obtain a challenge.
        The per-IP cap **refuses** the request that would exceed it: otherwise one
        client could hold challenges across an unbounded number of addresses.

        The counts, the eviction and the insert happen under one lock and in one
        transaction, so two racing requests cannot both pass a cap. Returns False
        only when the caller's per-IP cap is reached.
        """
        with self._lock, self.conn:
            if ip_hash is not None and max_pending_per_ip > 0:
                pending_ip = self.conn.execute(
                    "SELECT COUNT(*) FROM challenges "
                    "WHERE ip_hash = ? AND consumed_at IS NULL AND expires_at >= ?",
                    (ip_hash, now),
                ).fetchone()[0]
                if int(pending_ip) >= max_pending_per_ip:
                    return False

            pending = self.conn.execute(
                "SELECT COUNT(*) FROM challenges "
                "WHERE evm_address = ? AND consumed_at IS NULL AND expires_at >= ?",
                (evm_address, now),
            ).fetchone()[0]
            if int(pending) >= max_pending:
                self.conn.execute(
                    "DELETE FROM challenges WHERE nonce = ("
                    "SELECT nonce FROM challenges "
                    "WHERE evm_address = ? AND consumed_at IS NULL AND expires_at >= ? "
                    "ORDER BY issued_at, nonce LIMIT 1)",
                    (evm_address, now),
                )

            self.conn.execute(
                "INSERT INTO challenges "
                "(nonce, evm_address, nostr_pubkey, issued_at, expires_at, ip_hash) "
                "VALUES (?,?,?,?,?,?)",
                (nonce, evm_address, nostr_pubkey, issued_at, expires_at, ip_hash),
            )
        return True

    def prune_challenges(self, now: int) -> int:
        """Delete old challenges. Returns the number of rows removed.

        Expired rows are kept for an hour (a caller may still present one and deserves
        the `challenge_expired` reason), consumed rows for a day for audit. Both
        windows bound the table: 20,000 abandoned challenges used to accumulate
        forever (N5).
        """
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "DELETE FROM challenges "
                "WHERE expires_at < ? OR (consumed_at IS NOT NULL AND consumed_at < ?)",
                (now - 3_600, now - 86_400),
            )
        return cursor.rowcount

    def load_challenge(self, nonce: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT nonce, evm_address, nostr_pubkey, issued_at, expires_at, consumed_at "
                "FROM challenges WHERE nonce = ?",
                (nonce,),
            ).fetchone()
        return dict(row) if row else None

    def consume_challenge(self, nonce: str, now: int) -> bool:
        """Mark a challenge used. Returns False if it was already used.

        A conditional UPDATE rather than read-then-write: two requests racing on the
        same nonce cannot both observe it unused.
        """
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "UPDATE challenges SET consumed_at = ? WHERE nonce = ? AND consumed_at IS NULL",
                (now, nonce),
            )
        return cursor.rowcount == 1

    # --- bindings ---------------------------------------------------------- #

    def get_binding(self, evm_address: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM bindings WHERE evm_address = ?", (evm_address,)
            ).fetchone()
        return dict(row) if row else None

    def save_binding(
        self,
        *,
        evm_address: str,
        nostr_pubkey: str,
        nonce: str,
        evm_signature: str,
        nostr_signature: str,
        created_at: int,
    ) -> dict[str, Any]:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO bindings (evm_address, nostr_pubkey, nonce, evm_signature, "
                "nostr_signature, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (
                    evm_address,
                    nostr_pubkey,
                    nonce,
                    evm_signature,
                    nostr_signature,
                    created_at,
                    created_at,
                ),
            )
        return self.get_binding(evm_address) or {}

    def replace_binding(
        self,
        *,
        evm_address: str,
        nostr_pubkey: str,
        nonce: str,
        evm_signature: str,
        nostr_signature: str,
        created_at: int,
    ) -> bool:
        """Re-establish a revoked binding. Clears the revocation; history stays in events."""
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "UPDATE bindings SET nostr_pubkey = ?, nonce = ?, evm_signature = ?, "
                "nostr_signature = ?, created_at = ?, updated_at = ?, "
                "revoked_at = NULL, revoked_by = NULL, "
                "rotation_seq = rotation_seq + 1 WHERE evm_address = ?",
                (
                    nostr_pubkey,
                    nonce,
                    evm_signature,
                    nostr_signature,
                    created_at,
                    created_at,
                    evm_address,
                ),
            )
        return cursor.rowcount == 1

    def revoke_binding(self, evm_address: str, *, by: str, now: int) -> bool:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "UPDATE bindings SET revoked_at = ?, revoked_by = ?, updated_at = ?, "
                "rotation_seq = rotation_seq + 1 "
                "WHERE evm_address = ? AND revoked_at IS NULL",
                (now, by, now, evm_address),
            )
        return cursor.rowcount == 1

    def rotate_binding(
        self, evm_address: str, *, new_nostr_pubkey: str, now: int, expected_seq: int
    ) -> bool:
        """Rotate only if the stored sequence still matches the signed one.

        The conditional UPDATE is what makes replay impossible even under a race:
        two signatures over the same sequence cannot both win, and a signature over
        an older sequence cannot win after any rotate/revoke/re-create.
        """
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "UPDATE bindings SET nostr_pubkey = ?, updated_at = ?, "
                "rotation_seq = rotation_seq + 1 "
                "WHERE evm_address = ? AND revoked_at IS NULL AND rotation_seq = ?",
                (new_nostr_pubkey, now, evm_address, expected_seq),
            )
        return cursor.rowcount == 1

    # --- audit ------------------------------------------------------------- #

    def add_event(self, evm_address: str, kind: str, detail: Any, at: int) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO binding_events (evm_address, kind, detail, at) VALUES (?,?,?,?)",
                (evm_address, kind, json.dumps(detail, sort_keys=True), at),
            )

    def events(self, evm_address: str, *, limit: int = 100) -> list[dict[str, Any]]:
        """The newest `limit` events, oldest first.

        The history was returned in full and unbounded, so an address with a long
        lifecycle made every GET arbitrarily large (N5). `limit` is clamped by the
        caller's schema; append-only evidence remains in the table.
        """
        with self._lock:
            rows = self.conn.execute(
                "SELECT kind, detail, at FROM binding_events WHERE evm_address = ? "
                "ORDER BY id DESC LIMIT ?",
                (evm_address, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def close(self) -> None:
        with self._lock:
            self.conn.close()
