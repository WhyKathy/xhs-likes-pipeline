"""Loopback HTTP endpoints for local capture and queue management."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import __version__, detail, store
from .config import APP_ID, MAX_BATCH_ITEMS, Config
from .queue import Queue

MAX_BODY = 1 << 20  # Maximum JSON body size in bytes.


class Handler(BaseHTTPRequestHandler):
    server_version = f"{APP_ID}/{__version__}"
    protocol_version = "HTTP/1.1"

    # Injected by create_server before request handling.
    cfg: Config
    queue: Queue

    def log_message(self, fmt, *args):
        if self.server.verbose:  # type: ignore[attr-defined]
            super().log_message(fmt, *args)


    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _authed(self) -> bool:
        tok = self.headers.get("X-Pipe-Token") or ""
        if not self.cfg.token or tok != self.cfg.token:
            self._json(401, {"error": "token 无效", "hint": "重新运行 capture 让它重新配对"})
            return False
        return True

    def _body(self) -> dict | None:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._json(400, {"error": "Content-Length 非法"})
            return None
        if n <= 0 or n > MAX_BODY:
            self._json(400, {"error": f"请求体为空或超过 {MAX_BODY} 字节"})
            return None
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            self._json(400, {"error": f"JSON 解析失败: {e}"})
            return None
        if not isinstance(body, dict):
            self._json(400, {"error": "请求体必须是 JSON 对象"})
            return None
        return body


    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/ping":
            self._json(200, {"app": APP_ID, "version": __version__})
            return

        if u.path == "/v1/jobs":
            if not self._authed():
                return
            batch = (parse_qs(u.query).get("batch_id") or [""])[0]
            if batch:
                self._json(200, {"batch_id": batch, "items": self.queue.by_batch(batch)})
            else:
                self._json(200, {"stats": self.queue.stats()})
            return

        if u.path == "/v1/dead":
            if not self._authed():
                return
            self._json(200, {"items": self.queue.list_by_status("dead")})
            return

        self._json(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if not self._authed():
            return

        if u.path == "/v1/ingest":
            body = self._body()
            if body is None:
                return
            self._ingest(body)
            return

        if u.path == "/v1/revive":
            body = self._body()
            if body is None:
                return
            ids = body.get("note_ids") or None
            n = self.queue.revive(ids)
            self._json(200, {"revived": n})
            return

        if u.path == "/v1/comments":
            body = self._body()
            if body is None:
                return
            self._comments(body)
            return

        self._json(404, {"error": "not found"})

    def _comments(self, body: dict) -> None:
        """Store comments or stage them until the note is archived."""
        try:
            note_id = store.validate_note_id(str(body.get("note_id") or ""))
        except store.ValidationError as e:
            self._json(400, {"error": str(e)})
            return

        raw = body.get("comments")
        if not isinstance(raw, list):
            self._json(400, {"error": "comments 必须是数组"})
            return

        clean = []
        for c in raw[:20]:
            if not isinstance(c, dict):
                continue
            text = str(c.get("text") or "").strip()
            if not text:
                continue
            clean.append(
                {
                    "text": text[:300],
                    "author": str(c.get("author") or "")[:40],
                    "like_count": int(c.get("like_count") or 0)
                    if str(c.get("like_count") or "0").lstrip("-").isdigit()
                    else 0,
                    "is_author": bool(c.get("is_author")),
                    "is_pinned": bool(c.get("is_pinned")),
                }
            )

        if not clean:
            self._json(200, {"saved": 0, "mode": "ignored"})
            return

        ndir = store.note_dir(self.cfg.raw_dir, note_id)
        meta = store.read_meta(self.cfg.raw_dir, note_id)
        if ndir.exists() and meta is not None:
            n = store.write_comments(self.cfg.raw_dir, note_id, clean)
            meta["comment_captured_count"] = n
            store.write_meta(self.cfg.raw_dir, note_id, meta)
            self._json(200, {"saved": n, "mode": "written"})
            return

        # Stage comments for the worker when the archive does not exist yet.
        n = store.stash_comments(self.cfg.state_dir, note_id, clean)
        self._json(200, {"saved": n, "mode": "stashed"})


    def _ingest(self, body: dict) -> None:
        batch_id = str(body.get("batch_id") or "")
        items = body.get("items")
        if not isinstance(items, list):
            self._json(400, {"error": "items 必须是数组"})
            return
        if len(items) > MAX_BATCH_ITEMS:
            self._json(400, {"error": f"单批不得超过 {MAX_BATCH_ITEMS} 条"})
            return

        results = []
        # Return an independent result for each item.
        for it in items:
            if not isinstance(it, dict):
                results.append({"note_id": "", "status": "rejected", "reason": "item 非对象"})
                continue

            raw_id = str(it.get("note_id") or "")
            try:
                note_id = store.validate_note_id(raw_id)
            except store.ValidationError as e:
                results.append({"note_id": raw_id, "status": "rejected", "reason": str(e)})
                continue

            url = str(it.get("source_url") or "")
            if not detail.token_of(url):
                results.append(
                    {"note_id": note_id, "status": "rejected", "reason": "source_url 缺 xsec_token"}
                )
                continue

            if store.is_done(self.cfg.raw_dir, note_id):
                results.append({"note_id": note_id, "status": "skipped", "reason": "已存在"})
                continue

            st = self.queue.enqueue(
                note_id,
                url,
                batch_id=batch_id,
                capture_via=str(it.get("capture_via") or "xhr"),
                comments=it.get("comments") if isinstance(it.get("comments"), list) else [],
            )
            if st == "created":
                results.append({"note_id": note_id, "status": "created", "reason": ""})
            elif st == "queued":
                results.append({"note_id": note_id, "status": "queued", "reason": "重投"})
            else:
                results.append({"note_id": note_id, "status": "skipped", "reason": "队列中已存在"})

        self._json(202, {"batch_id": batch_id, "results": results})


def create_server(cfg: Config, queue: Queue, host: str, port: int, verbose: bool = False):
    handler = type("BoundHandler", (Handler,), {"cfg": cfg, "queue": queue})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    httpd.verbose = verbose  # type: ignore[attr-defined]
    return httpd


def serve_in_thread(httpd) -> threading.Thread:
    t = threading.Thread(target=httpd.serve_forever, name="xhs-http", daemon=True)
    t.start()
    return t
