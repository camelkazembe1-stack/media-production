#!/usr/bin/env python3
"""
MEDIA PRODUCTION — self-hosted automated video intake and publishing foundation.

One-file bootstrap so the empty GitHub repository can receive its first complete
commit. Python 3.11+, standard library only.

Commands:
  python3 media_production.py run       (API + scheduler + local watcher)
  python3 media_production.py storage
  python3 media_production.py list

For an unattended Ubuntu installation, run install-local.sh once. It installs
a systemd user service that starts at boot and continues after terminal closure.

Server environment:
  MEDIA_PRODUCTION_TOKEN       required API token
  MEDIA_PRODUCTION_DATA        data directory (default ~/.local/share/media-production)
  MEDIA_PRODUCTION_HOST        bind host (default 127.0.0.1)
  MEDIA_PRODUCTION_PORT        port (default 8080)

Agent environment:
  MEDIA_PRODUCTION_SERVER      server URL (default http://127.0.0.1:8080)
  MEDIA_PRODUCTION_TOKEN       same token as server
  MEDIA_PRODUCTION_FOLDER      watch folder (default /home/camel/Videos/jamal)
  MEDIA_PRODUCTION_DELETE_LOCAL  set to 1 to delete only after verified upload

Important architecture constraint:
The publishing server must run on a separate always-online machine if the Ubuntu
intake computer is to be switched off. This software cannot run while its host
is powered off. No Firebase, Google Cloud, hosted database, or cloud scheduler
is required; the server uses local disk and SQLite.

Social publishing:
Platform API integrations are deliberately fail-closed placeholders. Live
publishing requires approved official API credentials and permissions for each
destination. No unofficial endpoint or browser automation is used. Videos are
never marked successful merely because an API adapter is not configured.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from youtube_integration import authorization_url, complete_callback, connection_status, publish_video

APP = "Media Production"
TZ_NAME = "Africa/Dar_es_Salaam"
PLATFORMS = ("youtube", "facebook", "instagram", "tiktok")
DESCRIPTION = "#Funny #Viral #Misemo #Mafumbo #Cheka #Elimu"
# Private application-managed bucket. The default path is hidden from ordinary
# media folders; set MEDIA_PRODUCTION_DATA to move it to another disk.
DATA = Path(os.getenv(
    "MEDIA_PRODUCTION_DATA",
    str(Path.home() / ".local" / "share" / "media-production")
)).expanduser().resolve()
STORAGE = DATA / "bucket"
DB_PATH = DATA / "media-production.sqlite3"
STORAGE_CAPACITY_BYTES = 1_000_000_000  # exactly 1 GB (decimal)
MAX_UPLOAD = STORAGE_CAPACITY_BYTES


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def db_connect() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    STORAGE.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    return db


def initialize() -> None:
    with db_connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS videos(
          id TEXT PRIMARY KEY, filename TEXT NOT NULL, stored_path TEXT NOT NULL,
          sha256 TEXT NOT NULL UNIQUE, size_bytes INTEGER NOT NULL,
          received_at TEXT NOT NULL, scheduled_at TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'READY', title TEXT NOT NULL,
          description TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS deliveries(
          video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
          platform TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
          provider_post_id TEXT, attempts INTEGER NOT NULL DEFAULT 0,
          next_attempt_at TEXT, last_error TEXT, updated_at TEXT NOT NULL,
          PRIMARY KEY(video_id, platform)
        );
        CREATE TABLE IF NOT EXISTS events(
          id INTEGER PRIMARY KEY AUTOINCREMENT, video_id TEXT,
          event_type TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_video_queue ON videos(status, received_at);
        CREATE INDEX IF NOT EXISTS idx_delivery_due ON deliveries(status,next_attempt_at);
        """)
    print(f"Database ready: {DB_PATH}")


def next_slot(received: datetime) -> datetime:
    """Allocate at most one video per local calendar day."""
    tz = ZoneInfo(TZ_NAME)
    local = received.astimezone(tz)
    first_slot = datetime(2027, 1, 1, 1, 0, tzinfo=tz)
    with db_connect() as db:
        latest = db.execute(
            "SELECT MAX(scheduled_at) FROM videos WHERE status!='COMPLETE'"
        ).fetchone()[0]
    if not latest and local < first_slot:
        return first_slot
    cursor = max(local, datetime.fromisoformat(latest).astimezone(tz)) if latest else local
    day = cursor.date() + timedelta(days=1)
    while True:
        hour = 19 if day.weekday() < 5 else 7
        candidate = datetime(day.year, day.month, day.day, hour, 0, tzinfo=tz)
        if candidate > cursor:
            return candidate
        day += timedelta(days=1)


