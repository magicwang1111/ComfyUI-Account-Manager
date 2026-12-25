"""Bounded, process-local measurements for explicit SQLite writer transactions."""
from collections import deque
import logging
import math
import os
import sqlite3
import sys
import threading
import time

_lock = threading.Lock()
_stats = {}
_active = {}
_port = None
SLOW_SECONDS = 1.0
_log = logging.getLogger(__name__)


def set_port(port):
    global _port
    _port = int(port)


def _track(db, operation, phase, start, wait=None):
    with _lock:
        _active[id(db)] = (operation, phase, start, wait)


def active_writers():
    with _lock:
        now = time.monotonic()
        rows = list(_active.values())
    return [dict(operation=op, phase=phase, elapsed_ms=int((now - start)*1000),
                 wait_ms=None if wait is None else int(wait * 1000))
            for op, phase, start, wait in rows if now - start >= SLOW_SECONDS][:32]


def _finish(db, operation, wait, hold, commit, error, *, statement=False):
    with _lock:
        _active.pop(id(db), None)
    duration = sum(value or 0 for value in (wait, hold, commit))
    if not statement:
        _record(operation, wait, hold, commit, error)
    if duration >= SLOW_SECONDS:
        _log.warning("SQLite slow writer pid=%s port=%s operation=%s phase=%s elapsed_ms=%d "
                     "wait_ms=%s hold_ms=%s commit_ms=%s result=%s",
                     os.getpid(), _port, operation, 'statement' if statement else 'transaction',
                     int(duration * 1000), *[int(v * 1000) if v is not None and not statement else None
                                          for v in (wait, hold, commit)], error or 'ok')


def _record(operation, wait, hold, commit, error):
    with _lock:
        if operation not in _stats and len(_stats) >= 64:
            operation = "other"
        row = _stats.setdefault(operation, dict(samples=deque(maxlen=256), buckets=deque(maxlen=300), attempts=0, failures=0, rollbacks=0,
                                                busy=0, retried_ok=0, exhausted=0,
                                                last_success=None, last_error=None))
        row["attempts"] += 1
        second = int(time.monotonic())
        if not row['buckets'] or row['buckets'][-1][0] != second:
            row['buckets'].append([second, 0, 0])
        row['buckets'][-1][1] += 1
        if error and error.startswith(('SQLITE_BUSY', 'SQLITE_LOCKED')):
            row['busy'] += 1
            row['buckets'][-1][2] += 1
        if error == "rollback":
            row["rollbacks"] += 1
        elif error:
            row["failures"] += 1
            row["last_error"] = error
        else:
            row["last_success"] = time.time()
        row["samples"].append((wait, hold, commit))


def heartbeat_outcome(retried, exhausted):
    with _lock:
        row = _stats.get('scheduler_store.heartbeat')
        if row:
            row['retried_ok'] += int(retried and not exhausted)
            row['exhausted'] += int(exhausted)


