import json
import os
import sqlite3
import sys
import time
from contextlib import closing, contextmanager


def _repair_recovery_fields(item: dict) -> None:
    # Earlier recovery records omitted fields required by the frontend Jobs schema.
    if not item.get("api_recovery"):
        return
    for event, data in (item.get("status") or {}).get("messages", []):
        if event == "execution_start" and data.get("timestamp") is not None:
            if item["prompt"][3].get("create_time") is None:
                item["prompt"][3]["create_time"] = data["timestamp"]
        if event == "execution_error" and data.get("node_type") == "APIRecovery":
            data.setdefault("traceback", [])
            data.setdefault("current_inputs", {})
            data.setdefault("current_outputs", [])


class HistoryStore:
    """Persist completed ComfyUI history entries in a small SQLite database."""

    _result_wait_ms = 45000

    def __init__(self, database: str):
        self.database = os.fspath(database)
        parent = os.path.dirname(os.path.abspath(self.database))
        os.makedirs(parent, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        factory = sqlite3.Connection
        if __package__ and os.getenv('AM_SQLITE_METRICS', '1') == '1':
            from .sqlite_metrics import TimedConnection
            factory = TimedConnection
        connection = sqlite3.connect(self.database, timeout=15, factory=factory)
        connection.execute("PRAGMA busy_timeout=15000")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            with connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS history (
                        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                        prompt_id TEXT NOT NULL UNIQUE,
                        owner_id TEXT NOT NULL,
                        data TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS history_owner_id ON history(owner_id)"
                )

                connection.execute("""
                    CREATE TABLE IF NOT EXISTS pending_history (
                        claim_id TEXT PRIMARY KEY,
                        prompt_id TEXT NOT NULL,
                        owner_id TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        data TEXT NOT NULL
                    )
                """)

                connection.execute("CREATE INDEX IF NOT EXISTS pending_history_prompt ON pending_history(prompt_id)")

    @contextmanager
    def _result_writer(self):
        # SQLite's busy handler retries only lock acquisition. Never replay the
        # callback, SQL mutations or an uncertain COMMIT. Keep other waits at 15s.
        with closing(self._connect()) as db, db:
            db.execute(f"PRAGMA busy_timeout={self._result_wait_ms}")
            if hasattr(db, '_transaction'):
                db.metric_name = 'history_store.' + sys._getframe(2).f_code.co_name
            db.execute("BEGIN IMMEDIATE")
            db.execute("PRAGMA busy_timeout=15000")
            yield db

    def stage(self, claim_id, prompt_id, item):
        """Keep a private recovery copy until publication is acknowledged."""
        data = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
        with self._result_writer() as db:
            db.execute("INSERT INTO pending_history VALUES (?,?,?,?,?)",
                       (claim_id, prompt_id, item.get("user_id") or "", time.time(), data))

    def acknowledge(self, claim_id, prompt_id, owner_id):
        with self._result_writer() as db:
            return db.execute(
                "DELETE FROM pending_history WHERE claim_id=? AND prompt_id=? AND owner_id=?",
                (claim_id, prompt_id, owner_id or ""),
            ).rowcount == 1

    def load(self, max_items: int) -> dict:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT prompt_id, owner_id, data
                FROM history
                ORDER BY sequence DESC
                LIMIT ?
                """,
                (max_items,),
            ).fetchall()

        history = {}
        for prompt_id, owner_id, data in reversed(rows):
            item = json.loads(data)
            if not isinstance(item, dict):
                continue
            _repair_recovery_fields(item)
            item["user_id"] = owner_id
            history[prompt_id] = item
        return history

    def query(
        self,
        max_items: int = None,
        offset: int = -1,
        owner_id: str = None,
        prompt_id: str = None,
        for_jobs: bool = False,
    ) -> dict:
        """Read current history directly from SQLite for all instances."""
        conditions = []
        params = []
        if owner_id is not None:
            conditions.append("owner_id = ?")
            params.append(owner_id)
        if prompt_id is not None:
            conditions.append("prompt_id = ?")
            params.append(prompt_id)

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        data_column = "data"
        if for_jobs:
            data_column = """json_set(
                data,
                '$.prompt[2]', json('{}'),
                '$.prompt[3]', json_object(
                    'create_time', json_extract(data, '$.prompt[3].create_time'),
                    'extra_pnginfo', json_object('workflow', json_object(
                        'id', json_extract(data, '$.prompt[3].extra_pnginfo.workflow.id')
                    ))
                ),
                '$.status.messages', json((
                    SELECT json_group_array(json(json_remove(
                        value, '$[1].current_inputs', '$[1].current_outputs'
                    )))
                    FROM json_each(data, '$.status.messages')
                ))
            )"""
        # Walk the primary key (or owner index) backwards for a single snapshot
        # of the latest page. Preserve ascending order for callers.
        latest = int(offset) < 0 and max_items is not None
        if latest and int(max_items) <= 0:
            return {}
        normalized_offset = max(0, int(offset))
        with closing(self._connect()) as connection:
            sql = f"""
                SELECT prompt_id, owner_id, {data_column}
                FROM history
                {where}
                ORDER BY sequence {"DESC" if latest else "ASC"}
            """
            query_params = list(params)
            if max_items is not None:
                sql += " LIMIT ? OFFSET ?"
                query_params.extend((int(max_items), normalized_offset))
            elif normalized_offset:
                sql += " LIMIT -1 OFFSET ?"
                query_params.append(normalized_offset)
            rows = connection.execute(sql, tuple(query_params)).fetchall()

        if latest:
            rows.reverse()
        result = {}
        for current_prompt_id, current_owner_id, data in rows:
            item = json.loads(data)
            if isinstance(item, dict):
                _repair_recovery_fields(item)
                item["user_id"] = current_owner_id
                result[current_prompt_id] = item
        return result

    def save(self, prompt_id: str, item: dict, max_items: int) -> None:
        owner_id = item.get("user_id") or ""
        data = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
        with self._result_writer() as connection:
            if (item.get('status') or {}).get('status_str') == 'error':
                # Recovery may have committed between scheduler.complete and this callback.
                previous = connection.execute('SELECT data FROM history WHERE prompt_id=? AND owner_id=?',
                                              (prompt_id, owner_id)).fetchone()
                old = json.loads(previous[0]) if previous else {}
                if old.get('api_recovery'):
                    item['api_recovery'] = old['api_recovery']
                    for key in old['api_recovery']:
                        name = 'api_recovery_' + key
                        item.setdefault('outputs', {})[name] = old['outputs'][name]
                    data = json.dumps(item, ensure_ascii=False, separators=(',', ':'))
            connection.execute(
                """
                INSERT INTO history (prompt_id, owner_id, data)
                VALUES (?, ?, ?)
                ON CONFLICT(prompt_id) DO UPDATE SET
                    owner_id = excluded.owner_id,
                    data = excluded.data
                """,
                (prompt_id, owner_id, data),
            )
            connection.execute(
                """
                DELETE FROM history
                WHERE sequence IN (
                    SELECT sequence
                    FROM history
                    ORDER BY sequence DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (max_items,),
            )

    def delete(self, prompt_id: str) -> None:
        with closing(self._connect()) as connection:
            with connection:
                connection.execute("DELETE FROM history WHERE prompt_id = ?", (prompt_id,))

    def merge_api_recovery(self, task: dict, state: str, message: str, videos: list) -> bool:
        """Add recovered output without claiming that downstream nodes completed."""
        with closing(self._connect()) as connection:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute(
                    "SELECT owner_id,data FROM history WHERE prompt_id=?", (task["prompt_id"],)
                ).fetchone()
                if not existing and task.get('claim_id') and task.get('job_status') in ('cancelled', 'failed'):
                    # Only the accepted terminal claim may supply not-yet-published outputs.
                    existing = connection.execute(
                        'SELECT owner_id,data FROM pending_history WHERE claim_id=? AND prompt_id=?',
                        (task['claim_id'], task['prompt_id']),
                    ).fetchone()
                if existing and existing[0] != task["owner_id"]:
                    raise ValueError("Recovery history owner mismatch")
                item = json.loads(existing[1]) if existing else {
                    "prompt": json.loads(task["payload"])[:5], "outputs": {},
                    "user_id": task["owner_id"],
                    "status": {"status_str": "error", "completed": False, "messages": [
                        ["execution_start", {"timestamp": int(task["submitted_at"] * 1000)}],
                        ["execution_error", {"node_id": task["node_id"], "node_type": "APIRecovery",
                         "exception_type": "WorkerInterrupted", "exception_message": "服务器中断，工作流未完整执行。",
                         "traceback": [], "current_inputs": {}, "current_outputs": [],
                         "timestamp": int(time.time() * 1000)}],
                    ]},
                }
                if not existing and task.get('job_status') == 'cancelled':
                    item['status']['messages'][-1] = ['execution_interrupted', {
                        'prompt_id': task['prompt_id'], 'node_id': task['node_id'],
                        'timestamp': int((task.get('finished_at') or time.time()) * 1000),
                    }]
                if (item.get("status") or {}).get("status_str") == "success":
                    return False
                item.setdefault("api_recovery", {})[task["id"]] = {
                    "provider": task["provider"], "task_id": task["task_id"],
                    "node_id": task["node_id"], "state": state, "message": message,
                }
                output = {"text": [message]}
                if videos:
                    output["video"] = videos
                item.setdefault("outputs", {})["api_recovery_" + task["id"]] = output
                _repair_recovery_fields(item)
                connection.execute("""
                    INSERT INTO history(prompt_id,owner_id,data) VALUES(?,?,?)
                    ON CONFLICT(prompt_id) DO UPDATE SET data=excluded.data
                """, (task["prompt_id"], task["owner_id"], json.dumps(item, ensure_ascii=False)))
        return True

    def delete_owner(self, owner_id: str) -> None:
        with closing(self._connect()) as connection:
            with connection:
                connection.execute("DELETE FROM history WHERE owner_id = ?", (owner_id,))

    def clear(self) -> None:
        with closing(self._connect()) as connection:
            with connection:
                connection.execute("DELETE FROM history")
