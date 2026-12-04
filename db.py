"""SQLite 持久化层：API Key、请求用量、计价设置。"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

import billing

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    local_key TEXT NOT NULL UNIQUE,
    upstream_key TEXT NOT NULL,
    budget_micros INTEGER NOT NULL DEFAULT 0,
    budget_period TEXT NOT NULL DEFAULT 'total',
    enabled INTEGER NOT NULL DEFAULT 1,
    note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    reset_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS usage_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_id INTEGER,
    key_name TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    endpoint TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
    cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost_micros INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'CNY',
    status_code INTEGER,
    status TEXT NOT NULL,
    streamed INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER,
    error TEXT NOT NULL DEFAULT '',
    price_note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    FOREIGN KEY (key_id) REFERENCES api_keys(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_usage_created ON usage_records(created_at);
CREATE INDEX IF NOT EXISTS idx_usage_key_created ON usage_records(key_id, created_at);
CREATE INDEX IF NOT EXISTS idx_usage_status ON usage_records(status);

CREATE TABLE IF NOT EXISTS settings (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

STATUS_GROUPS = {
    "ok": ("success", "estimated"),
    "blocked": ("blocked_budget", "blocked_disabled"),
    "error": ("upstream_error", "gateway_error", "client_closed"),
}


def _local_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, billing.CST).strftime("%Y-%m-%d")


class Store:
    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._write_lock = threading.RLock()
        self._init_db()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=20)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 20000")
        try:
            yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            conn.execute(
                "INSERT OR IGNORE INTO settings(name, value) VALUES (?, ?)",
                ("pricing", json.dumps(billing.default_pricing(), ensure_ascii=False)),
            )
            conn.commit()

    # ------------------------------------------------------------------ keys
    def create_key(
        self,
        name: str,
        upstream_key: str,
        budget_micros: int,
        budget_period: str,
        enabled: bool = True,
        note: str = "",
    ) -> Dict[str, Any]:
        now = time.time()
        with self._write_lock, self._connect() as conn:
            local_key = ""
            for _ in range(5):
                candidate = "sk-dsmon-" + secrets.token_hex(20)
                exists = conn.execute(
                    "SELECT 1 FROM api_keys WHERE local_key = ?", (candidate,)
                ).fetchone()
                if not exists:
                    local_key = candidate
                    break
            if not local_key:
                raise RuntimeError("无法生成本地 API Key")
            cursor = conn.execute(
                """INSERT INTO api_keys
                   (name, local_key, upstream_key, budget_micros, budget_period,
                    enabled, note, created_at, updated_at, reset_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                (
                    name,
                    local_key,
                    upstream_key,
                    int(budget_micros),
                    budget_period,
                    1 if enabled else 0,
                    note,
                    now,
                    now,
                ),
            )
            conn.commit()
            key_id = cursor.lastrowid
        key = self.get_key(key_id)
        if key is None:
            raise RuntimeError("创建 Key 后读取失败")
        return key

    def get_key(self, key_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM api_keys WHERE id = ?", (int(key_id),)).fetchone()
        return dict(row) if row else None

    def get_key_by_token(self, token: str) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM api_keys WHERE local_key = ?", (token,)
            ).fetchone()
        return dict(row) if row else None

    def list_keys(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM api_keys ORDER BY id DESC").fetchall()
        return [dict(row) for row in rows]

    def first_enabled_key(self) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM api_keys WHERE enabled = 1 ORDER BY id ASC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def update_key(self, key_id: int, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        allowed = {
            "name",
            "upstream_key",
            "budget_micros",
            "budget_period",
            "enabled",
            "note",
        }
        updates = []
        values: List[Any] = []
        for name, value in fields.items():
            if name not in allowed:
                continue
            if name == "enabled":
                value = 1 if value else 0
            updates.append("%s = ?" % name)
            values.append(value)
        if not updates:
            return self.get_key(key_id)
        updates.append("updated_at = ?")
        values.append(time.time())
        values.append(int(key_id))
        with self._write_lock, self._connect() as conn:
            cursor = conn.execute(
                "UPDATE api_keys SET %s WHERE id = ?" % ", ".join(updates), values
            )
            conn.commit()
            if cursor.rowcount == 0:
                return None
        return self.get_key(key_id)

    def delete_key(self, key_id: int) -> bool:
        with self._write_lock, self._connect() as conn:
            cursor = conn.execute("DELETE FROM api_keys WHERE id = ?", (int(key_id),))
            conn.commit()
            return cursor.rowcount > 0

    def reset_usage(self, key_id: int) -> bool:
        now = time.time()
        with self._write_lock, self._connect() as conn:
            cursor = conn.execute(
                "UPDATE api_keys SET reset_at = ?, updated_at = ? WHERE id = ?",
                (now, now, int(key_id)),
            )
            conn.commit()
            return cursor.rowcount > 0

    def spend_since(self, key_id: int, start: float) -> int:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COALESCE(SUM(cost_micros), 0) AS spent
                   FROM usage_records
                   WHERE key_id = ? AND created_at >= ?""",
                (int(key_id), float(start)),
            ).fetchone()
        return int(row["spent"] or 0)

    def keys_with_stats(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = time.time() if now is None else now
        keys = self.list_keys()
        if not keys:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT key_id, COUNT(*) AS request_count,
                          COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                          COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                          COALESCE(SUM(total_tokens), 0) AS total_tokens,
                          MAX(created_at) AS last_used
                   FROM usage_records
                   WHERE key_id IS NOT NULL
                   GROUP BY key_id"""
            ).fetchall()
        agg = {int(row["key_id"]): dict(row) for row in rows}

        result = []
        for key in keys:
            start = billing.period_start(key["budget_period"], now, key["reset_at"])
            spent = self.spend_since(key["id"], start)
            budget = int(key["budget_micros"] or 0)
            if not key["enabled"]:
                status = "disabled"
            elif budget > 0 and spent >= budget:
                status = "exceeded"
            else:
                status = "active"
            stats = agg.get(key["id"], {})
            percent = round(spent * 100.0 / budget, 1) if budget > 0 else 0.0
            result.append(
                {
                    "id": key["id"],
                    "name": key["name"],
                    "local_key": key["local_key"],
                    "budget_micros": budget,
                    "budget_period": key["budget_period"],
                    "enabled": bool(key["enabled"]),
                    "note": key["note"],
                    "created_at": key["created_at"],
                    "updated_at": key["updated_at"],
                    "reset_at": key["reset_at"],
                    "period_start": start,
                    "period_end": billing.period_end(key["budget_period"], now),
                    "spent_micros": spent,
                    "remaining_micros": max(0, budget - spent) if budget > 0 else None,
                    "percent": percent,
                    "status": status,
                    "request_count": int(stats.get("request_count") or 0),
                    "prompt_tokens": int(stats.get("prompt_tokens") or 0),
                    "completion_tokens": int(stats.get("completion_tokens") or 0),
                    "total_tokens": int(stats.get("total_tokens") or 0),
                    "last_used": stats.get("last_used"),
                }
            )
        return result

    # --------------------------------------------------------------- records
    def add_usage(self, **fields: Any) -> int:
        values = {
            "key_id": fields.get("key_id"),
            "key_name": str(fields.get("key_name") or ""),
            "model": str(fields.get("model") or ""),
            "endpoint": str(fields.get("endpoint") or ""),
            "prompt_tokens": max(0, int(fields.get("prompt_tokens") or 0)),
            "completion_tokens": max(0, int(fields.get("completion_tokens") or 0)),
            "cache_hit_tokens": max(0, int(fields.get("cache_hit_tokens") or 0)),
            "cache_miss_tokens": max(0, int(fields.get("cache_miss_tokens") or 0)),
            "total_tokens": max(0, int(fields.get("total_tokens") or 0)),
            "cost_micros": max(0, int(fields.get("cost_micros") or 0)),
            "currency": str(fields.get("currency") or "CNY"),
            "status_code": fields.get("status_code"),
            "status": str(fields.get("status") or "success"),
            "streamed": 1 if fields.get("streamed") else 0,
            "duration_ms": fields.get("duration_ms"),
            "error": str(fields.get("error") or "")[:2000],
            "price_note": str(fields.get("price_note") or "")[:500],
            "created_at": float(fields.get("created_at") or time.time()),
        }
        columns = ", ".join(values.keys())
        placeholders = ", ".join(["?"] * len(values))
        with self._write_lock, self._connect() as conn:
            try:
                cursor = conn.execute(
                    "INSERT INTO usage_records (%s) VALUES (%s)" % (columns, placeholders),
                    list(values.values()),
                )
            except sqlite3.IntegrityError:
                # Key 可能在请求进行中被删除，保留审计记录但解除外键引用。
                if values.get("key_id") is None:
                    raise
                values["key_id"] = None
                cursor = conn.execute(
                    "INSERT INTO usage_records (%s) VALUES (%s)" % (columns, placeholders),
                    list(values.values()),
                )
            conn.commit()
            return int(cursor.lastrowid)

    def _usage_query(
        self,
        key_id: Optional[int] = None,
        status: Optional[str] = None,
        model: Optional[str] = None,
        start: Optional[float] = None,
        end: Optional[float] = None,
    ) -> Tuple[str, List[Any]]:
        clauses = []
        values: List[Any] = []
        if key_id:
            clauses.append("key_id = ?")
            values.append(int(key_id))
        if status:
            group = STATUS_GROUPS.get(status)
            if group:
                clauses.append("status IN (%s)" % ", ".join(["?"] * len(group)))
                values.extend(group)
            else:
                clauses.append("status = ?")
                values.append(status)
        if model:
            clauses.append("model LIKE ?")
            values.append("%" + model + "%")
        if start is not None:
            clauses.append("created_at >= ?")
            values.append(float(start))
        if end is not None:
            clauses.append("created_at < ?")
            values.append(float(end))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, values

    def usage_records(
        self,
        key_id: Optional[int] = None,
        status: Optional[str] = None,
        model: Optional[str] = None,
        start: Optional[float] = None,
        end: Optional[float] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> Dict[str, Any]:
        where, values = self._usage_query(key_id, status, model, start, end)
        limit = max(1, min(int(limit), 5000))
        offset = max(0, int(offset))
        with self._connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS n FROM usage_records" + where, values
            ).fetchone()["n"]
            rows = conn.execute(
                "SELECT * FROM usage_records"
                + where
                + " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                values + [limit, offset],
            ).fetchall()
        return {"total": int(total), "records": [dict(row) for row in rows]}

    def recent_records(self, limit: int = 8) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM usage_records ORDER BY created_at DESC, id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    def overview(self, now: Optional[float] = None, days: int = 14) -> Dict[str, Any]:
        now = time.time() if now is None else now
        days = max(7, min(int(days), 90))
        local_now = datetime.fromtimestamp(now, billing.CST)
        today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        month_start = (
            local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        )
        keys = self.keys_with_stats(now)

        with self._connect() as conn:
            today = conn.execute(
                """SELECT COALESCE(SUM(cost_micros), 0) AS cost,
                          COUNT(*) AS requests,
                          COALESCE(SUM(CASE WHEN status IN
                            ('blocked_budget', 'blocked_disabled') THEN 1 ELSE 0 END), 0)
                            AS blocked
                   FROM usage_records WHERE created_at >= ?""",
                (today_start,),
            ).fetchone()
            month = conn.execute(
                "SELECT COALESCE(SUM(cost_micros), 0) AS cost FROM usage_records WHERE created_at >= ?",
                (month_start,),
            ).fetchone()
            total = conn.execute(
                "SELECT COALESCE(SUM(cost_micros), 0) AS cost, COUNT(*) AS requests FROM usage_records"
            ).fetchone()

            series_start = (
                local_now.replace(hour=0, minute=0, second=0, microsecond=0)
                - timedelta(days=days - 1)
            ).timestamp()
            rows = conn.execute(
                """SELECT created_at, cost_micros, status FROM usage_records
                   WHERE created_at >= ?""",
                (series_start,),
            ).fetchall()

        buckets: Dict[str, Dict[str, Any]] = {}
        for i in range(days):
            day = (local_now - timedelta(days=days - 1 - i)).strftime("%Y-%m-%d")
            buckets[day] = {"date": day, "cost_micros": 0, "requests": 0}
        for row in rows:
            day = _local_day(float(row["created_at"]))
            bucket = buckets.get(day)
            if bucket is None:
                continue
            bucket["cost_micros"] += int(row["cost_micros"] or 0)
            bucket["requests"] += 1

        return {
            "today": {
                "cost_micros": int(today["cost"] or 0),
                "requests": int(today["requests"] or 0),
                "blocked": int(today["blocked"] or 0),
            },
            "month": {"cost_micros": int(month["cost"] or 0)},
            "total": {
                "cost_micros": int(total["cost"] or 0),
                "requests": int(total["requests"] or 0),
            },
            "active_keys": sum(1 for key in keys if key["enabled"]),
            "exceeded_keys": sum(1 for key in keys if key["status"] == "exceeded"),
            "key_count": len(keys),
            "series": list(buckets.values()),
            "series_days": days,
            "keys": keys,
            "recent": self.recent_records(6),
            "now": now,
        }

    def count_records(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) AS n FROM usage_records").fetchone()["n"])

    # -------------------------------------------------------------- settings
    def get_setting(self, name: str, default: Any = None) -> Any:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE name = ?", (name,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except (TypeError, ValueError):
            return default

    def set_setting(self, name: str, value: Any) -> None:
        encoded = json.dumps(value, ensure_ascii=False)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """INSERT INTO settings(name, value) VALUES (?, ?)
                   ON CONFLICT(name) DO UPDATE SET value = excluded.value""",
                (name, encoded),
            )
            conn.commit()

    def get_pricing(self) -> Dict[str, Any]:
        try:
            return billing.normalize_pricing(self.get_setting("pricing"))
        except ValueError:
            return billing.default_pricing()

    def save_pricing(self, pricing: Dict[str, Any]) -> Dict[str, Any]:
        normalized = billing.normalize_pricing(pricing)
        self.set_setting("pricing", normalized)
        return normalized