def reschedule_pending_queue() -> None:
    """Rebuild pending slots FIFO, never assigning two videos to one local day."""
    tz = ZoneInfo(TZ_NAME)
    now = datetime.now(tz)
    first_slot = datetime(2027, 1, 1, 1, 0, tzinfo=tz)
    with db_connect() as db:
        rows = db.execute(
            "SELECT id FROM videos WHERE status!='COMPLETE' ORDER BY received_at ASC,id ASC"
        ).fetchall()
        if not rows:
            return
        if now < first_slot:
            slot = first_slot
        else:
            day = now.date() + timedelta(days=1)
            hour = 19 if day.weekday() < 5 else 7
            slot = datetime(day.year, day.month, day.day, hour, 0, tzinfo=tz)
        for row in rows:
            db.execute("UPDATE videos SET scheduled_at=? WHERE id=?",
                       (slot.isoformat(), row["id"]))
            day = slot.date() + timedelta(days=1)
            hour = 19 if day.weekday() < 5 else 7
            slot = datetime(day.year, day.month, day.day, hour, 0, tzinfo=tz)


def bucket_used_bytes() -> int:
    """Count actual stored file bytes, excluding temporary upload fragments."""
    if not STORAGE.exists():
        return 0
    return sum(p.stat().st_size for p in STORAGE.iterdir()
               if p.is_file() and not p.name.startswith("."))


def storage_info() -> dict:
    used = bucket_used_bytes()
    used = min(used, STORAGE_CAPACITY_BYTES)
    with db_connect() as db:
        count = db.execute("SELECT COUNT(*) FROM videos").fetchone()[0]
    return {
        "name": "Media Production Private Bucket",
        "capacity_bytes": STORAGE_CAPACITY_BYTES,
        "used_bytes": used,
        "available_bytes": max(0, STORAGE_CAPACITY_BYTES - used),
        "usage_percent": round(used * 100 / STORAGE_CAPACITY_BYTES, 2),
        "video_count": count,
        "storage_type": "local_private_application_storage",
    }


def register_video(filename: str, payload: bytes) -> dict:
    if not payload:
        raise ValueError("Empty upload")
    if len(payload) > STORAGE_CAPACITY_BYTES:
        raise ValueError("Video exceeds the bucket's 1 GB capacity")
    clean_name = Path(filename).name
    if not clean_name or clean_name.startswith("."):
        raise ValueError("Invalid filename")
    digest = hashlib.sha256(payload).hexdigest()
    received = datetime.now(timezone.utc)
    schedule = next_slot(received)
    video_id = str(uuid.uuid4())
    target = STORAGE / digest

    # BEGIN IMMEDIATE serializes capacity checks across server processes.
    with db_connect() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT id FROM videos WHERE sha256=?", (digest,)).fetchone()
        if existing:
            return {"accepted": True, "duplicate": True,
                    "video_id": existing["id"], "sha256": digest}
        used = bucket_used_bytes()
        if used + len(payload) > STORAGE_CAPACITY_BYTES:
            raise ValueError(
                f"Storage bucket is full: {used} of {STORAGE_CAPACITY_BYTES} bytes used"
            )
        if not target.exists():
            temp = STORAGE / f".{video_id}.part"
            try:
                temp.write_bytes(payload)
                if hashlib.sha256(temp.read_bytes()).hexdigest() != digest:
                    raise RuntimeError("Stored upload checksum verification failed")
                temp.replace(target)
            finally:
                temp.unlink(missing_ok=True)
        db.execute(
            """INSERT INTO videos(id,filename,stored_path,sha256,size_bytes,received_at,
               scheduled_at,status,title,description) VALUES(?,?,?,?,?,?,?,'READY',?,?)""",
            (video_id, clean_name, str(target), digest, len(payload), received.isoformat(),
             schedule.isoformat(), Path(clean_name).stem, DESCRIPTION),
        )
        db.executemany(
            """INSERT INTO deliveries(video_id,platform,status,updated_at)
               VALUES(?,?,'PENDING',?)""",
            [(video_id, p, received.isoformat()) for p in PLATFORMS],
        )
        db.execute("INSERT INTO events(video_id,event_type,detail,created_at) VALUES(?,?,?,?)",
                   (video_id, "VIDEO_REGISTERED", clean_name, received.isoformat()))
    return {"accepted": True, "duplicate": False, "video_id": video_id,
            "sha256": digest, "size_bytes": len(payload), "scheduled_at": schedule.isoformat()}


