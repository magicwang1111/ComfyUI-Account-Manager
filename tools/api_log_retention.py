"""Archive and prune old scheduler_api_logs rows (P1-C).

Only diagnostic rows in ``scheduler_api_logs`` are touched. Jobs, cloud
calls, provider task ids (``scheduler_cloud_calls``, ``scheduler_api_recovery``),
history and output files live in other tables and are never written.

Retention:
- a successful request (status 2xx, no error) is kept 30 days;
- an error or a non-2xx answer is kept 90 days;
- rows of a prompt that is still active or may still need its logs are kept
  regardless of age: queued, running, waiting or worker_lost jobs; prompts
  with an unsettled or unknown cloud call; pending API recovery; delivery
  retry still possible.

Steps, each its own command so nothing is deleted by accident:

    plan     read-only; writes plan.json with candidate sequences and sizes
    archive  writes gzip JSONL chunks and manifest.json, verifies them locally
    upload   uploads chunks + manifest to OSS, verifies each object's MD5,
             downloads sampled chunks back and restores them into a scratch
             database to prove they can be restored
    delete   refuses unless the manifest was verified locally and remotely;
             deletes only archived sequences, in short batches, re-checking
             protection for every batch; resumable
    restore  inserts archived rows back into a database (INSERT OR IGNORE)

No VACUUM is run: freed pages go to the free list and are reused by new rows,
so the file stops growing instead of shrinking.
"""

import argparse
import base64
import gzip
import hashlib
import json
import os
import random
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

DAY = 86400
NORMAL_DAYS = 30
DIAGNOSTIC_DAYS = 90
CHUNK_ROWS = 2000

SIZE_EXPR = ("COALESCE(LENGTH(request_body),0)+COALESCE(LENGTH(response_body),0)"
             "+LENGTH(request_headers)+LENGTH(response_headers)+LENGTH(url)+COALESCE(LENGTH(error),0)")

PROTECTION_QUERIES = (
    "SELECT prompt_id FROM scheduler_jobs WHERE status IN ('queued','running','waiting','worker_lost')",
    "SELECT DISTINCT prompt_id FROM scheduler_cloud_calls WHERE state NOT IN ('succeeded','failed','cancelled')",
    "SELECT DISTINCT prompt_id FROM scheduler_api_recovery WHERE state='pending'",
    "SELECT prompt_id FROM scheduler_delivery_retries WHERE state IN ('retryable','requeued')",
)


def connect(path, readonly=True):
    if readonly:
        db = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True, timeout=30)
    else:
        db = sqlite3.connect(path, timeout=30, isolation_level=None)
        db.execute("PRAGMA busy_timeout=15000")
    db.row_factory = sqlite3.Row
    return db


def protected_prompts(db):
    prompts = set()
    for query in PROTECTION_QUERIES:
        try:
            prompts.update(row[0] for row in db.execute(query))
        except sqlite3.OperationalError as error:
            if not str(error).startswith('no such table:'):
                raise
    return prompts


def is_normal(method, status, has_error):
    """A successful request; anything else is an error kept for diagnosis."""
    return not has_error and status is not None and 200 <= status < 300


# -- plan ----------------------------------------------------------------------

def plan(database, now=None, normal_days=NORMAL_DAYS, diagnostic_days=DIAGNOSTIC_DAYS,
         *, after_sequence=0, scan_rows=None):
    if after_sequence < 0 or (scan_rows is not None and scan_rows < 1):
        raise ValueError('Invalid archive scan window')
    last_sequence = after_sequence
    now = time.time() if now is None else now
    normal_cutoff = now - normal_days * DAY
    diagnostic_cutoff = now - diagnostic_days * DAY
    with closing(connect(database)) as db:
        protected = protected_prompts(db)
        freelist = db.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        stats = {key: {"rows": 0, "bytes": 0} for key in
                 ("normal_delete", "diagnostic_delete", "protected_keep", "recent_keep", "total")}
        sequences = []
        for sequence, prompt_id, recorded_at, method, status, has_error, size in db.execute(
            f"SELECT sequence, prompt_id, recorded_at, method, response_status, error IS NOT NULL, {SIZE_EXPR} "
            "FROM scheduler_api_logs WHERE sequence > ? ORDER BY sequence LIMIT ?",
            (after_sequence, scan_rows if scan_rows is not None else -1),
        ):
            last_sequence = sequence
            stats["total"]["rows"] += 1
            stats["total"]["bytes"] += size
            normal = is_normal(method, status, has_error)
            old = recorded_at < (normal_cutoff if normal else diagnostic_cutoff)
            if not old:
                key = "recent_keep"
            elif prompt_id in protected:
                key = "protected_keep"
            else:
                key = "normal_delete" if normal else "diagnostic_delete"
                sequences.append(sequence)
            stats[key]["rows"] += 1
            stats[key]["bytes"] += size
    return {
        "database": os.path.abspath(database),
        "created_at": now,
        "policy": {"normal_days": normal_days, "diagnostic_days": diagnostic_days,
                   "normal_cutoff": normal_cutoff, "diagnostic_cutoff": diagnostic_cutoff},
        "protected_prompts": len(protected),
        "after_sequence": after_sequence, "last_sequence": last_sequence,
        "stats": stats,
        "delete_rows": len(sequences),
        "delete_bytes": stats["normal_delete"]["bytes"] + stats["diagnostic_delete"]["bytes"],
        "freelist_bytes_before": freelist * page_size,
        "sequences": sequences,
    }


