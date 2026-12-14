#!/usr/bin/env python3
"""agx2api — 面向服务器部署的多账号 Gemini 网页端 API 网关。

职责：
1. 管理多个 Gemini 网页端账号（Cookie 导入，见 `account_store.py`）。
2. 对外提供 OpenAI / Anthropic / Vertex AI / Gemini 兼容 HTTP API。
3. 签发与管理 API Key；一个 Key 可绑定一个或多个账号，也可自动使用全部可用账号。
4. 提供管理 API（账号导入 / 启停 / 刷新 / 删除，Key 创建 / 吊销，运行状态）。

默认监听 `0.0.0.0:10007`。所有上游协议复用 `vertex_gateway.py` 与 `agx_cli.py`。

用法：
    python3 -m server_gateway serve --host 0.0.0.0 --port 10007
    python3 -m server_gateway account import --file cookie.txt --label main
    python3 -m server_gateway key create --name client-a
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

import account_store as acct
import agx_cli as ga
import vertex_gateway as vg

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 10007
DEFAULT_CONCURRENCY = 1
DEFAULT_QUEUE_TIMEOUT = 600
DEFAULT_IMPORT_TIMEOUT = 180

_KEY_PREFIX = "agx_sk_"
_KEY_RECORD_FILE = "api_keys.json"
_SERVER_CONFIG_FILE = "server_config.json"
_CONSOLE_FILE = Path(__file__).with_name("console.html")


# ---------------------------------------------------------------------------
# 路径 / 配置
# ---------------------------------------------------------------------------

def server_dir() -> Path:
    d = ga.BASE_DIR / "server"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _config_path() -> Path:
    return server_dir() / _SERVER_CONFIG_FILE


def _new_admin_token() -> str:
    return "agxadm_" + secrets.token_urlsafe(32)


def default_server_config() -> dict[str, Any]:
    return {
        "host": DEFAULT_HOST,
        "port": DEFAULT_PORT,
        "public_base_url": "",
        "admin_token": _new_admin_token(),
        "per_account_concurrency": DEFAULT_CONCURRENCY,
        "queue_timeout": DEFAULT_QUEUE_TIMEOUT,
        "import_timeout": DEFAULT_IMPORT_TIMEOUT,
        "project": "agx-server",
        "location": "global",
        "api_version": "v1beta1",
        "default_model": "",
        "default_effort": "",
        "transport": "http",
        "feature_mode": "auto",
        "allow_unauth_upstream": False,
        "public_model_list": True,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _env_int(name: str, fallback: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else fallback
    except ValueError:
        return fallback


def load_server_config(*, create: bool = True) -> dict[str, Any]:
    path = _config_path()
    cfg = default_server_config()
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    # 环境变量覆盖（Docker / systemd 友好）
    if os.environ.get("AGX_SERVER_HOST", "").strip():
        cfg["host"] = os.environ["AGX_SERVER_HOST"].strip()
    if os.environ.get("AGX_SERVER_PORT", "").strip():
        cfg["port"] = _env_int("AGX_SERVER_PORT", int(cfg.get("port") or DEFAULT_PORT))
    if os.environ.get("AGX_ADMIN_TOKEN", "").strip():
        cfg["admin_token"] = os.environ["AGX_ADMIN_TOKEN"].strip()
    if os.environ.get("AGX_PUBLIC_BASE_URL", "").strip():
        cfg["public_base_url"] = os.environ["AGX_PUBLIC_BASE_URL"].strip().rstrip("/")
    if os.environ.get("AGX_ACCOUNT_CONCURRENCY", "").strip():
        cfg["per_account_concurrency"] = max(1, _env_int("AGX_ACCOUNT_CONCURRENCY", 1))
    if os.environ.get("AGX_PUBLIC_MODEL_LIST", "").strip():
        cfg["public_model_list"] = os.environ["AGX_PUBLIC_MODEL_LIST"].strip().lower() not in ("0", "false", "no", "off")
    if create and not path.exists():
        save_server_config(cfg)
    return cfg


def save_server_config(cfg: dict[str, Any]) -> None:
    ga.write_secret_file(_config_path(), json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")


def public_base_url(cfg: dict[str, Any]) -> str:
    configured = str(cfg.get("public_base_url") or "").strip().rstrip("/")
    if configured:
        return configured
    host = str(cfg.get("host") or DEFAULT_HOST).strip()
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return f"http://{host}:{int(cfg.get('port') or DEFAULT_PORT)}"


# ---------------------------------------------------------------------------
# API Key 存储
# ---------------------------------------------------------------------------

def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _mask_key(key: str) -> str:
    if len(key) <= 14:
        return key[:4] + "***"
    return f"{key[:10]}...{key[-4:]}"


class ApiKeyStore:
    """API Key 持久化；只保存 SHA-256 摘要与预览，完整 Key 仅在创建时返回一次。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._path = server_dir() / _KEY_RECORD_FILE

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("keys"), list):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {"keys": []}

    def _save(self, data: dict[str, Any]) -> None:
        ga.write_secret_file(self._path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

    def list_records(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._load().get("keys") or [])

    def list_public(self) -> list[dict[str, Any]]:
        out = []
        for rec in self.list_records():
            item = {k: v for k, v in rec.items() if k not in ("key_sha256", "key")}
            item["key_masked"] = rec.get("preview", "")
            item["revealable"] = bool(rec.get("key"))
            out.append(item)
        return out

    def create(
        self,
        *,
        name: str = "",
        accounts: list[str] | None = None,
        model_allow: list[str] | None = None,
    ) -> tuple[dict[str, Any], str]:
        full_key = _KEY_PREFIX + secrets.token_urlsafe(32)
        rec = {
            "id": "key_" + secrets.token_hex(4),
            "name": (name or "default").strip()[:64],
            "key_sha256": _hash_key(full_key),
            "key": full_key,
            "preview": _mask_key(full_key),
            "accounts": list(accounts or []),
            "model_allow": list(model_allow or []),
            "enabled": True,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "last_used_at": "",
            "requests": 0,
            "errors": 0,
        }
        with self._lock:
            data = self._load()
            data.setdefault("keys", []).append(rec)
            self._save(data)
        return {k: v for k, v in rec.items() if k not in ("key_sha256", "key")} | {
            "key_masked": rec["preview"],
            "revealable": True,
        }, full_key

    def reveal(self, identifier: str) -> str | None:
        """按 Key ID 或名称返回完整 Key（仅管理端调用）。旧版本创建、未保存明文的 Key 返回 None。"""
        target = (identifier or "").strip()
        if not target:
            return None
        with self._lock:
            for rec in self._load().get("keys") or []:
                if not isinstance(rec, dict):
                    continue
                if rec.get("id") == target or rec.get("name") == target:
                    key = str(rec.get("key") or "").strip()
                    return key or None
        return None

    def recreate(self, identifier: str) -> tuple[dict[str, Any], str] | None:
        """为旧版本创建、无法查看明文的 Key 生成一个同配置的新 Key，并停用旧 Key。"""
        target = (identifier or "").strip()
        if not target:
            return None
        full_key = _KEY_PREFIX + secrets.token_urlsafe(32)
        with self._lock:
            data = self._load()
            old: dict[str, Any] | None = None
            for rec in data.get("keys") or []:
                if isinstance(rec, dict) and (rec.get("id") == target or rec.get("name") == target):
                    old = rec
                    break
            if old is None:
                return None
            new_rec = {
                "id": "key_" + secrets.token_hex(4),
                "name": str(old.get("name") or "default"),
                "key_sha256": _hash_key(full_key),
                "key": full_key,
                "preview": _mask_key(full_key),
                "accounts": list(old.get("accounts") or []),
                "model_allow": list(old.get("model_allow") or []),
                "enabled": True,
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "last_used_at": "",
                "requests": 0,
                "errors": 0,
            }
            old["enabled"] = False
            data.setdefault("keys", []).append(new_rec)
            self._save(data)
        public = {k: v for k, v in new_rec.items() if k not in ("key_sha256", "key")} | {
            "key_masked": new_rec["preview"],
            "revealable": True,
        }
        return public, full_key

    def verify_any(self, candidates: list[str], *, record_usage: bool = False) -> dict[str, Any] | None:
        return self.verify(candidates[0] if candidates else "", record_usage=record_usage)

    def verify(self, candidate: str, *, record_usage: bool = False) -> dict[str, Any] | None:
        cand = (candidate or "").strip()
        if not cand:
            return None
        digest = _hash_key(cand)
        matched: dict[str, Any] | None = None
        with self._lock:
            data = self._load()
            for rec in data.get("keys") or []:
                if not isinstance(rec, dict) or not rec.get("enabled", True):
                    continue
                if hmac.compare_digest(str(rec.get("key_sha256") or ""), digest):
                    matched = dict(rec)
        if matched is not None and record_usage:
            self.record_use(matched["id"], ok=None)
        return matched

    def record_use(self, key_id: str, ok: bool | None = None) -> None:
        with self._lock:
            data = self._load()
            for rec in data.get("keys") or []:
                if isinstance(rec, dict) and rec.get("id") == key_id:
                    rec["requests"] = int(rec.get("requests", 0) or 0) + 1
                    rec["last_used_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    if ok is False:
                        rec["errors"] = int(rec.get("errors", 0) or 0) + 1
                    break
            self._save(data)

    def revoke(self, identifier: str) -> dict[str, Any] | None:
        target = (identifier or "").strip()
        if not target:
            return None
        with self._lock:
            data = self._load()
            for rec in data.get("keys") or []:
                if not isinstance(rec, dict):
                    continue
                if rec.get("id") == target or rec.get("name") == target:
                    rec["enabled"] = False
                    self._save(data)
                    return {k: v for k, v in rec.items() if k not in ("key_sha256", "key")} | {
                        "key_masked": rec.get("preview", ""),
                        "revealable": bool(rec.get("key")),
                    }
        return None


# ---------------------------------------------------------------------------
# 运行时 Store：把当前线程锁定的账号提供给 vertex_gateway 的请求处理器
# ---------------------------------------------------------------------------

class ServerRuntimeStore:
    def __init__(self, config: dict[str, Any], pool: acct.AccountPool) -> None:
        self._config = dict(config)
        self._pool = pool

    def get_config(self) -> dict[str, Any]:
        cfg = dict(self._config)
        cfg.setdefault("project", "agx-server")
        cfg.setdefault("location", "global")
        cfg.setdefault("api_version", "v1beta1")
        cfg["keys"] = []
        return cfg

    def get_auth_and_state(self) -> tuple[str, dict[str, Any]]:
        handle = self._pool.current()
        if handle is None:
            return "", {}
        return handle.cookie, handle.state


class AgxServer(vg.VertexThreadingHTTPServer):
    """复用 vertex_gateway 的协议处理，额外挂载多账号池与 API Key 管理。"""

    def __init__(
        self,
        server_address: tuple[str, int],
        runtime_store: ServerRuntimeStore,
        pool: acct.AccountPool,
        key_store: ApiKeyStore,
        config: dict[str, Any],
    ) -> None:
        self.pool = pool
        self.key_store = key_store
        self.server_config = config
        self.admin_token = str(config.get("admin_token") or "")
        self.public_base = public_base_url(config)
        self.queue_timeout = float(config.get("queue_timeout") or DEFAULT_QUEUE_TIMEOUT)
        self.import_timeout = int(config.get("import_timeout") or DEFAULT_IMPORT_TIMEOUT)
        super().__init__(
            server_address,
            runtime_store,
            allow_unauth_upstream=bool(config.get("allow_unauth_upstream", False)),
            default_model=str(config.get("default_model") or ""),
            default_effort=str(config.get("default_effort") or ""),
            default_transport=str(config.get("transport") or ""),
            default_feature_mode=str(config.get("feature_mode") or ""),
            upstream_timeout=int(config.get("stream_timeout") or 600),
        )
        # 在 BaseServer.__init__ 之后替换 handler
        self.RequestHandlerClass = AgxServerHandler

    def record_log(self, entry: dict[str, Any]) -> None:
        handle = self.pool.current()
        if handle is not None:
            status = int(entry.get("status") or 0)
            self.pool.record_status(handle, status, str(entry.get("action") or ""), str(entry.get("error") or ""))
        super().record_log(entry)


class AgxServerHandler(vg.VertexGatewayRequestHandler):
    """公共 API 走 vertex_gateway 处理；/admin/* 为本服务器新增管理面。"""

    server: AgxServer  # type: ignore[assignment]

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def _add_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, x-api-key, api-key, anthropic-version, anthropic-beta, "
            "OpenAI-Beta, OpenAI-Organization, x-goog-api-key, x-goog-api-client, "
            "x-goog-user-project, x-agx-effort, x-agx-transport, x-agx-conversation-id, X-Admin-Token",
        )

    # ---------------- 路由 ----------------

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path in ("/", "/console", "/console.html"):
            if method != "GET":
                self._send_json(405, {"error": {"type": "method_not_allowed", "message": "Use GET for the console."}})
                return
            self._serve_console()
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path in ("/health", "/healthz"):
            self._handle_status()
            return
        if path == "/admin" or path.startswith("/admin/"):
            self._handle_admin(method, path)
            return
        self._handle_public(method, parsed)

    def _serve_console(self) -> None:
        """返回内置单页控制台（无外部依赖，直接由 10007 端口提供）。"""
        try:
            html_bytes = _CONSOLE_FILE.read_bytes()
        except OSError:
            self._send_json(500, {"error": {"type": "console_missing", "message": "console.html 未随部署文件提供"}})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(html_bytes)))
        self.end_headers()
        self.wfile.write(html_bytes)
        self.wfile.flush()

    def _handle_public(self, method: str, parsed: urllib.parse.SplitResult) -> None:
        query_params = urllib.parse.parse_qs(parsed.query)
        keys = self._extract_client_api_keys(query_params)
        key_rec = self.server.key_store.verify_any(keys, record_usage=True)
        try:
            route = vg.parse_vertex_route(self.path)
        except Exception:  # noqa: BLE001
            route = None
        # 模型列表不依赖账号：即使尚未导入账号，也返回内置兼容模型目录。
        model_listing = bool(route and route.get("kind") in ("list_models", "get_model"))
        # 不少 IDE / 客户端在“拉取模型列表”阶段不带 Authorization，或携带了旧 Key。
        # 默认对模型列表放行（即使 Key 无效/过期）；聊天等业务端点仍强制有效 API Key。
        self._allow_public_model_list = bool(
            model_listing
            and bool(self.server.server_config.get("public_model_list", True))
        )
        handle = None
        if key_rec is not None:
            handle = self.server.pool.begin(key_rec, timeout=self.server.queue_timeout)
            if handle is None and not model_listing:
                self._send_json(
                    503,
                    {
                        "error": {
                            "type": "service_unavailable",
                            "message": "No Gemini account is currently available (all busy, disabled, or in error state).",
                        }
                    },
                )
                return
            if handle is not None:
                self.server.pool.bind(handle)
        try:
            super()._dispatch(method)
        finally:
            if handle is not None:
                self.server.pool.end(handle)
                self.server.pool.unbind()

    def _check_auth(self, query_params: dict[str, list[str]], cfg: dict[str, Any]) -> None:
        """覆盖父类：改用 ApiKeyStore 的哈希校验，而不是 gateway_config 明文 keys。"""
        if getattr(self, "_allow_public_model_list", False):
            return
        keys = self._extract_client_api_keys(query_params)
        if not self.server.key_store.verify_any(keys):
            raise vg.VertexApiError(
                401,
                "UNAUTHENTICATED",
                "Request is missing or has an invalid API key. Send 'Authorization: Bearer <key>' "
                "or 'x-goog-api-key: <key>'.",
            )

    # ---------------- 状态 ----------------

    def _handle_status(self) -> None:
        stats = self.server.pool.stats()
        self._send_json(
            200,
            {
                "service": "agx2api",
                "status": "ok",
                "base_url": self.server.public_base,
                "openai_base_url": f"{self.server.public_base}/v1",
                "anthropic_base_url": self.server.public_base,
                "vertex_project_base": f"{self.server.public_base}/v1/projects/agx-server/locations/global/publishers/google",
                "accounts": stats,
                "api_keys": len(self.server.key_store.list_records()),
                "uptime_seconds": round(time.time() - self.server.started_at, 1),
                "endpoints": {
                    "openai_chat": "POST /v1/chat/completions",
                    "openai_responses": "POST /v1/responses",
                    "anthropic_messages": "POST /v1/messages",
                    "vertex_generate": "POST /v1/projects/{project}/locations/{location}/publishers/google/models/{model}:generateContent",
                    "models": "GET /v1/models",
                    "admin": "/admin/accounts, /admin/keys, /admin/stats",
                },
            },
        )

    # ---------------- 管理面 ----------------

    def _check_admin(self) -> bool:
        expected = self.server.admin_token
        provided = (self.headers.get("X-Admin-Token") or "").strip()
        if not provided:
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
        if expected and hmac.compare_digest(provided, expected):
            return True
        self._send_json(401, {"error": {"type": "unauthorized", "message": "Invalid or missing admin token."}})
        return False

    def _handle_admin(self, method: str, path: str) -> None:
        if not self._check_admin():
            return
        try:
            if path == "/admin/health" and method == "GET":
                self._send_json(200, {"status": "ok", "pool": self.server.pool.stats()})
                return
            if path == "/admin/stats" and method == "GET":
                self._send_json(
                    200,
                    {
                        "pool": self.server.pool.stats(),
                        "accounts": acct.list_accounts(),
                        "keys": self.server.key_store.list_public(),
                        "uptime_seconds": round(time.time() - self.server.started_at, 1),
                    },
                )
                return
            if path == "/admin/accounts":
                if method == "GET":
                    self._send_json(200, {"accounts": acct.list_accounts()})
                    return
                if method == "POST":
                    body = self._read_json_body()
                    cookie_text = str(body.get("cookie") or body.get("cookie_text") or "")
                    result = acct.import_account(
                        cookie_text,
                        label=str(body.get("label") or ""),
                        account_id=str(body.get("id") or ""),
                        timeout=self.server.import_timeout,
                    )
                    self._send_json(201, {"account": result})
                    return
            m = re.match(r"^/admin/accounts/([^/]+)(?:/(refresh|enable|disable|cookie))?$", path)
            if m:
                aid = urllib.parse.unquote(m.group(1))
                action = m.group(2) or ""
                if method == "DELETE" and not action:
                    if acct.delete_account(aid):
                        self._send_json(200, {"deleted": aid})
                    else:
                        self._send_json(404, {"error": {"message": f"account not found: {aid}"}})
                    return
                if method == "POST" and action == "refresh":
                    self._send_json(200, {"account": acct.refresh_account(aid, timeout=self.server.import_timeout)})
                    return
                if method == "POST" and action in ("enable", "disable"):
                    self._send_json(200, {"account": acct.set_enabled(aid, action == "enable")})
                    return
                if method == "POST" and action == "cookie":
                    body = self._read_json_body()
                    self._send_json(
                        200,
                        {
                            "account": acct.update_cookie(
                                aid,
                                str(body.get("cookie") or body.get("cookie_text") or ""),
                                timeout=self.server.import_timeout,
                            )
                        },
                    )
                    return
            if path == "/admin/keys":
                if method == "GET":
                    self._send_json(200, {"keys": self.server.key_store.list_public()})
                    return
                if method == "POST":
                    body = self._read_json_body()
                    rec, full_key = self.server.key_store.create(
                        name=str(body.get("name") or ""),
                        accounts=[str(x) for x in (body.get("accounts") or [])],
                        model_allow=[str(x) for x in (body.get("model_allow") or [])],
                    )
                    self._send_json(201, {"key": rec, "api_key": full_key, "note": "完整 Key 只显示这一次"})
                    return
            m = re.match(r"^/admin/keys/([^/]+)/reveal$", path)
            if m and method == "GET":
                key_id = urllib.parse.unquote(m.group(1))
                full_key = self.server.key_store.reveal(key_id)
                if not full_key:
                    self._send_json(
                        404,
                        {
                            "error": {
                                "type": "not_revealable",
                                "message": "该 Key 由旧版本创建，只保存了哈希，无法恢复；请吊销后重新创建。",
                            }
                        },
                    )
                else:
                    self._send_json(200, {"id": key_id, "api_key": full_key})
                return
            m = re.match(r"^/admin/keys/([^/]+)/recreate$", path)
            if m and method == "POST":
                key_id = urllib.parse.unquote(m.group(1))
                result = self.server.key_store.recreate(key_id)
                if result is None:
                    self._send_json(404, {"error": {"type": "not_found", "message": "key not found"}})
                else:
                    rec, full_key = result
                    self._send_json(200, {"key": rec, "api_key": full_key})
                return
            m = re.match(r"^/admin/keys/([^/]+)$", path)
            if m and method == "DELETE":
                rec = self.server.key_store.revoke(urllib.parse.unquote(m.group(1)))
                if rec is None:
                    self._send_json(404, {"error": {"message": "key not found"}})
                else:
                    self._send_json(200, {"revoked": rec})
                return
            self._send_json(404, {"error": {"type": "not_found", "message": f"Unknown admin route: {method} {path}"}})
        except ValueError as exc:
            self._send_json(400, {"error": {"type": "invalid_request", "message": str(exc)}})
        except RuntimeError as exc:
            self._send_json(502, {"error": {"type": "upstream_error", "message": str(exc)}})
        except Exception as exc:  # noqa: BLE001
            self._send_json(500, {"error": {"type": "internal_error", "message": str(exc)}})


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_banner(cfg: dict[str, Any], key_store: ApiKeyStore, *, created_key: str = "") -> None:
    base = public_base_url(cfg)
    external_hint = "" if str(cfg.get("public_base_url") or "").strip() else "   (外部访问请把 127.0.0.1 换成服务器 IP，或设置 AGX_PUBLIC_BASE_URL)"
    print("=" * 72)
    print("agx2api · 多账号 Gemini 网页端 API 网关")
    print("=" * 72)
    print(f"URL            : {base}{external_hint}")
    print(f"OpenAI Base URL: {base}/v1")
    print(f"Anthropic Base : {base}")
    print(f"Admin Token    : {cfg.get('admin_token', '')}")
    records = key_store.list_public()
    if created_key:
        print(f"API Key        : {created_key}   <-- 首次生成，请立即保存")
    elif records:
        print(f"API Keys       : {len(records)} 个（{', '.join(str(r.get('key_masked') or r.get('preview') or '') for r in records[:5])}）")
    else:
        print("API Key        : (尚未创建，运行 `python3 -m server_gateway key create --name default`)")
    print(f"账号数量       : {len(acct.list_accounts())}")
    print("=" * 72)
    print("管理 API：")
    print(f"  curl -H 'X-Admin-Token: {cfg.get('admin_token', '')}' {base}/admin/accounts")
    print(f"  curl -H 'X-Admin-Token: {cfg.get('admin_token', '')}' {base}/admin/keys")
    print("=" * 72, flush=True)


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_server_config()
    if args.host is not None:
        cfg["host"] = args.host
    if args.port is not None:
        cfg["port"] = int(args.port)
    if args.admin_token:
        cfg["admin_token"] = args.admin_token
    if args.concurrency is not None:
        cfg["per_account_concurrency"] = max(1, int(args.concurrency))
    if args.public_base_url is not None:
        cfg["public_base_url"] = args.public_base_url.rstrip("/")
    if args.default_model is not None:
        cfg["default_model"] = args.default_model
    if args.default_effort is not None:
        cfg["default_effort"] = args.default_effort
    if args.transport is not None:
        cfg["transport"] = args.transport
    if args.feature_mode is not None:
        cfg["feature_mode"] = args.feature_mode
    save_server_config(cfg)

    key_store = ApiKeyStore()
    created_key = ""
    if not key_store.list_records():
        _, created_key = key_store.create(name="default")
    pool = acct.AccountPool(int(cfg.get("per_account_concurrency") or DEFAULT_CONCURRENCY))
    store = ServerRuntimeStore(cfg, pool)
    host = str(cfg.get("host") or DEFAULT_HOST)
    port = int(cfg.get("port") or DEFAULT_PORT)
    server = AgxServer((host, port), store, pool, key_store, cfg)
    _print_banner(cfg, key_store, created_key=created_key)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\n[agx2api] 正在关闭...", flush=True)
    finally:
        server.shutdown()
        server.server_close()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_server_config()
    key_store = ApiKeyStore()
    payload = {
        "base_url": public_base_url(cfg),
        "host": cfg.get("host"),
        "port": cfg.get("port"),
        "admin_token_masked": (str(cfg.get("admin_token") or "")[:12] + "...") if cfg.get("admin_token") else "",
        "accounts": acct.list_accounts(),
        "keys": key_store.list_public(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_admin_token(args: argparse.Namespace) -> int:
    cfg = load_server_config()
    print(str(cfg.get("admin_token") or ""))
    return 0


def cmd_account_import(args: argparse.Namespace) -> int:
    if args.file:
        raw = Path(args.file).read_text(encoding="utf-8")
    elif args.cookie:
        raw = args.cookie
    else:
        raw = sys.stdin.read()
    result = acct.import_account(raw, label=args.label or "", account_id=args.id or "", timeout=args.timeout)
    print(json.dumps({"account": result}, ensure_ascii=False, indent=2))
    return 0


def cmd_account_list(args: argparse.Namespace) -> int:
    print(json.dumps({"accounts": acct.list_accounts()}, ensure_ascii=False, indent=2))
    return 0


def cmd_account_simple(args: argparse.Namespace, action: str) -> int:
    if action == "remove":
        ok = acct.delete_account(args.account_id)
        print(json.dumps({"deleted": args.account_id if ok else None}))
        return 0 if ok else 1
    if action == "enable":
        print(json.dumps({"account": acct.set_enabled(args.account_id, True)}, ensure_ascii=False, indent=2))
        return 0
    if action == "disable":
        print(json.dumps({"account": acct.set_enabled(args.account_id, False)}, ensure_ascii=False, indent=2))
        return 0
    if action == "refresh":
        print(json.dumps({"account": acct.refresh_account(args.account_id, timeout=args.timeout)}, ensure_ascii=False, indent=2))
        return 0
    raise SystemExit(f"unknown account action: {action}")


def cmd_key_create(args: argparse.Namespace) -> int:
    store = ApiKeyStore()
    rec, full_key = store.create(name=args.name or "default", accounts=args.accounts or [])
    print(json.dumps({"key": rec, "api_key": full_key, "note": "完整 Key 只显示这一次"}, ensure_ascii=False, indent=2))
    return 0


def cmd_key_list(args: argparse.Namespace) -> int:
    print(json.dumps({"keys": ApiKeyStore().list_public()}, ensure_ascii=False, indent=2))
    return 0


def cmd_key_revoke(args: argparse.Namespace) -> int:
    rec = ApiKeyStore().revoke(args.key_id)
    print(json.dumps({"revoked": rec}, ensure_ascii=False, indent=2))
    return 0 if rec else 1


def cmd_key_reveal(args: argparse.Namespace) -> int:
    full_key = ApiKeyStore().reveal(args.key_id)
    if not full_key:
        print("该 Key 由旧版本创建，只保存了哈希，无法恢复；请吊销后重新创建。", file=sys.stderr)
        return 1
    print(full_key)
    return 0


def cmd_key_recreate(args: argparse.Namespace) -> int:
    result = ApiKeyStore().recreate(args.key_id)
    if result is None:
        print("Key 不存在。", file=sys.stderr)
        return 1
    rec, full_key = result
    print(json.dumps({"key": rec, "api_key": full_key, "note": "旧 Key 已停用，请保存新 Key"}, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agx2api", description="多账号 Gemini 网页端 API 网关（服务器版）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="启动 HTTP API 网关")
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--admin-token", default=None)
    p_serve.add_argument("--concurrency", type=int, default=None, help="每个账号并发请求数（默认 1）")
    p_serve.add_argument("--public-base-url", default=None, help="对外展示的 URL（如 https://api.example.com）")
    p_serve.add_argument("--default-model", default=None)
    p_serve.add_argument("--default-effort", default=None)
    p_serve.add_argument("--transport", choices=("http", "webchannel"), default=None)
    p_serve.add_argument("--feature-mode", choices=("auto", "remy", "janus", "vesper", "chat"), default=None)
    p_serve.set_defaults(func=cmd_serve)

    p_status = sub.add_parser("status", help="查看服务配置、账号与 Key")
    p_status.set_defaults(func=cmd_status)

    p_token = sub.add_parser("admin-token", help="打印管理 Token")
    p_token.set_defaults(func=cmd_admin_token)

    p_acc = sub.add_parser("account", help="账号管理")
    acc_sub = p_acc.add_subparsers(dest="account_command", required=True)

    p_imp = acc_sub.add_parser("import", help="导入 Cookie（cURL / JSON / Netscape / 裸 Cookie）")
    p_imp.add_argument("--file", default=None)
    p_imp.add_argument("--cookie", default=None)
    p_imp.add_argument("--label", default="")
    p_imp.add_argument("--id", default="")
    p_imp.add_argument("--timeout", type=int, default=DEFAULT_IMPORT_TIMEOUT)
    p_imp.set_defaults(func=cmd_account_import)

    p_lst = acc_sub.add_parser("list", help="列出账号")
    p_lst.set_defaults(func=cmd_account_list)

    for action, help_text in (
        ("remove", "删除账号"),
        ("enable", "启用账号"),
        ("disable", "停用账号"),
        ("refresh", "用现有 Cookie 重新同步"),
    ):
        p = acc_sub.add_parser(action, help=help_text)
        p.add_argument("account_id")
        p.add_argument("--timeout", type=int, default=DEFAULT_IMPORT_TIMEOUT)
        p.set_defaults(func=lambda a, _action=action: cmd_account_simple(a, _action))

    p_key = sub.add_parser("key", help="API Key 管理")
    key_sub = p_key.add_subparsers(dest="key_command", required=True)
    p_kc = key_sub.add_parser("create", help="创建 API Key")
    p_kc.add_argument("--name", default="default")
    p_kc.add_argument("--accounts", nargs="*", default=[], help="绑定账号 ID；留空表示自动使用全部账号")
    p_kc.set_defaults(func=cmd_key_create)
    p_kl = key_sub.add_parser("list", help="列出 API Key")
    p_kl.set_defaults(func=cmd_key_list)
    p_kr = key_sub.add_parser("revoke", help="吊销 API Key")
    p_kr.add_argument("key_id")
    p_kr.set_defaults(func=cmd_key_revoke)
    p_kv = key_sub.add_parser("reveal", help="查看完整 API Key（旧版本创建的 Key 无法恢复）")
    p_kv.add_argument("key_id")
    p_kv.set_defaults(func=cmd_key_reveal)
    p_kr2 = key_sub.add_parser("recreate", help="重建旧 Key 为可查看的新 Key（旧 Key 自动停用）")
    p_kr2.add_argument("key_id")
    p_kr2.set_defaults(func=cmd_key_recreate)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:  # noqa: BLE001
        print(f"[agx2api] 错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
