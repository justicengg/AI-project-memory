#!/usr/bin/env python3
import json
import hmac
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse


def now_ms() -> int:
    return int(time.time() * 1000)


def iso_utc(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ts_compact(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y%m%dT%H%M%S%f")[:-3]


def month_bucket(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m")


def tokenize(text: str) -> List[str]:
    return [t for t in re.split(r"[^a-zA-Z0-9_\u4e00-\u9fff]+", text.lower()) if t]


def make_snippet(text: str, max_len: int = 300) -> str:
    normalized = re.sub(r"\s+", " ", text).strip()
    if len(normalized) <= max_len:
        return normalized
    return normalized[:max_len]


def uuid7_like(ts_ms: Optional[int] = None) -> str:
    # UUIDv7-like layout with millisecond timestamp in high bits, random remainder.
    if ts_ms is None:
        ts_ms = now_ms()
    ts48 = ts_ms & ((1 << 48) - 1)
    rand_a = int.from_bytes(os.urandom(2), "big") & 0x0FFF
    rand_b = int.from_bytes(os.urandom(8), "big") & ((1 << 62) - 1)

    n = 0
    n |= ts48 << 80
    n |= 0x7 << 76
    n |= rand_a << 64
    n |= 0b10 << 62
    n |= rand_b
    return str(uuid.UUID(int=n))


class MemoryStore:
    def __init__(self, root_dir: str, db_path: str, role_allowlist: List[str]):
        self.root = Path(root_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.role_allowlist = set(role_allowlist)
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        c = self.conn.cursor()
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
                memory_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                agent_role TEXT NOT NULL,
                project_id TEXT NOT NULL,
                type TEXT NOT NULL,
                visibility TEXT NOT NULL,
                scope TEXT,
                source TEXT,
                tags_json TEXT,
                content TEXT NOT NULL,
                canonical_path TEXT NOT NULL,
                ts_ms INTEGER NOT NULL,
                updated_at_ms INTEGER NOT NULL,
                token_set TEXT NOT NULL
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS idempotency (
                dedupe_key TEXT PRIMARY KEY,
                memory_id TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL,
                FOREIGN KEY(memory_id) REFERENCES memories(memory_id)
            )
            """
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_mem_project_ts ON memories(project_id, ts_ms DESC)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_mem_updated_at ON memories(updated_at_ms DESC)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_mem_role ON memories(agent_role)")
        self.conn.commit()

    def _dedupe_key(self, user_id: str, agent_role: str, project_id: str, key: str) -> str:
        return f"{user_id}:{agent_role}:{project_id}:{key}"

    def validate_role(self, role: str) -> bool:
        return role in self.role_allowlist

    def create_memory(self, payload: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        ts_ms = now_ms()
        project_id = payload.get("project_id") or "global"
        visibility = payload.get("visibility") or "both"
        tags = payload.get("tags") or []
        raw_idempotency_key = payload.get("idempotency_key")
        idempotency_key = None
        if raw_idempotency_key is not None:
            idempotency_key = str(raw_idempotency_key).strip() or None

        if payload.get("type") not in {"content", "note", "spec"}:
            raise ValueError("type must be one of: content, note, spec")
        if visibility not in {"im", "coding", "both"}:
            raise ValueError("visibility must be one of: im, coding, both")
        if not isinstance(tags, list):
            raise ValueError("tags must be an array")

        user_id = str(payload["user_id"])
        agent_role = str(payload["agent_role"])
        if not self.validate_role(agent_role):
            raise ValueError("agent_role is not in allowlist")

        with self.lock:
            c = self.conn.cursor()
            dedupe_key = None
            if idempotency_key:
                dedupe_key = self._dedupe_key(user_id, agent_role, project_id, idempotency_key)
                row = c.execute(
                    "SELECT m.memory_id, m.canonical_path, m.ts_ms FROM idempotency i JOIN memories m ON i.memory_id = m.memory_id WHERE i.dedupe_key = ?",
                    (dedupe_key,),
                ).fetchone()
                if row:
                    return {
                        "memory_id": row["memory_id"],
                        "canonical_path": row["canonical_path"],
                        "ts": iso_utc(row["ts_ms"]),
                    }, True

            memory_id = uuid7_like(ts_ms)
            compact = ts_compact(ts_ms)
            month = month_bucket(ts_ms)
            rel_path = Path(
                f"users/{user_id}/agents/{agent_role}/projects/{project_id}/mem/{month}/{compact}-{memory_id}.{payload['type']}.md"
            )
            abs_path = self.root / rel_path
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            canonical_path = "/" + rel_path.as_posix()

            metadata = {
                "memory_id": memory_id,
                "user_id": user_id,
                "agent_role": agent_role,
                "project_id": project_id,
                "type": payload["type"],
                "visibility": visibility,
                "scope": payload.get("scope"),
                "source": payload.get("source"),
                "tags": tags,
                "idempotency_key": idempotency_key,
                "ts": iso_utc(ts_ms),
            }
            body = str(payload["content"])
            fm = json.dumps(metadata, ensure_ascii=False, indent=2)
            md = f"---\n{fm}\n---\n\n{body}\n"
            abs_path.write_text(md, encoding="utf-8")

            tokens = sorted(set(tokenize(body + " " + " ".join(tags))))
            token_set = "|".join(tokens)
            tags_json = json.dumps(tags, ensure_ascii=False)

            c.execute(
                """
                INSERT INTO memories(
                    memory_id, user_id, agent_role, project_id, type, visibility, scope, source,
                    tags_json, content, canonical_path, ts_ms, updated_at_ms, token_set
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    memory_id,
                    user_id,
                    agent_role,
                    project_id,
                    payload["type"],
                    visibility,
                    payload.get("scope"),
                    payload.get("source"),
                    tags_json,
                    body,
                    canonical_path,
                    ts_ms,
                    ts_ms,
                    token_set,
                ),
            )
            if dedupe_key:
                c.execute(
                    "INSERT INTO idempotency(dedupe_key, memory_id, created_at_ms) VALUES (?, ?, ?)",
                    (dedupe_key, memory_id, ts_ms),
                )
            self.conn.commit()

            return {
                "memory_id": memory_id,
                "canonical_path": canonical_path,
                "ts": iso_utc(ts_ms),
            }, False

    def search_by_project(
        self,
        project_id: str,
        query: str,
        visibility: Optional[str],
        limit: int,
        time_range: Optional[str],
        include_content: bool = False,
    ) -> Dict[str, Any]:
        trace_id = str(uuid.uuid4())
        now = now_ms()
        min_ts = 0
        if time_range:
            # Supports: 7d, 30d, 12h
            m = re.match(r"^(\d+)([dh])$", time_range)
            if m:
                num = int(m.group(1))
                unit = m.group(2)
                delta_ms = num * (24 * 3600 * 1000 if unit == "d" else 3600 * 1000)
                min_ts = max(0, now - delta_ms)

        c = self.conn.cursor()
        rows = c.execute(
            "SELECT * FROM memories WHERE project_id = ? AND ts_ms >= ? ORDER BY ts_ms DESC LIMIT 2000",
            (project_id, min_ts),
        ).fetchall()

        q_tokens = set(tokenize(query or ""))
        hits = []
        for r in rows:
            vis = r["visibility"]
            if visibility and visibility != "both":
                if vis != "both" and vis != visibility:
                    continue

            content = r["content"]
            tokens = set((r["token_set"] or "").split("|")) if r["token_set"] else set()
            overlap = len(q_tokens & tokens)
            semantic = overlap / max(len(q_tokens), 1)

            keyword = 0.0
            if query:
                q = query.lower()
                if q in content.lower():
                    keyword = 1.0
                elif overlap > 0:
                    keyword = min(0.8, overlap / max(len(q_tokens), 1))

            age_hours = max((now - r["ts_ms"]) / (3600 * 1000), 0)
            recency = 1 / (1 + age_hours / 24)

            score = semantic * 0.7 + keyword * 0.2 + recency * 0.1
            reasons = []
            if semantic > 0:
                reasons.append("semantic")
            if keyword > 0:
                reasons.append("keyword")
            if recency > 0.4:
                reasons.append("recency")
            if not reasons:
                continue

            hit = {
                "memory_id": r["memory_id"],
                "project_id": r["project_id"],
                "agent_role": r["agent_role"],
                "type": r["type"],
                "visibility": r["visibility"],
                "snippet": make_snippet(content, 300),
                "tags": json.loads(r["tags_json"] or "[]"),
                "canonical_path": r["canonical_path"],
                "ts": iso_utc(r["ts_ms"]),
                "score": round(score, 6),
                "score_breakdown": {
                    "formula": "semantic*0.7 + keyword*0.2 + recency*0.1",
                    "semantic": round(semantic, 6),
                    "keyword": round(keyword, 6),
                    "recency": round(recency, 6),
                },
            }
            if include_content:
                hit["content"] = content
            hits.append(hit)

        hits.sort(key=lambda x: (x["score"], x["ts"]), reverse=True)
        hits = hits[: max(1, min(limit, 200))]

        why_hit = [
            {
                "memory_id": h["memory_id"],
                "reasons": [
                    k
                    for k, v in (
                        ("semantic", h["score_breakdown"]["semantic"]),
                        ("keyword", h["score_breakdown"]["keyword"]),
                        ("recency", h["score_breakdown"]["recency"]),
                    )
                    if v > 0
                ],
                "score_breakdown": h["score_breakdown"],
            }
            for h in hits
        ]

        searched_paths = sorted({
            Path(h["canonical_path"]).parent.as_posix()
            for h in hits
        })

        return {
            "hits": hits,
            "why_hit": why_hit,
            "applied_filters": {
                "project_id": project_id,
                "query": query,
                "visibility": visibility or "both",
                "limit": limit,
                "time_range": time_range,
                "include_content": include_content,
            },
            "searched_paths": searched_paths,
            "engine_trace_id": trace_id,
        }

    def pull_updated(
        self,
        updated_since: int,
        project_id: Optional[str],
        agent_role: Optional[str],
        limit: int,
    ) -> Dict[str, Any]:
        trace_id = str(uuid.uuid4())
        args: List[Any] = [updated_since]
        conds = ["updated_at_ms > ?"]
        if project_id:
            conds.append("project_id = ?")
            args.append(project_id)
        if agent_role:
            conds.append("agent_role = ?")
            args.append(agent_role)

        where_sql = " AND ".join(conds)
        sql = f"SELECT * FROM memories WHERE {where_sql} ORDER BY updated_at_ms ASC LIMIT ?"
        args.append(max(1, min(limit, 500)))

        c = self.conn.cursor()
        rows = c.execute(sql, tuple(args)).fetchall()

        memories = []
        next_cursor = updated_since
        for r in rows:
            memories.append(
                {
                    "memory_id": r["memory_id"],
                    "user_id": r["user_id"],
                    "agent_role": r["agent_role"],
                    "project_id": r["project_id"],
                    "type": r["type"],
                    "visibility": r["visibility"],
                    "scope": r["scope"],
                    "source": r["source"],
                    "tags": json.loads(r["tags_json"] or "[]"),
                    "content": r["content"],
                    "canonical_path": r["canonical_path"],
                    "ts": iso_utc(r["ts_ms"]),
                    "updated_at": iso_utc(r["updated_at_ms"]),
                }
            )
            next_cursor = max(next_cursor, r["updated_at_ms"])

        return {
            "memories": memories,
            "next_cursor": next_cursor,
            "engine_trace_id": trace_id,
        }


class AppHandler(BaseHTTPRequestHandler):
    store: MemoryStore = None  # type: ignore
    memory_api_token: Optional[str] = None

    def _send_json(self, status: int, data: Dict[str, Any]) -> None:
        b = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _parse_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("invalid JSON body")

    def _is_post_authorized(self) -> bool:
        if not self.memory_api_token:
            return True
        auth = self.headers.get("Authorization", "")
        prefix = "Bearer "
        if not auth.startswith(prefix):
            return False
        token = auth[len(prefix) :]
        return hmac.compare_digest(token, self.memory_api_token)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/memories":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        if not self._is_post_authorized():
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return

        try:
            payload = self._parse_json_body()
            required = ["user_id", "agent_role", "type", "content"]
            missing = [k for k in required if payload.get(k) in (None, "")]
            if missing:
                raise ValueError(f"missing required fields: {', '.join(missing)}")

            result, deduped = self.store.create_memory(payload)
            self._send_json(HTTPStatus.OK, {**result, "deduped": deduped})
        except ValueError as e:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
        except Exception as e:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"internal error: {e}"})

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        q = parse_qs(parsed.query)

        if parsed.path == "/memories:searchByProject":
            try:
                project_id = (q.get("project_id") or [None])[0]
                if not project_id:
                    raise ValueError("project_id is required")
                query = (q.get("query") or [""])[0]
                visibility = (q.get("visibility") or [None])[0]
                if visibility and visibility not in {"im", "coding", "both"}:
                    raise ValueError("visibility must be one of: im, coding, both")
                limit = int((q.get("limit") or ["20"])[0])
                time_range = (q.get("time_range") or [None])[0]
                include_content = (q.get("include_content") or ["0"])[0] in {"1", "true", "True"}

                resp = self.store.search_by_project(
                    project_id, query, visibility, limit, time_range, include_content=include_content
                )
                self._send_json(HTTPStatus.OK, resp)
            except ValueError as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            return

        if parsed.path == "/memories":
            updated_since = (q.get("updated_since") or [None])[0]
            if updated_since is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "updated_since is required for GET /memories"})
                return
            try:
                us = int(updated_since)
                project_id = (q.get("project_id") or [None])[0]
                agent_role = (q.get("agent_role") or [None])[0]
                if agent_role and not self.store.validate_role(agent_role):
                    raise ValueError("agent_role is not in allowlist")
                limit = int((q.get("limit") or ["100"])[0])
                resp = self.store.pull_updated(us, project_id, agent_role, limit)
                self._send_json(HTTPStatus.OK, resp)
            except ValueError as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            return

        if parsed.path == "/health":
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})


def load_role_allowlist() -> List[str]:
    raw = os.getenv("AGENT_ROLE_ALLOWLIST", "im,coding")
    roles = [r.strip() for r in raw.split(",") if r.strip()]
    if not roles:
        roles = ["im", "coding"]
    return roles


def main() -> None:
    data_root = os.getenv("MEMORY_DATA_ROOT", "./data/memory_store")
    db_path = os.getenv("MEMORY_DB_PATH", "./data/memory_store/index.db")
    memory_api_token = os.getenv("MEMORY_API_TOKEN", "").strip()
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8080"))

    store = MemoryStore(data_root, db_path, load_role_allowlist())
    AppHandler.store = store
    AppHandler.memory_api_token = memory_api_token or None

    server = ThreadingHTTPServer((host, port), AppHandler)
    print(f"Memory API listening on http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