# -- archive -----------------------------------------------------------------------

def _encode(row):
    out = {}
    for key in row.keys():
        value = row[key]
        out[key] = {"b64": base64.b64encode(value).decode("ascii")} if isinstance(value, (bytes, bytearray)) else value
    return out


def _decode(record):
    return {key: base64.b64decode(value["b64"]) if isinstance(value, dict) and "b64" in value else value
            for key, value in record.items()}


def _line(record):
    return json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _md5_file(path):
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def read_chunk(path):
    """Yield decoded rows of one archive chunk."""
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            yield json.loads(line)


def verify_chunk(path, entry):
    if _sha256_file(path) != entry["sha256_file"]:
        raise ValueError(f"{entry['file']}: file checksum mismatch")
    rows_digest = hashlib.sha256()
    sequences = []
    for record in read_chunk(path):
        rows_digest.update(_line(record).encode("utf-8") + b"\n")
        sequences.append(record["sequence"])
    if len(sequences) != entry["rows"] or rows_digest.hexdigest() != entry["sha256_rows"]:
        raise ValueError(f"{entry['file']}: row count or content checksum mismatch")
    if sequences != entry["sequences"]:
        raise ValueError(f"{entry['file']}: sequences differ from the manifest")


def archive(database, plan_data, out_dir, chunk_rows=CHUNK_ROWS):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    wanted = plan_data["sequences"]
    chunks = []
    with closing(connect(database)) as db:
        for start in range(0, len(wanted), chunk_rows):
            batch = wanted[start:start + chunk_rows]
            members = set(batch)
            name = f"chunk-{len(chunks) + 1:06d}.jsonl.gz"
            path = out / name
            rows_digest = hashlib.sha256()
            written = []
            with gzip.open(path, "wt", encoding="utf-8", compresslevel=6) as handle:
                for row in db.execute(
                    "SELECT * FROM scheduler_api_logs WHERE sequence BETWEEN ? AND ? ORDER BY sequence",
                    (batch[0], batch[-1]),
                ):
                    if row["sequence"] not in members:
                        continue
                    line = _line(_encode(row))
                    handle.write(line + "\n")
                    rows_digest.update(line.encode("utf-8") + b"\n")
                    written.append(row["sequence"])
            entry = {"file": name, "rows": len(written), "first": batch[0], "last": batch[-1],
                     "sequences": written, "sha256_file": _sha256_file(path), "md5_file": _md5_file(path),
                     "sha256_rows": rows_digest.hexdigest(), "bytes": path.stat().st_size}
            verify_chunk(path, entry)
            chunks.append(entry)
    manifest = {
        "database": plan_data["database"],
        "created_at": time.time(),
        "policy": plan_data["policy"],
        "planned_rows": len(wanted),
        "archived_rows": sum(chunk["rows"] for chunk in chunks),
        "chunks": chunks,
        "verified_local": True,
        "verified_remote": False,
    }
    _write_manifest(out, manifest)
    return manifest


def _write_manifest(out, manifest):
    path = Path(out) / "manifest.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temporary, path)


def load_manifest(out_dir):
    return json.loads((Path(out_dir) / "manifest.json").read_text(encoding="utf-8"))


# -- restore -------------------------------------------------------------------------

def restore_rows(database, records):
    with closing(connect(database, readonly=False)) as db:
        columns = [row[1] for row in db.execute("PRAGMA table_info(scheduler_api_logs)")]
        inserted = 0
        db.execute("BEGIN IMMEDIATE")
        try:
            for record in records:
                values = _decode(record)
                keys = [key for key in values if key in columns]
                inserted += db.execute(
                    f"INSERT OR IGNORE INTO scheduler_api_logs ({','.join(keys)}) "
                    f"VALUES ({','.join('?' * len(keys))})",
                    [values[key] for key in keys],
                ).rowcount
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    return inserted


def restore(database, out_dir):
    manifest = load_manifest(out_dir)
    total = 0
    for entry in manifest["chunks"]:
        path = Path(out_dir) / entry["file"]
        verify_chunk(path, entry)
        total += restore_rows(database, read_chunk(path))
    return total