def queue_rows() -> list[dict]:
    with db_connect() as db:
        rows = db.execute("""
          SELECT v.*, GROUP_CONCAT(d.platform || ':' || d.status, ',') AS platforms
          FROM videos v LEFT JOIN deliveries d ON d.video_id=v.id
          GROUP BY v.id ORDER BY v.received_at ASC
        """).fetchall()
        return [dict(row) for row in rows]


def platform_publish(platform: str, video: dict) -> tuple[bool, str]:
    """Use official platform adapters; YouTube is implemented directly here."""
    if platform == "youtube":
        return publish_video(video)
    env_name = f"MEDIA_PRODUCTION_{platform.upper()}_ACCESS_TOKEN"
    if not os.getenv(env_name):
        return False, f"{env_name} is not configured; official API adapter is not installed"
    return False, f"{platform} adapter is not implemented; no post was attempted"


def record_delivery(video_id: str, platform: str, success: bool, detail: str) -> None:
    with db_connect() as db:
        row = db.execute("SELECT attempts FROM deliveries WHERE video_id=? AND platform=?",
                         (video_id, platform)).fetchone()
        if not row:
            return
        attempts = row["attempts"] + 1
        status = "SUCCEEDED" if success else "RETRY_WAIT"
        retry_at = None if success else (datetime.now(timezone.utc) + timedelta(minutes=min(60, 2 ** min(attempts, 6)))).isoformat()
        db.execute("""UPDATE deliveries SET status=?,attempts=?,next_attempt_at=?,
                   last_error=?,updated_at=? WHERE video_id=? AND platform=?""",
                   (status, attempts, retry_at, None if success else detail, now_utc(), video_id, platform))
        db.execute("INSERT INTO events(video_id,event_type,detail,created_at) VALUES(?,?,?,?)",
                   (video_id, f"{platform.upper()}_{status}", detail, now_utc()))


def process_due() -> None:
    """YouTube gate, then parallel remaining targets. Safe placeholders never fake success."""
    now = datetime.now(timezone.utc)
    with db_connect() as db:
        videos = db.execute(
            "SELECT * FROM videos WHERE status!='COMPLETE' ORDER BY received_at ASC"
        ).fetchall()
    for row in videos:
        video = dict(row)
        if datetime.fromisoformat(video["scheduled_at"]) > now:
            continue
        with db_connect() as db:
            states = {r["platform"]: r["status"] for r in db.execute(
                "SELECT platform,status FROM deliveries WHERE video_id=?", (video["id"],))}
        if states.get("youtube") != "SUCCEEDED":
            if states.get("youtube") == "RETRY_WAIT":
                with db_connect() as db:
                    retry = db.execute("SELECT next_attempt_at FROM deliveries WHERE video_id=? AND platform='youtube'",
                                       (video["id"],)).fetchone()
                if retry and retry["next_attempt_at"] and datetime.fromisoformat(retry["next_attempt_at"]) > now:
                    continue
            with db_connect() as db:
                db.execute("UPDATE videos SET status='PUBLISHING' WHERE id=?", (video["id"],))
                db.execute("UPDATE deliveries SET status='IN_PROGRESS',updated_at=? WHERE video_id=? AND platform='youtube'",
                           (now_utc(), video["id"]))
            ok, detail = platform_publish("youtube", video)
            record_delivery(video["id"], "youtube", ok, detail)
            if not ok:
                continue
        # YouTube success is a hard gate before these three are started.
        pending = [p for p in ("facebook", "instagram", "tiktok") if states.get(p) != "SUCCEEDED"]
        def attempt(platform: str) -> tuple[str, bool, str]:
            ok, detail = platform_publish(platform, video)
            return platform, ok, detail
        if pending:
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                for platform, ok, detail in pool.map(attempt, pending):
                    record_delivery(video["id"], platform, ok, detail)
        with db_connect() as db:
            statuses = [r["status"] for r in db.execute(
                "SELECT status FROM deliveries WHERE video_id=?", (video["id"],))]
            if len(statuses) == 4 and all(s == "SUCCEEDED" for s in statuses):
                db.execute("UPDATE videos SET status='COMPLETE' WHERE id=?", (video["id"],))
                Path(video["stored_path"]).unlink(missing_ok=True)
            else:
                db.execute("UPDATE videos SET status='RETRY_PENDING' WHERE id=?", (video["id"],))


