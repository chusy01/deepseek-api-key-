"""DeepSeek Key Guard：本地 API 网关 + 按 Key 用量/预算管理。

不依赖第三方库，Python 3.9+ 即可运行。
"""

from __future__ import annotations

import argparse
import csv
import gzip
import http.client
import http.server
import io
import json
import logging
import logging.handlers
import os
import re
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import billing
from db import Store

VERSION = "1.0.0"
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
LOGGER_NAME = "deepseek.keyguard"

DEFAULT_CONFIG: Dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 8787,
    "upstream_base": "https://api.deepseek.com",
    "upstream_timeout": 300,
    "max_body_bytes": 64 * 1024 * 1024,
    "open_browser": False,
}

PROXY_POST_ROUTES = {
    "/v1/chat/completions": "/chat/completions",
    "/chat/completions": "/chat/completions",
    "/v1/completions": "/completions",
    "/completions": "/completions",
    "/v1/responses": "/responses",
    "/responses": "/responses",
}

MODEL_GET_ROUTES = {
    "/v1/models",
    "/models",
    "/anthropic/v1/models",
    "/anthropic/models",
    "/v1/v1/models",
}

ANTHROPIC_POST_ROUTES = {
    "/v1/messages": "/anthropic/v1/messages",
    "/anthropic/v1/messages": "/anthropic/v1/messages",
    "/v1/v1/messages": "/anthropic/v1/messages",
}

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
}

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def get_logger() -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        logger.propagate = False
        stream = logging.StreamHandler()
        stream.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-5s  %(message)s"))
        logger.addHandler(stream)
    return logger


def setup_file_logging(log_path: Path) -> None:
    logger = get_logger()
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            str(log_path), maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s  %(levelname)-5s  %(message)s")
        )
        logger.addHandler(handler)
    except OSError:
        logger.warning("无法写入日志文件，将只输出到控制台")


def mask_secret(secret: str, prefix: int = 3, suffix: int = 4) -> str:
    secret = secret or ""
    if len(secret) <= prefix + suffix:
        return "•" * max(6, len(secret))
    return secret[:prefix] + "•" * 8 + secret[-suffix:]


def fmt_yuan(micros: int) -> str:
    yuan = (micros or 0) / 1_000_000.0
    if yuan == 0:
        return "¥0"
    if abs(yuan) < 0.01:
        return "¥%.4f" % yuan
    return "¥%.2f" % yuan


def public_key_view(key: Dict[str, Any], include_local: bool = True) -> Dict[str, Any]:
    """去掉上游密钥，绝不把 upstream_key 返回给浏览器。"""
    view = {
        "id": key["id"],
        "name": key.get("name", ""),
        "budget_micros": int(key.get("budget_micros") or 0),
        "budget_period": key.get("budget_period", "total"),
        "enabled": bool(key.get("enabled")),
        "note": key.get("note", ""),
        "created_at": key.get("created_at"),
        "updated_at": key.get("updated_at"),
        "reset_at": key.get("reset_at", 0),
        "upstream_masked": mask_secret(key.get("upstream_key", "")),
    }
    if include_local:
        local = key.get("local_key", "")
        view["local_key"] = local
        view["local_key_masked"] = mask_secret(local, prefix=9, suffix=4)
    for field in (
        "period_start",
        "period_end",
        "spent_micros",
        "remaining_micros",
        "percent",
        "status",
        "request_count",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "last_used",
    ):
        if field in key:
            view[field] = key[field]
    return view