def _restore_check(entry, path, schema_sql):
    """Restore one chunk into a scratch database and compare every row."""
    with tempfile.TemporaryDirectory() as scratch:
        database = os.path.join(scratch, "restore.sqlite3")
        with closing(sqlite3.connect(database)) as db:
            db.execute(schema_sql)
            db.commit()
        if restore_rows(database, read_chunk(path)) != entry["rows"]:
            raise ValueError(f"{entry['file']}: restored row count differs")
        digest = hashlib.sha256()
        with closing(connect(database)) as db:
            for row in db.execute("SELECT * FROM scheduler_api_logs ORDER BY sequence"):
                digest.update(_line(_encode(row)).encode("utf-8") + b"\n")
        if digest.hexdigest() != entry["sha256_rows"]:
            raise ValueError(f"{entry['file']}: restored rows differ from the archive")


# -- upload ----------------------------------------------------------------------------

class _Throttled:
    """File-like reader capped at ``rate`` bytes per second (0 = unlimited)."""

    def __init__(self, handle, rate, clock=time.monotonic, sleep=time.sleep):
        self.handle, self.rate, self.clock, self.sleep = handle, float(rate or 0), clock, sleep
        self.started, self.sent = clock(), 0

    def read(self, size=-1):
        block = self.handle.read(min(size, 1 << 20) if size and size > 0 else 1 << 20)
        self.sent += len(block)
        if self.rate:
            ahead = self.sent / self.rate - (self.clock() - self.started)
            if ahead > 0:
                self.sleep(ahead)
        return block

    def seek(self, offset, whence=0):
        # The SDK seeks back to retry or to measure; restart the rate window.
        position = self.handle.seek(offset, whence)
        self.started, self.sent = self.clock(), 0
        return position

    def tell(self):
        return self.handle.tell()

    def seekable(self):
        return True

    def __getattr__(self, name):
        return getattr(self.handle, name)


class OssStore:
    """alibabacloud-oss-v2 client using the environment's credentials."""

    def __init__(self, region, endpoint, bucket, max_bytes_per_second=0):
        import alibabacloud_oss_v2 as oss

        self.oss = oss
        self.bucket = bucket
        self.rate = max_bytes_per_second
        self.client = oss.Client(oss.Config(
            region=region, endpoint=endpoint, signature_version="v4",
            credentials_provider=oss.credentials.EnvironmentVariableCredentialsProvider(),
            retry_max_attempts=3, connect_timeout=10, readwrite_timeout=300,
        ))

    def put(self, key, path):
        with open(path, "rb") as handle:
            body = _Throttled(handle, self.rate) if self.rate else handle
            result = self.client.put_object(self.oss.PutObjectRequest(
                bucket=self.bucket, key=key, body=body, object_acl="private",
                content_length=os.path.getsize(path)))
        return str(result.etag or "").strip('"').lower()

    def get(self, key, path):
        result = self.client.get_object(self.oss.GetObjectRequest(bucket=self.bucket, key=key))
        with open(path, "wb") as handle:
            for block in result.body.iter_bytes():
                handle.write(block)


def upload(database, out_dir, store, prefix, samples=3, rng=random, progress=None):
    out = Path(out_dir)
    manifest = load_manifest(out)
    if not manifest.get("verified_local"):
        raise SystemExit("archive was not verified locally; nothing uploaded")
    with closing(connect(database)) as db:
        schema = db.execute("SELECT sql FROM sqlite_master WHERE name='scheduler_api_logs'").fetchone()[0]
    if manifest.get("oss_prefix") not in (None, prefix):
        raise SystemExit(f"archive was uploaded under {manifest['oss_prefix']}, not {prefix}")
    manifest["oss_prefix"] = prefix
    for index, entry in enumerate(manifest["chunks"]):
        key = f"{prefix.rstrip('/')}/{entry['file']}"
        if entry.get("oss_key") == key:
            continue  # uploaded and its ETag checked in an earlier run
        path = out / entry["file"]
        verify_chunk(path, entry)
        etag = store.put(key, path)
        if etag != entry["md5_file"]:
            raise SystemExit(f"{entry['file']}: OSS ETag {etag} differs from MD5 {entry['md5_file']}")
        entry["oss_key"] = key
        _write_manifest(out, manifest)
        if progress:
            progress(index + 1, len(manifest["chunks"]))
    chosen = {0, len(manifest["chunks"]) - 1} | set(
        rng.sample(range(len(manifest["chunks"])), min(samples, len(manifest["chunks"]))))
    with tempfile.TemporaryDirectory() as scratch:
        for index in sorted(i for i in chosen if i >= 0):
            entry = manifest["chunks"][index]
            copy = Path(scratch) / entry["file"]
            store.get(entry["oss_key"], copy)
            verify_chunk(copy, entry)
            _restore_check(entry, copy, schema)
            entry["restore_checked"] = True
    manifest["oss_prefix"] = prefix
    manifest["verified_remote"] = True
    manifest["uploaded_at"] = time.time()
    _write_manifest(out, manifest)
    manifest_key = f"{prefix.rstrip('/')}/manifest.json"
    store.put(manifest_key, out / "manifest.json")
    return manifest