def snapshot():
    with _lock:
        now = int(time.monotonic())
        result = {name: dict(row, samples=list(row["samples"]), buckets=[tuple(b) for b in row['buckets']])
                  for name, row in _stats.items()}
    for row in result.values():
        buckets = row.pop('buckets')
        for window in (60, 300):
            recent = [b for b in buckets if now-window < b[0] <= now]
            row[f'count{window}'] = sum(b[1] for b in recent)
            row[f'busy{window}'] = sum(b[2] for b in recent)
        samples = row.pop("samples")
        # Include commit latency in writer occupancy, but exclude acquisition waits.
        samples = [(w, h, c, None if h is None else h + (c or 0)) for w, h, c in samples]
        for index, phase in enumerate(("wait_ms", "hold_ms", "commit_ms", "writer_ms")):
            values = sorted(round(s[index] * 1000, 3) for s in samples if s[index] is not None)
            if values:
                row[phase] = dict(n=len(values), p50=values[(len(values)-1)//2], p95=values[math.ceil(len(values) * .95) - 1],
                                  p99=values[math.ceil(len(values) * .99) - 1], maximum=values[-1])
    return result


class TimedConnection(sqlite3.Connection):
    _transaction = None

    def execute(self, sql, parameters=(), /):
        if sql == "BEGIN IMMEDIATE":
            caller = sys._getframe(1)
            operation = caller.f_globals["__name__"].split(".")[-1] + "." + caller.f_code.co_name
            operation = getattr(self, 'metric_name', None) or operation
            if operation == 'scheduler_store._begin_heartbeat':
                operation = 'scheduler_store.heartbeat'
            start = time.monotonic()
            _track(self, operation, "waiting", start)
            try:
                cursor = super().execute(sql, parameters)
            except sqlite3.Error as exc:
                _finish(self, operation, time.monotonic() - start, None, None,
                        getattr(exc, "sqlite_errorname", type(exc).__name__))
                raise
            acquired = time.monotonic()
            _track(self, operation, "holding", acquired, acquired - start)
            self._transaction = (operation, acquired - start, acquired)
            self._error = None
            return cursor
        if self._transaction and sql in ("COMMIT", "ROLLBACK"):
            operation, wait, acquired = self._transaction
            end = time.monotonic()
            _track(self, operation, 'committing' if sql == 'COMMIT' else 'rolling_back', end, wait)
            try:
                cursor = super().execute(sql, parameters)
            except sqlite3.Error as exc:
                self._error = getattr(exc, "sqlite_errorname", type(exc).__name__)
                if self.in_transaction:
                    _track(self, operation, 'holding', acquired, wait)
                else:
                    self._transaction = None
                    _finish(self, operation, wait, end - acquired, None, self._error)
                raise
            self._transaction = None
            commit = time.monotonic() - end if sql == "COMMIT" else None
            _finish(self, operation, wait, end - acquired, commit,
                    self._error or ("rollback" if sql == "ROLLBACK" else None))
            return cursor
        # Autocommit DML combines waiting and execution. Do not label it a proven lock holder.
        if not self.in_transaction and sql.lstrip()[:7].upper().startswith(('UPDATE', 'INSERT', 'DELETE', 'REPLACE')):
            caller = sys._getframe(1)
            operation = caller.f_globals["__name__"].split(".")[-1] + "." + caller.f_code.co_name
            start = time.monotonic()
            _track(self, operation, "statement", start)
            error = None
            try:
                return super().execute(sql, parameters)
            except sqlite3.Error as exc:
                error = getattr(exc, 'sqlite_errorname', type(exc).__name__)
                raise
            finally:
                _finish(self, operation, None, None, time.monotonic() - start, error, statement=True)
        try:
            return super().execute(sql, parameters)
        except sqlite3.Error as exc:
            if self._transaction:
                self._error = getattr(exc, "sqlite_errorname", type(exc).__name__)
            raise

    def _end(self, action, rollback, *args):
        # sqlite3 context managers commit in C, bypassing execute('COMMIT').
        if not self._transaction:
            return action(*args)
        operation, wait, acquired = self._transaction
        end = time.monotonic()
        _track(self, operation, 'rolling_back' if rollback else 'committing', end, wait)
        try:
            return action(*args)
        except sqlite3.Error as exc:
            self._error = getattr(exc, 'sqlite_errorname', type(exc).__name__)
            raise
        finally:
            if self._transaction and not self.in_transaction:
                self._transaction = None
                _finish(self, operation, wait, end-acquired, None if rollback else time.monotonic()-end,
                        self._error or ('rollback' if rollback else None))

    def commit(self):
        return self._end(super().commit, False)

    def rollback(self):
        return self._end(super().rollback, True)

    def __exit__(self, kind, value, tb):
        return self._end(super().__exit__, kind is not None, kind, value, tb)

    def close(self):
        try:
            super().close()
        finally:
            if self._transaction:
                operation, wait, acquired = self._transaction
                self._transaction = None
                _finish(self, operation, wait, time.monotonic() - acquired, None, self._error or "rollback")