class HTTPProblem(Exception):
    def __init__(self, status: int, message: str, code: str = "bad_request"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


class GatewayApp:
    def __init__(self, config: Dict[str, Any], store: Store, logger: Optional[logging.Logger] = None):
        self.config = config
        self.store = store
        self.logger = logger or get_logger()
        self.static_dir = Path(config.get("static_dir") or STATIC_DIR)
        self.budget_lock = threading.Lock()
        self.inflight: Dict[int, int] = {}
        self._balance_cache: Dict[str, Any] = {"ts": 0.0, "key_id": None, "payload": None}
        self._balance_lock = threading.Lock()
        self.actual_port = int(config.get("port") or 8787)

    @property
    def upstream_base(self) -> str:
        return str(self.config.get("upstream_base") or "https://api.deepseek.com").rstrip("/")

    def display_url(self) -> str:
        host = str(self.config.get("host") or "127.0.0.1")
        if host in ("0.0.0.0", "::", "[::]"):
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = "[%s]" % host
        return "http://%s:%d" % (host, self.actual_port)

    def allowed_hosts(self) -> set:
        hosts = {"127.0.0.1", "localhost", "::1"}
        configured = str(self.config.get("host") or "")
        if configured and configured not in ("0.0.0.0", "::", "[::]"):
            hosts.add(configured.strip("[]").lower())
        return hosts

    def pricing(self) -> Dict[str, Any]:
        return self.store.get_pricing()

    # ------------------------------------------------------------- balance
    def account_balance(self, force: bool = False) -> Dict[str, Any]:
        key = self.store.first_enabled_key()
        if not key:
            return {"ok": False, "error": "还没有启用中的 API Key"}
        now = time.time()
        with self._balance_lock:
            cached = self._balance_cache
            if (
                not force
                and cached.get("payload")
                and cached.get("key_id") == key["id"]
                and now - float(cached.get("ts") or 0) < 30
            ):
                return cached["payload"]

        url = self.upstream_base + "/user/balance"
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": "Bearer " + key["upstream_key"],
                "Accept": "application/json",
                "User-Agent": "DeepSeek-KeyGuard/" + VERSION,
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                body = response.read(1024 * 1024)
            payload = json.loads(body.decode("utf-8"))
            infos = payload.get("balance_infos") or []
            if not isinstance(infos, list) or not infos:
                raise ValueError("上游未返回余额信息")
            info = next(
                (item for item in infos if str(item.get("currency", "")).upper() == "CNY"),
                infos[0],
            )
            result = {
                "ok": True,
                "is_available": bool(payload.get("is_available", True)),
                "currency": info.get("currency", "CNY"),
                "total_balance": info.get("total_balance", "0"),
                "granted_balance": info.get("granted_balance", "0"),
                "topped_up_balance": info.get("topped_up_balance", "0"),
                "key_name": key["name"],
                "fetched_at": now,
            }
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                message = "上游拒绝访问（HTTP %d），请检查 DeepSeek Key 是否有效" % exc.code
            else:
                message = "上游返回 HTTP %d，暂时无法读取余额" % exc.code
            result = {"ok": False, "error": message}
        except (urllib.error.URLError, socket.timeout, TimeoutError):
            result = {"ok": False, "error": "连接 DeepSeek 超时或网络不可用"}
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            result = {"ok": False, "error": "上游余额数据格式异常"}
        except Exception as exc:  # noqa: BLE001 - 管理接口不应因网络问题崩溃
            self.logger.warning("读取余额失败: %s", exc.__class__.__name__)
            result = {"ok": False, "error": "读取余额失败，请稍后重试"}

        with self._balance_lock:
            self._balance_cache = {"ts": now, "key_id": key["id"], "payload": result}
        return result

    # --------------------------------------------------------------- proxy
    def begin_budget(self, key: Dict[str, Any], estimated_micros: int, now: float) -> Tuple[bool, int, Dict[str, Any]]:
        """预算检查并预留输入费用。返回 (是否放行, 预留额, 周期信息)。"""
        budget = int(key.get("budget_micros") or 0)
        start = billing.period_start(key["budget_period"], now, key.get("reset_at", 0))
        info = {
            "budget_micros": budget,
            "period_start": start,
            "period_end": billing.period_end(key["budget_period"], now),
        }
        if budget <= 0:
            return True, 0, info
        with self.budget_lock:
            spent = self.store.spend_since(key["id"], start)
            reserved = self.inflight.get(key["id"], 0)
            info["spent_micros"] = spent
            if spent + reserved + max(0, estimated_micros) >= budget:
                return False, 0, info
            self.inflight[key["id"]] = reserved + max(0, estimated_micros)
            return True, max(0, estimated_micros), info

    def end_budget(self, key_id: int, reserve: int) -> None:
        if reserve <= 0:
            return
        with self.budget_lock:
            current = self.inflight.get(key_id, 0) - reserve
            if current > 0:
                self.inflight[key_id] = current
            else:
                self.inflight.pop(key_id, None)

    def record(
        self,
        key: Dict[str, Any],
        endpoint: str,
        model: str,
        status: str,
        status_code: Optional[int],
        started: float,
        streamed: bool = False,
        usage: Optional[Dict[str, int]] = None,
        cost_micros: int = 0,
        price_note: str = "",
        error: str = "",
    ) -> None:
        usage = usage or {}
        try:
            self.store.add_usage(
                key_id=key.get("id"),
                key_name=key.get("name", ""),
                model=model or "",
                endpoint=endpoint,
                prompt_tokens=usage.get("prompt_tokens", 0),
                completion_tokens=usage.get("completion_tokens", 0),
                cache_hit_tokens=usage.get("cache_hit_tokens", 0),
                cache_miss_tokens=usage.get("cache_miss_tokens", 0),
                total_tokens=usage.get("total_tokens", 0),
                cost_micros=cost_micros,
                currency="CNY",
                status_code=status_code,
                status=status,
                streamed=streamed,
                duration_ms=int((time.time() - started) * 1000),
                error=error,
                price_note=price_note,
                created_at=started,
            )
        except Exception as exc:  # noqa: BLE001 - 记账失败不能影响已经返回的响应
            self.logger.exception("写入用量记录失败: %s", exc)
            return
        self.logger.info(
            "key=%s model=%s status=%s cost=%s tokens=%s/%s %dms",
            key.get("name", "?"),
            model or "?",
            status,
            fmt_yuan(cost_micros),
            usage.get("prompt_tokens", 0),
            usage.get("completion_tokens", 0),
            int((time.time() - started) * 1000),
        )


class StreamCollector:
    """从 SSE 行中提取 usage 和文本长度，用于 usage 缺失时估算。"""

    def __init__(self):
        self.usage: Optional[Dict[str, int]] = None
        self.model = ""
        self.text_bytes = 0
        self.raw_bytes = 0
        self.done = False

    def feed(self, line: bytes) -> None:
        self.raw_bytes += len(line)
        text = line.decode("utf-8", "replace").strip()
        if not text.startswith("data:"):
            return
        data = text[5:].strip()
        if not data:
            return
        if data == "[DONE]":
            self.done = True
            return
        try:
            obj = json.loads(data)
        except (ValueError, TypeError):
            return
        if not isinstance(obj, dict):
            return
        usage = billing.normalize_usage(obj)
        if usage:
            if obj.get("type") == "message_delta" and self.usage:
                raw_usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
                # 标准 Anthropic 的 message_delta 只带 output_tokens；
                # DeepSeek 兼容层可能带完整用量。只有存在输入字段时才整体替换。
                if "input_tokens" not in raw_usage and "prompt_tokens" not in raw_usage:
                    merged = dict(self.usage)
                    merged["completion_tokens"] = usage["completion_tokens"]
                    merged["total_tokens"] = merged["prompt_tokens"] + usage["completion_tokens"]
                    usage = merged
            self.usage = usage
        message = obj.get("message")
        if isinstance(message, dict) and isinstance(message.get("model"), str):
            self.model = message["model"]
        if isinstance(obj.get("model"), str) and obj["model"]:
            self.model = obj["model"]
        if obj.get("type") in ("message_stop", "response.completed"):
            self.done = True
        self._count_text(obj)

    def _count_bytes(self, value: Any) -> None:
        if isinstance(value, str):
            self.text_bytes += len(value.encode("utf-8", "replace"))

    def _count_tool_calls(self, tool_calls: Any) -> None:
        if not isinstance(tool_calls, list):
            return
        for call in tool_calls:
            if isinstance(call, dict):
                function = call.get("function")
                if isinstance(function, dict):
                    self._count_bytes(function.get("arguments"))
                    self._count_bytes(function.get("name"))

    def _count_text(self, obj: Dict[str, Any]) -> None:
        choices = obj.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                for key in ("delta", "message"):
                    part = choice.get(key)
                    if isinstance(part, dict):
                        self._count_bytes(part.get("content"))
                        self._count_bytes(part.get("reasoning_content"))
                        self._count_tool_calls(part.get("tool_calls"))
        # Responses API 的流式事件
        if obj.get("type") == "response.output_text.delta":
            self._count_bytes(obj.get("delta"))
        # Anthropic Messages 流式事件
        if obj.get("type") == "content_block_delta":
            delta = obj.get("delta")
            if isinstance(delta, dict):
                self._count_bytes(delta.get("text"))
                self._count_bytes(delta.get("thinking"))
                self._count_bytes(delta.get("partial_json"))
        if obj.get("type") == "content_block_start":
            block = obj.get("content_block")
            if isinstance(block, dict):
                self._count_bytes(block.get("text"))
                self._count_bytes(block.get("thinking"))
                if block.get("type") == "tool_use" and block.get("input") is not None:
                    self._count_bytes(json.dumps(block["input"], ensure_ascii=False))
        response = obj.get("response")
        if isinstance(response, dict):
            for item in response.get("output") or []:
                if not isinstance(item, dict):
                    continue
                for content in item.get("content") or []:
                    if isinstance(content, dict):
                        self._count_bytes(content.get("text"))


def extract_completion_bytes(payload: Any) -> int:
    """非流式响应里 assistant 文本的 UTF-8 字节数。"""
    if not isinstance(payload, dict):
        return 0
    total = 0

    def add(value: Any) -> None:
        nonlocal total
        if isinstance(value, str):
            total += len(value.encode("utf-8", "replace"))

    for choice in payload.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if isinstance(message, dict):
            add(message.get("content"))
            add(message.get("reasoning_content"))
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict) and isinstance(call.get("function"), dict):
                    add(call["function"].get("arguments"))
        add(choice.get("text"))
    for item in payload.get("output") or []:
        if not isinstance(item, dict):
            continue
        for content in item.get("content") or []:
            if isinstance(content, dict):
                add(content.get("text"))
    # Anthropic Messages 响应
    for block in payload.get("content") or []:
        if not isinstance(block, dict):
            continue
        add(block.get("text"))
        add(block.get("thinking"))
        if block.get("type") == "tool_use" and block.get("input") is not None:
            add(json.dumps(block["input"], ensure_ascii=False))
    return total


