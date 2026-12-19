"""Durable record of whether a prompt's checkpoint manifest was ever published.

``manifest.json`` on disk says what can be restored. Its absence is ambiguous:
the prompt may never have written one (every upstream node was answered from
the in-process cache), or one was written and later lost. The first case can
safely re-run upstream nodes; the second cannot, because the upstream may have
uploaded files, created assets or produced random output that a re-run would
repeat or change. This table removes the ambiguity: it is written right after
the manifest is published and survives the checkpoint directory.
"""

import logging
import os
import sqlite3
import time
from contextlib import closing
from typing import Optional

NEVER_PUBLISHED = "never_published"
PUBLISHED = "published"
LOST = "lost"

# Upstream node types whose re-execution repeats an external side effect.
# Matched as substrings of class_type; configurable per deployment.
DEFAULT_SIDE_EFFECT_PATTERNS = (
    "Element Create",
    "Voice Create",
    "Create Asset Group",
    "Upload Asset",
)


class CheckpointRegistry:
    def __init__(self, database: str, busy_timeout_ms: int = 15000):
        self.database = os.fspath(database)
        self.busy_timeout_ms = max(1000, int(busy_timeout_ms))
        os.makedirs(os.path.dirname(os.path.abspath(self.database)), exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduler_checkpoint_manifests (
                    prompt_id TEXT PRIMARY KEY,
                    publish_count INTEGER NOT NULL DEFAULT 0,
                    node_count INTEGER NOT NULL DEFAULT 0,
                    first_published_at REAL,
                    last_published_at REAL,
                    run_round INTEGER NOT NULL DEFAULT 0,
                    lost_at REAL,
                    lost_reason TEXT,
                    updated_at REAL NOT NULL
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        factory = sqlite3.Connection
        if __package__ and os.getenv("AM_SQLITE_METRICS", "1") == "1":
            from .sqlite_metrics import TimedConnection
            factory = TimedConnection
        connection = sqlite3.connect(self.database, timeout=self.busy_timeout_ms / 1000, factory=factory, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        return connection

    def _update(self, prompt_id: str, assignments: str, params: tuple = ()) -> None:
        """Create the row if needed and apply ``assignments`` in one transaction."""
        with closing(self._connect()) as connection:
            # Only lock acquisition is replayable. Never repeat a counter update or commit.
            for attempt in range(3):
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as error:
                    if (getattr(error, "sqlite_errorcode", 0) & 255) != sqlite3.SQLITE_BUSY or attempt == 2:
                        raise
                    logging.getLogger(__name__).warning(
                        "Checkpoint registry waiting for SQLite writer, retry %d/2", attempt + 1
                    )
                    time.sleep(0.1)
            try:
                now = time.time()
                connection.execute(
                    "INSERT OR IGNORE INTO scheduler_checkpoint_manifests (prompt_id, updated_at) VALUES (?, ?)",
                    (prompt_id, now),
                )
                connection.execute(
                    f"UPDATE scheduler_checkpoint_manifests SET {assignments}, updated_at = ? WHERE prompt_id = ?",
                    params + (now, prompt_id),
                )
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def published(self, prompt_id: str, node_count: int) -> None:
        """Called after manifest.json was atomically replaced."""
        now = time.time()
        self._update(
            prompt_id,
            "publish_count = publish_count + 1, node_count = ?, last_published_at = ?, "
            "first_published_at = COALESCE(first_published_at, ?)",
            (int(node_count), now, now),
        )

    def begin_run(self, prompt_id: str) -> int:
        """Count one more execution round of this prompt and return its number."""
        self._update(prompt_id, "run_round = run_round + 1")
        return int(self.get(prompt_id)["run_round"])

    def mark_lost(self, prompt_id: str, reason: str) -> None:
        self._update(prompt_id, "lost_at = ?, lost_reason = ?", (time.time(), reason))

    def get(self, prompt_id: str) -> Optional[dict]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM scheduler_checkpoint_manifests WHERE prompt_id = ?", (prompt_id,)
            ).fetchone()
        return dict(row) if row else None

    def classify(self, prompt_id: str, manifest_exists: bool) -> str:
        if manifest_exists:
            return PUBLISHED
        row = self.get(prompt_id)
        if row and int(row["publish_count"] or 0) > 0:
            return LOST
        return NEVER_PUBLISHED


def upstream_side_effects(prompt: dict, targets, patterns=DEFAULT_SIDE_EFFECT_PATTERNS) -> list:
    """Node ids and types upstream of ``targets`` that would repeat a side effect.

    Walks input links (``[node_id, slot]``) backwards from the target nodes.
    """
    patterns = tuple(p for p in (patterns or ()) if p)
    if not patterns:
        return []
    seen, stack, found = set(), [str(t) for t in targets], []
    while stack:
        node_id = stack.pop()
        node = prompt.get(node_id)
        if not isinstance(node, dict):
            continue
        for value in (node.get("inputs") or {}).values():
            if isinstance(value, (list, tuple)) and len(value) == 2 and isinstance(value[0], (str, int)):
                parent = str(value[0])
                if parent in seen:
                    continue
                seen.add(parent)
                stack.append(parent)
                class_type = str((prompt.get(parent) or {}).get("class_type") or "")
                if any(pattern in class_type for pattern in patterns):
                    found.append((parent, class_type))
    return sorted(found)
