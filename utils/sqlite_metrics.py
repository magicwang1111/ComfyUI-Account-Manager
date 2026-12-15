"""Bounded, process-local measurements for explicit SQLite writer transactions."""
from collections import deque
import math
import sqlite3
import sys
import threading
import time

_lock = threading.Lock()
_stats = {}


def _record(operation, wait, hold, commit, error):
    with _lock:
        if operation not in _stats and len(_stats) >= 64:
            operation = "other"
        row = _stats.setdefault(operation, dict(samples=deque(maxlen=256), attempts=0, failures=0, rollbacks=0,
                                                last_success=None, last_error=None))
        row["attempts"] += 1
        if error == "rollback":
            row["rollbacks"] += 1
        elif error:
            row["failures"] += 1
            row["last_error"] = error
        else:
            row["last_success"] = time.time()
        row["samples"].append((wait, hold, commit))


def snapshot():
    with _lock:
        result = {name: dict(row, samples=list(row["samples"])) for name, row in _stats.items()}
    for row in result.values():
        samples = row.pop("samples")
        for index, phase in enumerate(("wait_ms", "hold_ms", "commit_ms")):
            values = sorted(round(s[index] * 1000, 3) for s in samples if s[index] is not None)
            if values:
                row[phase] = dict(n=len(values), p95=values[math.ceil(len(values) * .95) - 1],
                                  p99=values[math.ceil(len(values) * .99) - 1], maximum=values[-1])
    return result


class TimedConnection(sqlite3.Connection):
    _transaction = None

    def execute(self, sql, parameters=(), /):
        if sql == "BEGIN IMMEDIATE":
            caller = sys._getframe(1)
            operation = caller.f_globals["__name__"].split(".")[-1] + "." + caller.f_code.co_name
            start = time.monotonic()
            try:
                cursor = super().execute(sql, parameters)
            except sqlite3.Error as exc:
                _record(operation, time.monotonic() - start, None, None,
                        getattr(exc, "sqlite_errorname", type(exc).__name__))
                raise
            acquired = time.monotonic()
            self._transaction = (operation, acquired - start, acquired)
            self._error = None
            return cursor
        if self._transaction and sql in ("COMMIT", "ROLLBACK"):
            operation, wait, acquired = self._transaction
            end = time.monotonic()
            try:
                cursor = super().execute(sql, parameters)
            except sqlite3.Error as exc:
                self._error = getattr(exc, "sqlite_errorname", type(exc).__name__)
                if not self.in_transaction:
                    self._transaction = None
                    _record(operation, wait, end - acquired, None, self._error)
                raise
            self._transaction = None
            commit = time.monotonic() - end if sql == "COMMIT" else None
            _record(operation, wait, end - acquired, commit,
                    self._error or ("rollback" if sql == "ROLLBACK" else None))
            return cursor
        try:
            return super().execute(sql, parameters)
        except sqlite3.Error as exc:
            if self._transaction:
                self._error = getattr(exc, "sqlite_errorname", type(exc).__name__)
            raise