def scheduler_loop() -> None:
    initialize()
    print(f"Scheduler running; timezone={TZ_NAME}; database={DB_PATH}")
    while True:
        try:
            process_due()
        except Exception as exc:
            print(f"Scheduler error: {exc}", file=sys.stderr)
        time.sleep(30)


def run_service() -> None:
    """Run intake API, scheduler and local-folder watcher under one supervisor."""
    initialize()
    if not os.getenv("MEDIA_PRODUCTION_TOKEN", ""):
        raise SystemExit("MEDIA_PRODUCTION_TOKEN is missing; run install-local.sh first")
    folder = Path(os.getenv("MEDIA_PRODUCTION_FOLDER", str(Path.home() / "Videos" / "jamal"))).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    host = os.getenv("MEDIA_PRODUCTION_HOST", "127.0.0.1")
    port = int(os.getenv("MEDIA_PRODUCTION_PORT", "8080"))
    httpd = ThreadingHTTPServer((host, port), Handler)
    workers = [
        threading.Thread(target=scheduler_loop, name="media-scheduler", daemon=True),
        threading.Thread(target=watch_folder, name="media-folder-watcher", daemon=True),
    ]
    for worker in workers:
        worker.start()
    print(f"{APP} background service ready on http://{host}:{port}")
    print(f"Private bucket: {STORAGE} (capacity {STORAGE_CAPACITY_BYTES} bytes)")
    print(f"Watching: {folder}")
    httpd.serve_forever()