# -- delete ------------------------------------------------------------------------------

def delete(database, out_dir, batch=500, pause=0.05, now=None):
    out = Path(out_dir)
    manifest = load_manifest(out)
    if not (manifest.get("verified_local") and manifest.get("verified_remote")):
        raise SystemExit("archive is not verified locally and in OSS; nothing deleted")
    progress_path = out / "deleted.json"
    done = set(json.loads(progress_path.read_text(encoding="utf-8"))) if progress_path.exists() else set()
    policy = manifest["policy"]
    deleted = kept = 0
    for entry in manifest["chunks"]:
        if entry["file"] in done:
            continue
        sequences = entry["sequences"]
        for start in range(0, len(sequences), batch):
            part = sequences[start:start + batch]
            with closing(connect(database, readonly=False)) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    protected = protected_prompts(db)
                    rows = db.execute(
                        f"SELECT sequence, prompt_id, recorded_at, method, response_status, error IS NOT NULL "
                        f"FROM scheduler_api_logs WHERE sequence IN ({','.join('?' * len(part))})", part,
                    ).fetchall()
                    removable = [
                        row[0] for row in rows
                        if row[1] not in protected
                        and row[2] < (policy["normal_cutoff"] if is_normal(row[3], row[4], row[5])
                                      else policy["diagnostic_cutoff"])
                    ]
                    if removable:
                        db.execute(f"DELETE FROM scheduler_api_logs WHERE sequence IN "
                                   f"({','.join('?' * len(removable))})", removable)
                    db.execute("COMMIT")
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise
            deleted += len(removable)
            kept += len(rows) - len(removable)
            time.sleep(pause)
        done.add(entry["file"])
        progress_path.write_text(json.dumps(sorted(done)), encoding="utf-8")
    with closing(connect(database)) as db:
        freelist = db.execute("PRAGMA freelist_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
    return {"deleted": deleted, "kept_on_recheck": kept, "freelist_bytes_after": freelist}


# -- cli ---------------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "archive", "upload", "delete", "restore"):
        command = sub.add_parser(name)
        command.add_argument("database")
        command.add_argument("archive_dir")
    sub.choices["plan"].add_argument("--after-sequence", type=int, default=0)
    sub.choices["plan"].add_argument("--scan-rows", type=int)
    sub.choices["upload"].add_argument("--prefix", required=True, help="OSS key prefix for this archive")
    sub.choices["upload"].add_argument("--region", required=True)
    sub.choices["upload"].add_argument("--endpoint", required=True)
    sub.choices["upload"].add_argument("--bucket", required=True)
    sub.choices["upload"].add_argument("--max-mbps", type=float, default=0,
                                       help="upload bandwidth cap in megabits per second (0 = unlimited)")
    sub.choices["archive"].add_argument("--chunk-rows", type=int, default=CHUNK_ROWS)
    sub.choices["delete"].add_argument("--batch", type=int, default=500)
    args = parser.parse_args()
    out = Path(args.archive_dir)
    if args.command == "plan":
        out.mkdir(parents=True, exist_ok=True)
        if (out / "manifest.json").exists():
            parser.error("Use a fresh directory for each archive window")
        data = plan(args.database, after_sequence=args.after_sequence, scan_rows=args.scan_rows)
        (out / "plan.json").write_text(json.dumps(data), encoding="utf-8")
        print(json.dumps({k: v for k, v in data.items() if k != "sequences"}, ensure_ascii=False, indent=1))
    elif args.command == "archive":
        data = json.loads((out / "plan.json").read_text(encoding="utf-8"))
        manifest = archive(args.database, data, out, args.chunk_rows)
        print(json.dumps({"chunks": len(manifest["chunks"]), "archived_rows": manifest["archived_rows"],
                          "bytes": sum(c["bytes"] for c in manifest["chunks"])}, indent=1))
    elif args.command == "upload":
        store = OssStore(args.region, args.endpoint, args.bucket, max_bytes_per_second=args.max_mbps * 125000)
        manifest = upload(args.database, out, store, args.prefix,
                          progress=lambda done, total: print(f"uploaded {done}/{total}", flush=True))
        print(json.dumps({"uploaded_chunks": len(manifest["chunks"]),
                          "restore_checked": sum(1 for c in manifest["chunks"] if c.get("restore_checked"))}))
    elif args.command == "delete":
        print(json.dumps(delete(args.database, out, args.batch)))
    else:
        print(json.dumps({"restored": restore(args.database, out)}))


if __name__ == "__main__":
    main()