def estimated_usage(request_body: bytes, completion_bytes: int) -> Dict[str, int]:
    prompt = max(1, len(request_body) // 3 + 32)
    completion = max(0, completion_bytes // 3)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_hit_tokens": 0,
        "cache_miss_tokens": prompt,
        "total_tokens": prompt + completion,
    }


def json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def extract_error_message(raw: bytes, fallback: str = "") -> str:
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict) and error.get("message"):
                return str(error["message"])[:500]
            if isinstance(error, str):
                return error[:500]
            if payload.get("message"):
                return str(payload["message"])[:500]
    except (ValueError, TypeError):
        pass
    text = raw.decode("utf-8", "replace").strip()
    return (text or fallback)[:500]


class GatewayHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DeepSeekKeyGuard/" + VERSION
    gateway: GatewayApp

    # ---------------------------------------------------------- primitives
    def _reset_response_state(self) -> None:
        self._response_started = False
        self._cors_enabled = False

    def _cors_headers(self) -> Dict[str, str]:
        """只给 /v1 代理接口加 CORS，管理 API 保持同源限制。

        Electron 客户端（如 Cherry Studio）可能在渲染进程里访问本地网关，
        预检请求需要正确放行 Authorization 等请求头。
        """
        if not getattr(self, "_cors_enabled", False):
            return {}
        origin = self.headers.get("Origin")
        if not origin:
            return {}
        requested = (self.headers.get("Access-Control-Request-Headers") or "").strip()
        headers = {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": requested
            or "Authorization, Content-Type, x-api-key, OpenAI-Beta",
            "Access-Control-Expose-Headers": "X-Request-Id, Retry-After",
            "Access-Control-Max-Age": "86400",
            "Vary": "Origin, Access-Control-Request-Headers",
        }
        if (self.headers.get("Access-Control-Request-Private-Network") or "").lower() == "true":
            headers["Access-Control-Allow-Private-Network"] = "true"
        return headers

    def _check_host(self) -> None:
        """阻止 DNS rebinding 用外部域名访问本地面板。"""
        if str(self.gateway.config.get("host") or "") in ("0.0.0.0", "::", "[::]"):
            return
        host = self.headers.get("Host") or ""
        if not host:
            return
        try:
            hostname = (urllib.parse.urlsplit("//" + host).hostname or "").lower()
        except ValueError:
            raise HTTPProblem(403, "Host 请求头无效", "forbidden")
        if hostname not in self.gateway.allowed_hosts():
            raise HTTPProblem(403, "Host 请求头不被允许，请使用 127.0.0.1 或 localhost 访问", "forbidden")

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str = "application/octet-stream",
        extra_headers: Optional[Dict[str, str]] = None,
        csp: bool = False,
    ) -> None:
        self._response_started = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if csp:
            self.send_header("Content-Security-Policy", CSP)
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        for name, value in self._cors_headers().items():
            self.send_header(name, value)
        self._security_headers()
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_json(
        self,
        status: int,
        payload: Any,
        extra_headers: Optional[Dict[str, str]] = None,
        csp: bool = False,
    ) -> None:
        self._send_bytes(
            status,
            json_bytes(payload),
            "application/json; charset=utf-8",
            extra_headers=extra_headers,
            csp=csp,
        )

    def _send_problem(
        self, status: int, message: str, code: str = "bad_request", typ: str = "invalid_request_error"
    ) -> None:
        self._send_json(status, {"error": {"message": message, "type": typ, "code": code}})

    def _read_body(self) -> bytes:
        max_bytes = int(self.gateway.config.get("max_body_bytes") or 64 * 1024 * 1024)
        transfer = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer:
            return self._read_chunked(max_bytes)
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length)
        except ValueError:
            raise HTTPProblem(400, "Content-Length 无效")
        if length < 0:
            raise HTTPProblem(400, "Content-Length 无效")
        if length > max_bytes:
            raise HTTPProblem(413, "请求体过大")
        data = self.rfile.read(length)
        if len(data) != length:
            raise HTTPProblem(400, "请求体读取不完整")
        return data

    def _read_chunked(self, max_bytes: int) -> bytes:
        chunks: List[bytes] = []
        total = 0
        while True:
            line = self.rfile.readline(65536)
            if not line:
                break
            size_part = line.strip().split(b";")[0]
            try:
                size = int(size_part, 16)
            except ValueError:
                raise HTTPProblem(400, "分块请求格式错误")
            if size == 0:
                while True:
                    trailer = self.rfile.readline(65536)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            total += size
            if total > max_bytes:
                raise HTTPProblem(413, "请求体过大")
            chunk = self.rfile.read(size)
            if len(chunk) != size:
                raise HTTPProblem(400, "请求体读取不完整")
            chunks.append(chunk)
            self.rfile.read(2)
        return b"".join(chunks)

    def _json_body(self, required: bool = True) -> Dict[str, Any]:
        raw = self._read_body()
        if not raw and not required:
            return {}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise HTTPProblem(400, "请求体必须是合法的 JSON")
        if not isinstance(payload, dict):
            raise HTTPProblem(400, "请求体必须是 JSON 对象")
        return payload

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = (self.headers.get("Host") or "").lower()
        try:
            netloc = urllib.parse.urlsplit(origin).netloc.lower()
        except ValueError:
            return False
        return bool(host) and netloc == host

    def _check_origin(self) -> None:
        if not self._same_origin():
            self._discard_body()
            raise HTTPProblem(403, "跨站请求已被拒绝", "forbidden")
        site = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if site == "cross-site":
            self._discard_body()
            raise HTTPProblem(403, "跨站请求已被拒绝", "forbidden")

    def _discard_body(self, limit: int = 2 * 1024 * 1024) -> None:
        """拒绝请求前尽量读完 Body，避免 Windows 上直接关闭连接产生 RST。"""
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return
        if 0 < length <= limit:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def _query_int(self, name: str, default: int, minimum: int, maximum: int) -> int:
        parsed = urllib.parse.urlsplit(self.path)
        values = urllib.parse.parse_qs(parsed.query)
        raw = (values.get(name) or [""])[0]
        if raw == "":
            return default
        try:
            value = int(raw)
        except ValueError:
            raise HTTPProblem(400, "参数 %s 必须是整数" % name)
        return max(minimum, min(maximum, value))

    def _query_str(self, name: str, default: str = "") -> str:
        parsed = urllib.parse.urlsplit(self.path)
        values = urllib.parse.parse_qs(parsed.query)
        return (values.get(name) or [default])[0]

    # ------------------------------------------------------------- lifecycle
    def do_GET(self) -> None:
        self._reset_response_state()
        try:
            self._check_host()
            self._handle_get()
        except HTTPProblem as exc:
            self._safe_problem(exc)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:  # noqa: BLE001
            self.gateway.logger.exception("处理 GET 请求失败")
            self._safe_problem(HTTPProblem(500, "服务器内部错误", "internal_error"))

    def do_POST(self) -> None:
        self._reset_response_state()
        try:
            self._check_host()
            self._handle_post()
        except HTTPProblem as exc:
            self._safe_problem(exc)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:  # noqa: BLE001
            self.gateway.logger.exception("处理 POST 请求失败")
            self._safe_problem(HTTPProblem(500, "服务器内部错误", "internal_error"))

    def do_PUT(self) -> None:
        self._reset_response_state()
        try:
            self._check_host()
            self._handle_put()
        except HTTPProblem as exc:
            self._safe_problem(exc)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:  # noqa: BLE001
            self.gateway.logger.exception("处理 PUT 请求失败")
            self._safe_problem(HTTPProblem(500, "服务器内部错误", "internal_error"))

    def do_DELETE(self) -> None:
        self._reset_response_state()
        try:
            self._check_host()
            self._handle_delete()
        except HTTPProblem as exc:
            self._safe_problem(exc)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:  # noqa: BLE001
            self.gateway.logger.exception("处理 DELETE 请求失败")
            self._safe_problem(HTTPProblem(500, "服务器内部错误", "internal_error"))

    def do_OPTIONS(self) -> None:
        self._reset_response_state()
        try:
            self._check_host()
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            if (
                path not in MODEL_GET_ROUTES
                and path not in PROXY_POST_ROUTES
                and path not in ANTHROPIC_POST_ROUTES
            ):
                raise HTTPProblem(404, "接口不存在", "not_found")
            self._cors_enabled = True
            self._response_started = True
            self.send_response(204)
            for name, value in self._cors_headers().items():
                self.send_header(name, value)
            self.send_header("Content-Length", "0")
            self.send_header("Allow", "GET, POST, OPTIONS")
            self._security_headers()
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
        except HTTPProblem as exc:
            self._safe_problem(exc)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:  # noqa: BLE001
            self.gateway.logger.exception("处理 OPTIONS 请求失败")
            self._safe_problem(HTTPProblem(500, "服务器内部错误", "internal_error"))

    def _safe_problem(self, exc: HTTPProblem) -> None:
        if self._response_started:
            self.close_connection = True
            return
        try:
            self._send_problem(exc.status, exc.message, exc.code)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def log_message(self, fmt: str, *args: Any) -> None:
        # 默认访问日志过于嘈杂，业务日志在 GatewayApp.record 中输出。
        return

    # ---------------------------------------------------------------- routes
    def _handle_get(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._serve_static("index.html", csp=True)
            return
        if path.startswith("/static/"):
            self._serve_static(path[len("/static/") :])
            return
        if path == "/favicon.ico":
            self._serve_static("favicon.svg")
            return
        if path == "/api/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "version": VERSION,
                    "time": time.time(),
                    "upstream": self.gateway.upstream_base,
                },
            )
            return
        if path == "/api/overview":
            self._api_overview()
            return
        if path == "/api/keys":
            self._api_list_keys()
            return
        if path == "/api/usage":
            self._api_usage()
            return
        if path == "/api/export.csv":
            self._api_export()
            return
        if path == "/api/settings":
            self._api_get_settings()
            return
        if path == "/api/balance":
            force = self._query_str("refresh") == "1"
            self._send_json(200, self.gateway.account_balance(force=force))
            return
        normalized = path.rstrip("/") or "/"
        if normalized in MODEL_GET_ROUTES:
            self._proxy_models()
            return
        raise HTTPProblem(404, "页面不存在", "not_found")

    def _handle_post(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path in PROXY_POST_ROUTES:
            self._proxy_post(PROXY_POST_ROUTES[path])
            return
        if path in ANTHROPIC_POST_ROUTES:
            self._proxy_post(ANTHROPIC_POST_ROUTES[path], anthropic=True)
            return
        if path.startswith("/api/"):
            self._check_origin()
        if path == "/api/keys":
            self._api_create_key()
            return
        match = re.fullmatch(r"/api/keys/(\d+)/(toggle|reset|test)", path)
        if match:
            key_id = int(match.group(1))
            action = match.group(2)
            if action == "toggle":
                self._api_toggle_key(key_id)
            elif action == "reset":
                self._api_reset_key(key_id)
            else:
                self._api_test_key(key_id)
            return
        raise HTTPProblem(404, "接口不存在", "not_found")

    def _handle_put(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path.startswith("/api/"):
            self._check_origin()
        if path == "/api/settings":
            self._api_save_settings()
            return
        match = re.fullmatch(r"/api/keys/(\d+)", path)
        if match:
            self._api_update_key(int(match.group(1)))
            return
        raise HTTPProblem(404, "接口不存在", "not_found")

    def _handle_delete(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path.startswith("/api/"):
            self._check_origin()
        match = re.fullmatch(r"/api/keys/(\d+)", path)
        if match:
            self._api_delete_key(int(match.group(1)))
            return
        raise HTTPProblem(404, "接口不存在", "not_found")

    # ---------------------------------------------------------------- static
    def _serve_static(self, relative: str, csp: bool = False) -> None:
        relative = urllib.parse.unquote(relative)
        if not relative or relative.startswith("/") or ".." in relative.replace("\\", "/").split("/"):
            raise HTTPProblem(404, "文件不存在", "not_found")
        base = os.path.abspath(str(self.gateway.static_dir))
        candidate = os.path.abspath(os.path.join(base, relative))
        try:
            if os.path.commonpath([base, candidate]) != base:
                raise HTTPProblem(404, "文件不存在", "not_found")
        except ValueError:
            raise HTTPProblem(404, "文件不存在", "not_found")
        if not os.path.isfile(candidate):
            raise HTTPProblem(404, "文件不存在", "not_found")
        try:
            with open(candidate, "rb") as handle:
                data = handle.read()
        except OSError:
            raise HTTPProblem(500, "读取静态文件失败", "internal_error")
        ext = os.path.splitext(candidate)[1].lower()
        content_type = MIME_TYPES.get(ext, "application/octet-stream")
        self._send_bytes(200, data, content_type, csp=csp)

    # ------------------------------------------------------------ admin api
    def _api_overview(self) -> None:
        now = time.time()
        days = self._query_int("days", 14, 7, 90)
        data = self.gateway.store.overview(now, days=days)
        upstream = {key["id"]: key for key in self.gateway.store.list_keys()}
        public_keys = []
        for item in data.get("keys", []):
            source = dict(item)
            source["upstream_key"] = (upstream.get(item["id"]) or {}).get("upstream_key", "")
            public_keys.append(public_key_view(source, include_local=False))
        data["keys"] = public_keys
        data["gateway"] = {
            "base_url": self.gateway.display_url() + "/v1",
            "version": VERSION,
            "currency": "CNY",
        }
        self._send_json(200, data)

    def _api_list_keys(self) -> None:
        keys = self.gateway.store.keys_with_stats()
        upstream = {key["id"]: key for key in self.gateway.store.list_keys()}
        views = []
        for item in keys:
            source = dict(item)
            source["upstream_key"] = (upstream.get(item["id"]) or {}).get("upstream_key", "")
            views.append(public_key_view(source, include_local=True))
        self._send_json(
            200,
            {
                "keys": views,
                "gateway": {
                    "base_url": self.gateway.display_url() + "/v1",
                    "dashboard": self.gateway.display_url(),
                },
            },
        )

    def _api_create_key(self) -> None:
        payload = self._json_body()
        name = self._clean_text(payload.get("name"), "名称", 1, 50)
        upstream = self._clean_upstream_key(payload.get("upstream_key"))
        budget = billing.parse_yuan_to_micros(payload.get("budget", 0))
        period = str(payload.get("budget_period") or "total")
        if period not in billing.PERIODS:
            raise HTTPProblem(400, "预算周期无效")
        note = self._clean_text(payload.get("note"), "备注", 0, 200, required=False)
        enabled = bool(payload.get("enabled", True))
        key = self.gateway.store.create_key(name, upstream, budget, period, enabled, note)
        self.gateway.logger.info("创建 Key: %s（预算 %s / %s）", name, fmt_yuan(budget), period)
        self._send_json(
            201,
            {"ok": True, "key": public_key_view(self._with_stats(key), include_local=True)},
        )

    def _api_update_key(self, key_id: int) -> None:
        existing = self.gateway.store.get_key(key_id)
        if not existing:
            raise HTTPProblem(404, "Key 不存在", "not_found")
        payload = self._json_body()
        fields: Dict[str, Any] = {}
        if "name" in payload:
            fields["name"] = self._clean_text(payload.get("name"), "名称", 1, 50)
        if "upstream_key" in payload and str(payload.get("upstream_key") or "").strip():
            fields["upstream_key"] = self._clean_upstream_key(payload.get("upstream_key"))
        if "budget" in payload:
            fields["budget_micros"] = billing.parse_yuan_to_micros(payload.get("budget"))
        if "budget_period" in payload:
            period = str(payload.get("budget_period") or "total")
            if period not in billing.PERIODS:
                raise HTTPProblem(400, "预算周期无效")
            fields["budget_period"] = period
        if "note" in payload:
            fields["note"] = self._clean_text(payload.get("note"), "备注", 0, 200, required=False)
        if "enabled" in payload:
            fields["enabled"] = bool(payload.get("enabled"))
        updated = self.gateway.store.update_key(key_id, fields)
        if not updated:
            raise HTTPProblem(404, "Key 不存在", "not_found")
        self._send_json(
            200,
            {"ok": True, "key": public_key_view(self._with_stats(updated), include_local=True)},
        )

    def _api_toggle_key(self, key_id: int) -> None:
        key = self.gateway.store.get_key(key_id)
        if not key:
            raise HTTPProblem(404, "Key 不存在", "not_found")
        updated = self.gateway.store.update_key(key_id, {"enabled": not bool(key["enabled"])})
        if not updated:
            raise HTTPProblem(404, "Key 不存在", "not_found")
        self._send_json(
            200,
            {"ok": True, "key": public_key_view(self._with_stats(updated), include_local=True)},
        )

    def _api_reset_key(self, key_id: int) -> None:
        key = self.gateway.store.get_key(key_id)
        if not key:
            raise HTTPProblem(404, "Key 不存在", "not_found")
        self.gateway.store.reset_usage(key_id)
        updated = self.gateway.store.get_key(key_id)
        self._send_json(
            200,
            {"ok": True, "key": public_key_view(self._with_stats(updated), include_local=True)},
        )

    def _api_delete_key(self, key_id: int) -> None:
        if not self.gateway.store.delete_key(key_id):
            raise HTTPProblem(404, "Key 不存在", "not_found")
        self._send_json(200, {"ok": True})

    def _api_test_key(self, key_id: int) -> None:
        key = self.gateway.store.get_key(key_id)
        if not key:
            raise HTTPProblem(404, "Key 不存在", "not_found")
        started = time.time()
        url = self.gateway.upstream_base + "/models"
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": "Bearer " + key["upstream_key"],
                "Accept": "application/json",
                "User-Agent": "DeepSeek-KeyGuard/" + VERSION,
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                response.read(2 * 1024 * 1024)
                elapsed = int((time.time() - started) * 1000)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "message": "连接成功，上游 Key 可用",
                        "latency_ms": elapsed,
                    },
                )
        except urllib.error.HTTPError as exc:
            elapsed = int((time.time() - started) * 1000)
            if exc.code in (401, 403):
                message = "上游拒绝了该 Key（HTTP %d）" % exc.code
            else:
                message = "上游返回 HTTP %d" % exc.code
            self._send_json(200, {"ok": False, "message": message, "latency_ms": elapsed})
        except (urllib.error.URLError, socket.timeout, TimeoutError):
            elapsed = int((time.time() - started) * 1000)
            self._send_json(
                200,
                {"ok": False, "message": "连接超时或网络不可用", "latency_ms": elapsed},
            )

    def _api_get_settings(self) -> None:
        pricing = self.gateway.pricing()
        self._send_json(
            200,
            {
                "pricing": pricing,
                "default_pricing": billing.default_pricing(),
                "pricing_doc_url": billing.PRICING_DOC_URL,
                "gateway": {
                    "base_url": self.gateway.display_url() + "/v1",
                    "dashboard": self.gateway.display_url(),
                    "upstream_base": self.gateway.upstream_base,
                    "version": VERSION,
                    "data_file": self.gateway.store.path,
                    "host": self.gateway.config.get("host"),
                    "port": self.gateway.actual_port,
                },
            },
        )

    def _api_save_settings(self) -> None:
        payload = self._json_body()
        pricing = payload.get("pricing")
        if pricing is None:
            raise HTTPProblem(400, "缺少 pricing")
        try:
            pricing["updated_at"] = billing.format_cst(time.time())
            saved = self.gateway.store.save_pricing(pricing)
        except (ValueError, TypeError) as exc:
            raise HTTPProblem(400, str(exc))
        self._send_json(200, {"ok": True, "pricing": saved})

    def _api_usage(self) -> None:
        key_id = self._query_int("key_id", 0, 0, 2**31)
        days = self._query_int("days", 30, 0, 3650)
        limit = self._query_int("limit", 20, 1, 100)
        offset = self._query_int("offset", 0, 0, 10**9)
        status = self._query_str("status")
        model = self._query_str("model")
        start = time.time() - days * 86400 if days > 0 else None
        result = self.gateway.store.usage_records(
            key_id=key_id or None,
            status=status or None,
            model=model or None,
            start=start,
            limit=limit,
            offset=offset,
        )
        self._send_json(
            200,
            {
                "total": result["total"],
                "records": result["records"],
                "limit": limit,
                "offset": offset,
            },
        )

    def _api_export(self) -> None:
        key_id = self._query_int("key_id", 0, 0, 2**31)
        days = self._query_int("days", 30, 0, 3650)
        status = self._query_str("status")
        model = self._query_str("model")
        start = time.time() - days * 86400 if days > 0 else None
        output = io.StringIO(newline="")
        output.write("\ufeff")
        writer = csv.writer(output)
        writer.writerow(
            [
                "时间",
                "密钥",
                "模型",
                "输入tokens",
                "输出tokens",
                "缓存命中tokens",
                "缓存未命中tokens",
                "总tokens",
                "费用(元)",
                "状态",
                "HTTP状态",
                "耗时(ms)",
                "流式",
                "备注",
            ]
        )
        offset = 0
        while True:
            page = self.gateway.store.usage_records(
                key_id=key_id or None,
                status=status or None,
                model=model or None,
                start=start,
                limit=5000,
                offset=offset,
            )
            records = page["records"]
            for record in records:
                writer.writerow(
                    [
                        billing.format_cst(record["created_at"]),
                        record["key_name"],
                        record["model"],
                        record["prompt_tokens"],
                        record["completion_tokens"],
                        record["cache_hit_tokens"],
                        record["cache_miss_tokens"],
                        record["total_tokens"],
                        "%.6f" % (record["cost_micros"] / 1_000_000.0),
                        record["status"],
                        record["status_code"] if record["status_code"] is not None else "",
                        record["duration_ms"] if record["duration_ms"] is not None else "",
                        "是" if record["streamed"] else "否",
                        record["price_note"] or record["error"] or "",
                    ]
                )
            offset += len(records)
            if not records or offset >= int(page["total"]):
                break
        data = output.getvalue().encode("utf-8")
        filename = "deepseek-usage-%s.csv" % time.strftime("%Y%m%d-%H%M%S")
        self._send_bytes(
            200,
            data,
            "text/csv; charset=utf-8",
            extra_headers={"Content-Disposition": 'attachment; filename="%s"' % filename},
        )

    def _with_stats(self, key: Dict[str, Any]) -> Dict[str, Any]:
        keys = self.gateway.store.keys_with_stats()
        for item in keys:
            if item["id"] == key["id"]:
                merged = dict(item)
                merged["upstream_key"] = key.get("upstream_key", "")
                return merged
        merged = dict(key)
        return merged

    def _clean_text(
        self, value: Any, label: str, minimum: int, maximum: int, required: bool = True
    ) -> str:
        text = str(value or "").strip()
        if required and len(text) < minimum:
            raise HTTPProblem(400, "%s不能为空" % label)
        if len(text) > maximum:
            raise HTTPProblem(400, "%s不能超过 %d 个字符" % (label, maximum))
        return text

    def _clean_upstream_key(self, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            raise HTTPProblem(400, "DeepSeek API Key 不能为空")
        if len(text) < 8 or len(text) > 500:
            raise HTTPProblem(400, "DeepSeek API Key 长度不正确")
        if any(ch.isspace() for ch in text):
            raise HTTPProblem(400, "DeepSeek API Key 不能包含空格")
        return text

    # ------------------------------------------------------------ proxy auth
    def _local_token(self) -> str:
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        x_api_key = (self.headers.get("x-api-key") or "").strip()
        return x_api_key

    def _authenticate(self) -> Dict[str, Any]:
        token = self._local_token()
        if not token:
            raise HTTPProblem(401, "缺少 API Key，请使用本工具生成的本地 Key", "invalid_api_key")
        key = self.gateway.store.get_key_by_token(token)
        if not key:
            raise HTTPProblem(401, "本地 API Key 无效", "invalid_api_key")
        return key

    # --------------------------------------------------------------- proxying
    def _upstream_connection(self, timeout: float) -> Tuple[http.client.HTTPConnection, str]:
        base = urllib.parse.urlsplit(self.gateway.upstream_base)
        if base.scheme not in ("http", "https") or not base.hostname:
            raise HTTPProblem(500, "上游地址配置错误", "configuration_error")
        port = base.port or (443 if base.scheme == "https" else 80)
        if base.scheme == "https":
            context = ssl.create_default_context()
            conn = http.client.HTTPSConnection(
                base.hostname, port, timeout=timeout, context=context
            )
        else:
            conn = http.client.HTTPConnection(base.hostname, port, timeout=timeout)
        return conn, base.path.rstrip("/")

    def _upstream_path(self, base_path: str, endpoint: str) -> str:
        path = base_path + endpoint
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.query:
            path += "?" + parsed.query
        return path or "/"

    def _anthropic_upstream_path(self, base_path: str) -> str:
        base = (base_path or "").rstrip("/")
        if base.endswith("/anthropic/v1"):
            path = base + "/messages"
        elif base.endswith("/anthropic"):
            path = base + "/v1/messages"
        elif base.endswith("/v1"):
            path = base[:-3].rstrip("/") + "/anthropic/v1/messages"
        else:
            path = base + "/anthropic/v1/messages"
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.query:
            path += "?" + parsed.query
        return path or "/anthropic/v1/messages"

    def _models_upstream_path(self, base_path: str) -> str:
        base = (base_path or "").rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3].rstrip("/")
        if base.endswith("/anthropic"):
            base = base[: -len("/anthropic")].rstrip("/")
        return (base + "/models") or "/models"

    def _proxy_post(self, endpoint: str, anthropic: bool = False) -> None:
        self._cors_enabled = True
        # 1. 先认证，避免无效请求占用上游额度。
        try:
            key = self._authenticate()
        except HTTPProblem as exc:
            self._send_problem(exc.status, exc.message, exc.code)
            return

        raw = self._read_body()
        started = time.time()
        if not key["enabled"]:
            message = "该 API Key 已被停用"
            self._record_blocked(key, endpoint, "", started, 403, "blocked_disabled", message)
            self._send_problem(403, message, "key_disabled", "permission_error")
            return

        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            self._send_problem(400, "请求体必须是合法的 JSON", "invalid_json")
            return
        if not isinstance(payload, dict):
            self._send_problem(400, "请求体必须是 JSON 对象", "invalid_json")
            return

        model = str(payload.get("model") or "")
        streamed = bool(payload.get("stream"))
        pricing = self.gateway.pricing()

        # 2. 预算检查 + 输入费用预留（并发保护）。
        estimated = billing.estimate_prompt_micros(len(raw), pricing, model, started)
        allowed, reserve, budget_info = self.gateway.begin_budget(key, estimated, started)
        if not allowed:
            spent = int(budget_info.get("spent_micros") or 0)
            budget = int(budget_info.get("budget_micros") or 0)
            reset = billing.next_reset_label(key["budget_period"], started)
            if spent >= budget:
                message = "该 Key 的预算已用完（已用 %s / 预算 %s）" % (
                    fmt_yuan(spent),
                    fmt_yuan(budget),
                )
            else:
                message = "该 Key 的剩余预算不足以覆盖本次请求的预估费用（已用 %s / 预算 %s）" % (
                    fmt_yuan(spent),
                    fmt_yuan(budget),
                )
            if reset:
                message += "，将在%s自动重置" % reset
            self._record_blocked(
                key, endpoint, model, started, 402, "blocked_budget", message, streamed
            )
            self._send_problem(402, message, "budget_exceeded", "insufficient_quota")
            return

        try:
            # 3. 流式请求补上 include_usage，确保能拿到 token 用量。
            if not anthropic and endpoint == "/chat/completions" and streamed:
                options = payload.get("stream_options")
                if isinstance(options, dict) and not options.get("include_usage"):
                    options["include_usage"] = True
                    raw = json_bytes(payload)
                elif options is None:
                    payload["stream_options"] = {"include_usage": True}
                    raw = json_bytes(payload)

            self._forward_post(
                key, endpoint, raw, payload, model, streamed, pricing, started,
                anthropic=anthropic,
            )
        finally:
            self.gateway.end_budget(key["id"], reserve)

    def _record_blocked(
        self,
        key: Dict[str, Any],
        endpoint: str,
        model: str,
        started: float,
        status_code: int,
        status: str,
        message: str,
        streamed: bool = False,
    ) -> None:
        self.gateway.record(
            key,
            endpoint,
            model,
            status,
            status_code,
            started,
            streamed=streamed,
            cost_micros=0,
            error=message,
        )

    def _forward_post(
        self,
        key: Dict[str, Any],
        endpoint: str,
        raw: bytes,
        payload: Dict[str, Any],
        model: str,
        streamed: bool,
        pricing: Dict[str, Any],
        started: float,
        anthropic: bool = False,
    ) -> None:
        timeout = float(self.gateway.config.get("upstream_timeout") or 300)
        conn: Optional[http.client.HTTPConnection] = None
        try:
            conn, base_path = self._upstream_connection(timeout)
            if anthropic:
                path = self._anthropic_upstream_path(base_path)
                headers = {
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream" if streamed else "application/json",
                    "Accept-Encoding": "identity",
                    "User-Agent": "DeepSeek-KeyGuard/" + VERSION,
                }
                if (self.headers.get("x-api-key") or "").strip() and not (
                    self.headers.get("Authorization") or ""
                ).strip():
                    headers["x-api-key"] = key["upstream_key"]
                else:
                    headers["Authorization"] = "Bearer " + key["upstream_key"]
                for name in ("anthropic-version", "anthropic-beta"):
                    value = self.headers.get(name)
                    if value:
                        headers[name] = value
            else:
                path = self._upstream_path(base_path, endpoint)
                headers = {
                    "Authorization": "Bearer " + key["upstream_key"],
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream" if streamed else "application/json",
                    "Accept-Encoding": "identity",
                    "User-Agent": "DeepSeek-KeyGuard/" + VERSION,
                }
            conn.request("POST", path, body=raw, headers=headers)
            upstream = conn.getresponse()
        except (socket.timeout, TimeoutError):
            self._fail_proxy(key, endpoint, model, started, 504, "连接 DeepSeek 超时")
            return
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            self.gateway.logger.warning("连接上游失败: %s", exc.__class__.__name__)
            self._fail_proxy(key, endpoint, model, started, 502, "无法连接 DeepSeek，请检查网络")
            return

        try:
            if upstream.status < 200 or upstream.status >= 300:
                self._handle_upstream_error(
                    key, endpoint, model, started, streamed, upstream
                )
                return
            content_type = upstream.getheader("Content-Type") or "application/json"
            is_sse = "text/event-stream" in content_type.lower()
            if streamed and is_sse:
                self._handle_stream(
                    key, endpoint, model, started, pricing, upstream, content_type
                )
            else:
                self._handle_nonstream(
                    key,
                    endpoint,
                    model,
                    started,
                    streamed,
                    pricing,
                    raw,
                    upstream,
                    content_type,
                )
        finally:
            try:
                upstream.close()
            except Exception:  # noqa: BLE001
                pass
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

    def _handle_upstream_error(
        self,
        key: Dict[str, Any],
        endpoint: str,
        model: str,
        started: float,
        streamed: bool,
        upstream: http.client.HTTPResponse,
    ) -> None:
        try:
            body = upstream.read(4 * 1024 * 1024)
        except (OSError, http.client.HTTPException):
            body = b""
        message = extract_error_message(body, "上游返回 HTTP %d" % upstream.status)
        self.gateway.record(
            key,
            endpoint,
            model,
            "upstream_error",
            upstream.status,
            started,
            streamed=streamed,
            cost_micros=0,
            error=message,
        )
        content_type = upstream.getheader("Content-Type") or "application/json; charset=utf-8"
        extra = {}
        request_id = upstream.getheader("X-Request-Id") or upstream.getheader("x-ds-trace-id")
        if request_id:
            extra["X-Request-Id"] = request_id
        retry_after = upstream.getheader("Retry-After")
        if retry_after:
            extra["Retry-After"] = retry_after
        if not body:
            body = json_bytes(
                {
                    "error": {
                        "message": message,
                        "type": "upstream_error",
                        "code": "upstream_http_%d" % upstream.status,
                    }
                }
            )
            content_type = "application/json; charset=utf-8"
        self._send_bytes(upstream.status, body, content_type, extra_headers=extra)

    def _handle_nonstream(
        self,
        key: Dict[str, Any],
        endpoint: str,
        model: str,
        started: float,
        streamed: bool,
        pricing: Dict[str, Any],
        request_body: bytes,
        upstream: http.client.HTTPResponse,
        content_type: str,
    ) -> None:
        try:
            body = upstream.read()
        except (OSError, http.client.HTTPException):
            self._fail_proxy(key, endpoint, model, started, 502, "读取 DeepSeek 响应失败")
            return
        encoding = (upstream.getheader("Content-Encoding") or "").lower()
        decoded_body = body
        if "gzip" in encoding:
            try:
                decoded_body = gzip.decompress(body)
            except OSError:
                decoded_body = body

        payload: Any = None
        try:
            payload = json.loads(decoded_body.decode("utf-8")) if decoded_body else None
        except (ValueError, UnicodeDecodeError):
            payload = None

        usage = billing.normalize_usage(payload)
        price_note = ""
        status = "success"
        if usage is None:
            usage = estimated_usage(request_body, extract_completion_bytes(payload))
            status = "estimated"
            price_note = "上游未返回 usage，费用按字符数估算"
        response_model = model
        if isinstance(payload, dict) and isinstance(payload.get("model"), str):
            response_model = payload["model"] or model
        cost_micros, fallback_note, _ = billing.calculate_cost(
            usage, pricing, response_model, started
        )
        notes = [item for item in (fallback_note, price_note) if item]
        self.gateway.record(
            key,
            endpoint,
            response_model,
            status,
            upstream.status,
            started,
            streamed=streamed,
            usage=usage,
            cost_micros=cost_micros,
            price_note="；".join(notes),
        )

        extra = {}
        request_id = upstream.getheader("X-Request-Id") or upstream.getheader("x-ds-trace-id")
        if request_id:
            extra["X-Request-Id"] = request_id
        self._send_bytes(upstream.status, decoded_body, content_type, extra_headers=extra)

    def _handle_stream(
        self,
        key: Dict[str, Any],
        endpoint: str,
        model: str,
        started: float,
        pricing: Dict[str, Any],
        upstream: http.client.HTTPResponse,
        content_type: str,
    ) -> None:
        collector = StreamCollector()
        client_closed = False
        upstream_failed = False
        self._start_stream(upstream.status, content_type)
        try:
            while True:
                try:
                    line = upstream.readline(1024 * 1024)
                except (OSError, http.client.HTTPException, socket.timeout):
                    upstream_failed = True
                    break
                if not line:
                    break
                collector.feed(line)
                try:
                    self._write_chunk(line)
                except (BrokenPipeError, ConnectionResetError):
                    client_closed = True
                    break
                if collector.done:
                    # 补上 SSE 事件末尾的空行，保证客户端能正确分发 [DONE]。
                    try:
                        self._write_chunk(b"\n")
                    except (BrokenPipeError, ConnectionResetError):
                        client_closed = True
                    break
        finally:
            try:
                upstream.close()
            except Exception:  # noqa: BLE001
                pass

        usage = collector.usage
        response_model = collector.model or model
        price_note = ""
        status = "success"
        if usage is None:
            usage = estimated_usage(b"", max(0, collector.text_bytes))
            # 输入 token 无法从 SSE 行中还原，使用 raw 行数做保守估算。
            prompt_estimate = max(1, collector.raw_bytes // 20 + 64)
            usage["prompt_tokens"] = prompt_estimate
            usage["cache_miss_tokens"] = prompt_estimate
            usage["total_tokens"] = prompt_estimate + usage["completion_tokens"]
            status = "estimated"
            price_note = "上游未返回 usage，费用按字符数估算"
        cost_micros, fallback_note, _ = billing.calculate_cost(
            usage, pricing, response_model, started
        )
        notes = [item for item in (fallback_note, price_note) if item]
        status_code = 200
        error = ""
        if client_closed:
            status = "client_closed"
            status_code = 499
            error = "客户端提前断开连接，用量按已接收内容估算"
            notes.append("客户端提前断开")
        elif upstream_failed:
            status = "gateway_error"
            status_code = 502
            error = "读取上游流式响应时发生错误"
        self.gateway.record(
            key,
            endpoint,
            response_model,
            status,
            status_code,
            started,
            streamed=True,
            usage=usage,
            cost_micros=cost_micros,
            price_note="；".join(notes),
            error=error,
        )
        # 先记账再发送终止块，避免客户端刚收到流结束就读不到用量记录。
        if not client_closed and not upstream_failed:
            try:
                self._write_chunk(b"")
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _start_stream(self, status: int, content_type: str) -> None:
        self._response_started = True
        self.send_response(status)
        self.send_header("Content-Type", content_type or "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("X-Accel-Buffering", "no")
        for name, value in self._cors_headers().items():
            self.send_header(name, value)
        self._security_headers()
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _write_chunk(self, data: bytes) -> None:
        if data:
            self.wfile.write(("%X\r\n" % len(data)).encode("ascii"))
            self.wfile.write(data)
            self.wfile.write(b"\r\n")
        else:
            self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _fail_proxy(
        self,
        key: Dict[str, Any],
        endpoint: str,
        model: str,
        started: float,
        status: int,
        message: str,
    ) -> None:
        self.gateway.record(
            key,
            endpoint,
            model,
            "gateway_error",
            status,
            started,
            cost_micros=0,
            error=message,
        )
        self._send_problem(status, message, "upstream_unavailable", "api_error")

    def _proxy_models(self) -> None:
        self._cors_enabled = True
        try:
            key = self._authenticate()
        except HTTPProblem as exc:
            self._send_problem(exc.status, exc.message, exc.code)
            return
        if not key["enabled"]:
            self._send_problem(403, "该 API Key 已被停用", "key_disabled", "permission_error")
            return
        timeout = float(self.gateway.config.get("upstream_timeout") or 300)
        conn: Optional[http.client.HTTPConnection] = None
        try:
            conn, base_path = self._upstream_connection(timeout)
            conn.request(
                "GET",
                self._models_upstream_path(base_path),
                headers={
                    "Authorization": "Bearer " + key["upstream_key"],
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                    "User-Agent": "DeepSeek-KeyGuard/" + VERSION,
                },
            )
            upstream = conn.getresponse()
            body = upstream.read(4 * 1024 * 1024)
            content_type = upstream.getheader("Content-Type") or "application/json"
            self._send_bytes(upstream.status, body, content_type)
        except (socket.timeout, TimeoutError):
            self._send_problem(504, "连接 DeepSeek 超时", "upstream_unavailable", "api_error")
        except (OSError, http.client.HTTPException, ssl.SSLError):
            self._send_problem(502, "无法连接 DeepSeek", "upstream_unavailable", "api_error")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass


def make_handler(app: GatewayApp):
    class BoundHandler(GatewayHandler):
        gateway = app

    return BoundHandler


def load_config(path: Path) -> Dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("config.json 读取失败：%s" % exc)
        if not isinstance(loaded, dict):
            raise RuntimeError("config.json 必须是 JSON 对象")
        config.update(loaded)
    else:
        try:
            path.write_text(
                json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        except OSError as exc:
            raise RuntimeError("无法写入 config.json：%s" % exc)
    try:
        config["port"] = int(config.get("port", 8787))
        config["upstream_timeout"] = float(config.get("upstream_timeout", 300))
        config["max_body_bytes"] = int(config.get("max_body_bytes", 64 * 1024 * 1024))
    except (TypeError, ValueError):
        raise RuntimeError("config.json 中的端口/超时/大小配置无效")
    if not (0 <= config["port"] <= 65535):
        raise RuntimeError("端口必须在 0-65535 之间")
    base = str(config.get("upstream_base") or "").rstrip("/")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RuntimeError("upstream_base 必须是以 http:// 或 https:// 开头的地址")
    config["upstream_base"] = base
    return config


def build_app(config: Dict[str, Any], db_path: Path) -> GatewayApp:
    store = Store(str(db_path))
    return GatewayApp(config, store)


def main(argv: Optional[List[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

    parser = argparse.ArgumentParser(description="DeepSeek Key Guard 本地网关")
    parser.add_argument("--config", default=str(BASE_DIR / "config.json"))
    parser.add_argument("--db", default="")
    parser.add_argument("--host", default="")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--open", action="store_true", help="启动后打开浏览器")
    args = parser.parse_args(argv)

    config_path = Path(args.config).resolve()
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print("启动失败：无法创建配置目录：%s" % exc)
        return 1
    try:
        config = load_config(config_path)
    except RuntimeError as exc:
        print("启动失败：%s" % exc)
        return 1
    if args.host:
        config["host"] = args.host
    if args.port is not None:
        config["port"] = args.port

    db_path = Path(args.db).resolve() if args.db else config_path.parent / "data.db"
    try:
        app = build_app(config, db_path)
    except (OSError, RuntimeError) as exc:
        print("初始化数据库失败：%s" % exc)
        return 1
    setup_file_logging(db_path.parent / "server.log")
    app.logger = get_logger()

    host = str(config.get("host") or "127.0.0.1")
    try:
        server = http.server.ThreadingHTTPServer(
            (host, int(config["port"])), make_handler(app)
        )
    except OSError as exc:
        if getattr(exc, "errno", None) in (98, 10048):
            print(
                "启动失败：端口 %s 已被占用。请关闭占用程序，或修改 config.json 中的 port。"
                % config["port"]
            )
        else:
            print("启动失败：%s" % exc)
        return 1
    server.daemon_threads = True
    app.actual_port = int(server.server_address[1])
    app.config["host"] = host
    app.config["port"] = app.actual_port

    display = app.display_url()
    print("")
    print("  DeepSeek Key Guard  v%s" % VERSION)
    print("  --------------------------------------------------")
    print("  管理后台 : %s" % display)
    print("  API Base : %s/v1" % display)
    print("  数据文件 : %s" % db_path)
    print("  上游地址 : %s" % app.upstream_base)
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("  警告     : 当前监听非本机地址，局域网内其他人也能访问，请谨慎。")
    print("  --------------------------------------------------")
    print("  请在后台创建本地 Key，然后把客户端的 Base URL 指向上面地址。")
    print("  按 Ctrl+C 停止。")
    print("")
    app.logger.info("服务启动 %s", display)

    if args.open:
        def open_browser() -> None:
            time.sleep(0.8)
            try:
                webbrowser.open(display)
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=open_browser, daemon=True).start()

    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        print("\n正在停止...")
    finally:
        server.shutdown()
        server.server_close()
        app.logger.info("服务已停止")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