class Handler(BaseHTTPRequestHandler):
    server_version = "MediaProduction/0.1"

    def _cors(self) -> None:
        origin = self.headers.get("Origin", "")
        allowed = {item.strip().rstrip("/") for item in os.getenv("MEDIA_PRODUCTION_ALLOWED_ORIGINS", "").split(",") if item.strip()}
        if origin and origin.rstrip("/") in allowed:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Accept, Content-Type, X-Agent-Token")
            if self.headers.get("Access-Control-Request-Private-Network", "").lower() == "true":
                self.send_header("Access-Control-Allow-Private-Network", "true")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _json(self, code: int, value: object) -> None:
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        expected = os.getenv("MEDIA_PRODUCTION_TOKEN", "")
        supplied = self.headers.get("X-Agent-Token", "")
        return bool(expected and supplied and __import__("hmac").compare_digest(expected, supplied))

    def do_GET(self) -> None:
        if self.path == "/oauth/youtube/start":
            try:
                target = authorization_url()
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
            except Exception as exc:
                message = str(exc)
                if "MEDIA_PRODUCTION_GOOGLE_CLIENT_ID" in message or "YouTube is not configured" in message:
                    body = """<!doctype html><html lang="en"><meta charset="utf-8">
                    <meta name="viewport" content="width=device-width,initial-scale=1">
                    <title>Set up YouTube · Media Production</title>
                    <body style="font:16px system-ui;max-width:680px;margin:8vh auto;padding:24px;color:#172033">
                    <h1>Finish setting up YouTube</h1>
                    <p>The Connect button is working, but this app does not yet have its own Google OAuth credentials.</p>
                    <ol>
                      <li>Create OAuth credentials for Media Production in your Google account's Google Cloud project.</li>
                      <li>Set the application type to <b>Web application</b>.</li>
                      <li>Add this exact redirect URI: <code>http://127.0.0.1:8080/oauth/youtube/callback</code>.</li>
                      <li>On this computer, run the command below and enter the Client ID and Client Secret privately.</li>
                    </ol>
                    <pre style="white-space:pre-wrap;background:#f1f4f8;padding:14px;border-radius:8px">curl -fsSL https://raw.githubusercontent.com/camelkazembe1-stack/media-production/main/configure-youtube.sh -o /tmp/configure-youtube.sh && bash /tmp/configure-youtube.sh</pre>
                    <p>After the service restarts, return to the dashboard and click <b>Connect YouTube</b> again. You will then choose the Gmail account that owns your channel.</p>
                    <p><a href="https://console.cloud.google.com/">Open Google Cloud Console</a></p>
                    </body></html>""".encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self._json(503, {"error": message})
            return
        if self.path.startswith("/oauth/youtube/callback"):
            from urllib.parse import urlsplit, parse_qs
            params = parse_qs(urlsplit(self.path).query)
            try:
                message = complete_callback(params)
                body = ("<!doctype html><meta charset=utf-8><title>YouTube connection</title>"
                        "<h2>YouTube authorization complete</h2><p>" + message +
                        "</p><p>You can close this tab and return to Media Production.</p>").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                self._json(400, {"error": str(exc)})
            return
        if self.path == "/api/youtube/status":
            return self._json(200, connection_status())
        if self.path == "/health":
            return self._json(200, {"status": "ok", "service": APP})
        if self.path == "/api/videos":
            return self._json(200, queue_rows())
        if self.path == "/api/storage":
            return self._json(200, storage_info())
        if self.path == "/":
            html = b"""<!doctype html><html><head><meta charset=utf-8><title>Media Production</title>
            <style>body{font:16px system-ui;max-width:1100px;margin:40px auto;padding:0 20px}
            table{border-collapse:collapse;width:100%}td,th{padding:10px;border-bottom:1px solid #ddd;text-align:left}
            code{background:#eee;padding:3px}</style></head><body><h1>Media Production</h1>
            <p>Self-hosted publishing queue. API status: <code>/health</code></p>
            <p>Queue refreshes every 15 seconds. Platform adapters must be configured before live publishing.</p>
            <table><thead><tr><th>Video</th><th>Scheduled (UTC)</th><th>Status</th><th>Platforms</th></tr></thead>
            <tbody id=rows></tbody></table><script>
            async function load(){let r=await fetch('/api/videos');let a=await r.json();
            document.getElementById('rows').innerHTML=a.map(v=>'<tr><td>'+v.filename+
            '</td><td>'+v.scheduled_at+'</td><td>'+v.status+'</td><td>'+
            (v.platforms||'')+'</td></tr>').join('')}
            load();setInterval(load,15000);</script></body></html>"""
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path != "/api/intake":
            return self._json(404, {"error": "not found"})
        if not self._authorized():
            return self._json(401, {"error": "invalid or missing X-Agent-Token"})
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_UPLOAD + 1024 * 1024:
            return self._json(413, {"error": "invalid upload size"})
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type:
            return self._json(415, {"error": "expected multipart/form-data"})
        raw = (f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n").encode() + self.rfile.read(length)
        message = BytesParser(policy=default).parsebytes(raw)
        for part in message.iter_parts():
            if part.get_param("name", header="content-disposition") == "file":
                filename = part.get_filename() or "video.mp4"
                try:
                    return self._json(201, register_video(filename, part.get_payload(decode=True) or b""))
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                except Exception as exc:
                    return self._json(500, {"error": str(exc)})
        self._json(400, {"error": "multipart field 'file' is required"})

    def log_message(self, fmt: str, *args: object) -> None:
        print("%s - %s" % (self.address_string(), fmt % args))


def watch_folder() -> None:
    """Keep the private bucket and queue synchronized with the watched folder."""
    folder = Path(os.getenv("MEDIA_PRODUCTION_FOLDER", str(Path.home() / "Videos" / "jamal"))).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    supported = {".mp4", ".mov", ".m4v", ".webm", ".avi"}
    # Cache hashes by path + stat signature to avoid rereading large videos every poll.
    fingerprints: dict[str, tuple[int, int, str]] = {}

    def sync_once() -> None:
        current: dict[str, tuple[Path, int, int, str]] = {}
        for path in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
            if not path.is_file() or path.suffix.lower() not in supported:
                continue
            try:
                stat = path.stat()
                if stat.st_size <= 0:
                    continue
                key = str(path)
                signature = (stat.st_size, stat.st_mtime_ns)
                cached = fingerprints.get(key)
                if cached and cached[:2] == signature:
                    digest = cached[2]
                else:
                    # Wait until a new or modified file has stopped changing.
                    time.sleep(5)
                    stat = path.stat()
                    if (stat.st_size, stat.st_mtime_ns) != signature:
                        continue
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    fingerprints[key] = (stat.st_size, stat.st_mtime_ns, digest)
                current[key] = (path, stat.st_size, stat.st_mtime_ns, digest)
            except (FileNotFoundError, PermissionError, OSError):
                continue

        # Match by content hash, not filename: this detects renames without
        # creating a second queue item or changing the stable video ID.
        with db_connect() as db:
            registered = [dict(row) for row in db.execute("SELECT * FROM videos").fetchall()]
        by_digest = {item[3]: item for item in current.values()}
        present_digests = set(by_digest)
        removed_any = False

        for video in registered:
            digest = video["sha256"]
            match = by_digest.get(digest)
            if match:
                new_name = match[0].name
                if new_name != video["filename"]:
                    with db_connect() as db:
                        db.execute(
                            "UPDATE videos SET filename=?,title=? WHERE id=?",
                            (new_name, Path(new_name).stem, video["id"])
                        )
                        db.execute(
                            "INSERT INTO events(video_id,event_type,detail,created_at) VALUES(?,?,?,?)",
                            (video["id"], "VIDEO_RENAMED", new_name, now_utc())
                        )
                    print(f"Renamed queue item: {video['filename']} -> {new_name}")
                continue

            # The original file no longer exists in the watched folder.
            # Remove its bucket object and queue row (deliveries cascade).
            with db_connect() as db:
                db.execute("DELETE FROM videos WHERE id=?", (video["id"],))
                still_used = db.execute(
                    "SELECT 1 FROM videos WHERE stored_path=? LIMIT 1",
                    (video["stored_path"],)
                ).fetchone()
            if not still_used:
                Path(video["stored_path"]).unlink(missing_ok=True)
            removed_any = True
            print(f"Removed missing local video from bucket and queue: {video['filename']}")

        # Re-import genuinely new files after deletions have been reconciled.
        known = {video["sha256"] for video in registered if video["sha256"] in present_digests}
        for key, (path, _size, _mtime, digest) in current.items():
            if digest in known:
                continue
            try:
                receipt = register_video(path.name, path.read_bytes())
                known.add(digest)
                print(f"Queued local video: {path.name} ({receipt.get('scheduled_at')})")
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"Keeping {path.name}; intake failed: {exc}", file=sys.stderr)

        # Repair legacy queues that assigned more than one video to a day.
        with db_connect() as db:
            scheduled_days = [row[0][:10] for row in db.execute(
                "SELECT scheduled_at FROM videos WHERE status!='COMPLETE' ORDER BY scheduled_at"
            ).fetchall()]
        has_duplicate_days = len(scheduled_days) != len(set(scheduled_days))
        if removed_any or has_duplicate_days:
            reschedule_pending_queue()

        # Drop cache entries for files that were deleted or renamed.
        for key in list(fingerprints):
            if key not in current:
                fingerprints.pop(key, None)

    print(f"Watching {folder}; local folder is the source of truth for bucket and queue.")
    while True:
        try:
            sync_once()
        except Exception as exc:
            print(f"Folder synchronization error: {exc}", file=sys.stderr)
        time.sleep(5)


def main() -> None:
    parser = argparse.ArgumentParser(description=APP)
    parser.add_argument("command", choices=("init", "server", "watch", "list", "storage", "scheduler", "run"))
    args = parser.parse_args()
    if args.command == "init":
        initialize()
    elif args.command == "server":
        initialize()
        host = os.getenv("MEDIA_PRODUCTION_HOST", "127.0.0.1")
        port = int(os.getenv("MEDIA_PRODUCTION_PORT", "8080"))
        print(f"Serving on http://{host}:{port}; set a strong MEDIA_PRODUCTION_TOKEN")
        ThreadingHTTPServer((host, port), Handler).serve_forever()
    elif args.command == "watch":
        watch_folder()
    elif args.command == "list":
        initialize()
        print(json.dumps(queue_rows(), indent=2, ensure_ascii=False))
    elif args.command == "storage":
        initialize()
        print(json.dumps(storage_info(), indent=2, ensure_ascii=False))
    elif args.command == "scheduler":
        scheduler_loop()
    elif args.command == "run":
        run_service()


if __name__ == "__main__":
    main()
