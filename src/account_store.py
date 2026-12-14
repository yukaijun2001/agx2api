#!/usr/bin/env python3
"""agx 服务器版多账号存储。

服务器上没有 Chrome / Keychain，因此账号通过 Cookie 文本导入：
每个账号一个独立目录，内含 `cookie.txt`、`session_state.json` 与 `meta.json`。

目录布局（默认 `$AGX_HOME/accounts/`）：

    accounts/
      acc_1a2b3c4d/
        cookie.txt          0600
        session_state.json  0600（perform_sync 生成的 WIZ / XSRF / 模型缓存）
        meta.json           0600（启用状态、邮箱、统计、模型摘要）

依赖：仅 Python 3 标准库 + 同目录 agx_cli。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import agx_cli as ga

DEFAULT_PER_ACCOUNT_CONCURRENCY = 1
DEFAULT_IMPORT_TIMEOUT = 180
_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,63}$")


def accounts_root() -> Path:
    """账号根目录；可用 AGX_ACCOUNTS_DIR 覆盖（Docker 中通常就是 /data/accounts）。"""
    override = os.environ.get("AGX_ACCOUNTS_DIR", "").strip()
    root = Path(override).expanduser() if override else (ga.BASE_DIR / "accounts")
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _read_json(path: Path, default: Any) -> Any:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default
    return data


def _write_json(path: Path, data: Any) -> None:
    ga.write_secret_file(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _normalize_account_id(raw: str) -> str:
    candidate = (raw or "").strip()
    if not candidate:
        return ""
    if not _ACCOUNT_ID_RE.match(candidate):
        raise ValueError("账号 ID 必须为 3-64 位字母/数字/下划线/中划线，且以字母或数字开头")
    return candidate


def _new_account_id() -> str:
    return f"acc_{secrets.token_hex(4)}"


def _account_dir(account_id: str) -> Path:
    return accounts_root() / account_id


def _state_has_login(state: dict[str, Any]) -> bool:
    return bool(
        state.get("logged_in")
        or str(state.get("snlm0e") or "").strip()
        or str(state.get("email") or "").strip()
        or str(state.get("gaia_id") or "").strip()
    )


def _models_summary(state: dict[str, Any]) -> list[dict[str, str]]:
    avail = state.get("available_models")
    if not isinstance(avail, list):
        return []
    out: list[dict[str, str]] = []
    for item in avail:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        out.append(
            {
                "id": mid,
                "display_name": str(item.get("display_name") or item.get("name") or mid),
                "mode_category": str(item.get("mode_category") or ""),
                "aliases": ",".join(ga.model_short_aliases(item)) if hasattr(ga, "model_short_aliases") else "",
            }
        )
    return out


def _load_meta(directory: Path) -> dict[str, Any]:
    meta = _read_json(directory / "meta.json", {})
    if not isinstance(meta, dict):
        meta = {}
    meta.setdefault("id", directory.name)
    meta.setdefault("label", meta.get("email") or directory.name)
    meta.setdefault("enabled", True)
    meta.setdefault("status", "ok")
    meta.setdefault("created_at", "")
    meta.setdefault("updated_at", "")
    meta.setdefault("requests", 0)
    meta.setdefault("successes", 0)
    meta.setdefault("failures", 0)
    meta.setdefault("last_error", "")
    meta.setdefault("last_used_at", "")
    meta.setdefault("cooldown_until", 0)
    return meta


def _save_meta(directory: Path, meta: dict[str, Any]) -> None:
    meta["updated_at"] = _now()
    _write_json(directory / "meta.json", meta)


def _public_account(meta: dict[str, Any]) -> dict[str, Any]:
    """返回可暴露给管理端的账号信息（不含 Cookie / state 令牌）。"""
    return {
        "id": meta.get("id", ""),
        "label": meta.get("label", ""),
        "email": meta.get("email", ""),
        "authuser": meta.get("authuser", "0"),
        "enabled": bool(meta.get("enabled", True)),
        "status": meta.get("status", "ok"),
        "created_at": meta.get("created_at", ""),
        "updated_at": meta.get("updated_at", ""),
        "last_used_at": meta.get("last_used_at", ""),
        "last_error": meta.get("last_error", ""),
        "requests": int(meta.get("requests", 0) or 0),
        "successes": int(meta.get("successes", 0) or 0),
        "failures": int(meta.get("failures", 0) or 0),
        "model_count": int(meta.get("model_count", 0) or 0),
        "models": meta.get("models", []),
    }


def list_accounts() -> list[dict[str, Any]]:
    """列出所有账号（按创建时间倒序）。"""
    items: list[dict[str, Any]] = []
    for child in accounts_root().iterdir():
        if not child.is_dir():
            continue
        meta = _load_meta(child)
        if meta.get("id"):
            items.append(_public_account(meta))
    items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return items


def get_account(account_id: str) -> dict[str, Any] | None:
    directory = _account_dir(_normalize_account_id(account_id))
    if not directory.is_dir():
        return None
    return _public_account(_load_meta(directory))


def _run_sync(directory: Path, timeout: int = DEFAULT_IMPORT_TIMEOUT) -> dict[str, Any]:
    """在独立 AGX_HOME 中执行 perform_sync，把 WIZ/XSRF/模型列表写入该账号目录。"""
    cookie_path = directory / "cookie.txt"
    if not cookie_path.exists():
        raise RuntimeError("账号目录缺少 cookie.txt")
    code = (
        "import pathlib, agx_cli\n"
        f"agx_cli.perform_sync(cookie_file=pathlib.Path({str(cookie_path)!r}), quiet=True)\n"
    )
    src_dir = str(Path(__file__).resolve().parent)
    env = os.environ.copy()
    env["AGX_HOME"] = str(directory)
    env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    # 服务器端禁止尝试本机 Chrome 自动续期
    env["AGX_BROWSER"] = "none"
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=src_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"同步 Gemini 网页端会话超时（{timeout}s）") from exc
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = stderr or stdout or f"exit code {proc.returncode}"
        raise RuntimeError(f"抓取 Gemini 网页端会话失败: {detail[-800:]}")
    state = _read_json(directory / "session_state.json", {})
    if not isinstance(state, dict) or not _state_has_login(state):
        raise RuntimeError("Cookie 未能建立有效 Gemini 登录态（缺少 SNlM0e / email / gaia_id），请重新导出完整 Cookie")
    return state


def _meta_from_state(meta: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    models = _models_summary(state)
    meta.update(
        {
            "email": str(state.get("email") or ""),
            "authuser": str(state.get("authuser") or "0"),
            "status": "ok",
            "last_error": "",
            "model_count": len(models),
            "models": models[:200],
            "synced_at": str(state.get("synced_at") or _now()),
            "agent_supported": bool(state.get("agent_supported", True)),
            "page_path": str(state.get("page_path") or "/agent"),
        }
    )
    if not str(meta.get("label") or "").strip():
        meta["label"] = meta.get("email") or meta.get("id") or "account"
    return meta


def import_account(
    cookie_text: str,
    *,
    label: str = "",
    account_id: str = "",
    timeout: int = DEFAULT_IMPORT_TIMEOUT,
) -> dict[str, Any]:
    """导入一个 Gemini 网页端账号：规范化 Cookie → 独立目录 → perform_sync 验证。"""
    normalized = ga.parse_cookie_input(cookie_text)
    if not normalized or "=" not in normalized:
        raise ValueError("未能从输入中解析出 Cookie（支持 Copy as cURL / JSON / Netscape / 裸 Cookie）")
    if "__Secure-1PSID" not in normalized and "SAPISID" not in normalized:
        raise ValueError("Cookie 缺少 __Secure-1PSID / SAPISID，请从已登录 gemini.google.com 的请求中导出")
    aid = _normalize_account_id(account_id) or _new_account_id()
    directory = _account_dir(aid)
    if directory.exists():
        raise ValueError(f"账号已存在: {aid}")

    directory.mkdir(parents=True, mode=0o700)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass

    ga.write_secret_file(directory / "cookie.txt", normalized + "\n")
    meta: dict[str, Any] = {
        "id": aid,
        "label": (label or "").strip(),
        "email": "",
        "authuser": "0",
        "enabled": True,
        "status": "importing",
        "created_at": _now(),
        "updated_at": _now(),
        "requests": 0,
        "successes": 0,
        "failures": 0,
        "last_error": "",
        "last_used_at": "",
        "cooldown_until": 0,
        "cookie_source": {"mode": "import"},
    }
    _save_meta(directory, meta)
    try:
        state = _run_sync(directory, timeout=timeout)
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    _meta_from_state(meta, state)
    _save_meta(directory, meta)
    return _public_account(meta)


def refresh_account(account_id: str, timeout: int = DEFAULT_IMPORT_TIMEOUT) -> dict[str, Any]:
    """用账号目录中已有的 Cookie 重新抓取 WIZ / XSRF / 模型列表。"""
    directory = _account_dir(_normalize_account_id(account_id))
    if not directory.is_dir():
        raise ValueError(f"账号不存在: {account_id}")
    state = _run_sync(directory, timeout=timeout)
    meta = _load_meta(directory)
    _meta_from_state(meta, state)
    _save_meta(directory, meta)
    return _public_account(meta)


def update_cookie(account_id: str, cookie_text: str, timeout: int = DEFAULT_IMPORT_TIMEOUT) -> dict[str, Any]:
    """替换账号 Cookie 并重新验证。"""
    normalized = ga.parse_cookie_input(cookie_text)
    if not normalized or "=" not in normalized:
        raise ValueError("未能从输入中解析出 Cookie")
    directory = _account_dir(_normalize_account_id(account_id))
    if not directory.is_dir():
        raise ValueError(f"账号不存在: {account_id}")
    ga.write_secret_file(directory / "cookie.txt", normalized + "\n")
    return refresh_account(account_id, timeout=timeout)


def delete_account(account_id: str) -> bool:
    directory = _account_dir(_normalize_account_id(account_id))
    if not directory.is_dir():
        return False
    shutil.rmtree(directory)
    return True


def set_enabled(account_id: str, enabled: bool) -> dict[str, Any]:
    directory = _account_dir(_normalize_account_id(account_id))
    if not directory.is_dir():
        raise ValueError(f"账号不存在: {account_id}")
    meta = _load_meta(directory)
    meta["enabled"] = bool(enabled)
    if not enabled:
        meta["status"] = "disabled"
    elif meta.get("status") in ("disabled", "error", "degraded"):
        meta["status"] = "ok"
        meta["last_error"] = ""
    _save_meta(directory, meta)
    return _public_account(meta)


@dataclass
class AccountHandle:
    """一次请求期间独占的账号句柄。"""

    account_id: str
    label: str
    cookie: str
    state: dict[str, Any]
    meta: dict[str, Any] = field(default_factory=dict)
    started_at: float = field(default_factory=time.monotonic)

    def public(self) -> dict[str, Any]:
        return {"id": self.account_id, "label": self.label, "email": self.meta.get("email", "")}


class AccountPool:
    """多账号选择 / 并发限流 / 状态回写。

    - 每个账号一把 BoundedSemaphore，默认并发 1（网页端会话并发过高容易触发风控）。
    - 选择策略：优先当前 in-flight 最少，其次最久未使用（近似 least-connections + LRU）。
    - 仅使用 enabled=True 且状态不是 error 的账号；冷却中的账号跳过。
    """

    def __init__(self, per_account_concurrency: int = DEFAULT_PER_ACCOUNT_CONCURRENCY) -> None:
        self._lock = threading.RLock()
        self._semaphores: dict[str, threading.BoundedSemaphore] = {}
        self._inflight: dict[str, int] = {}
        self._last_used: dict[str, float] = {}
        self._tls = threading.local()
        self.per_account_concurrency = max(1, int(per_account_concurrency))

    # ---------------- 线程上下文 ----------------

    def bind(self, handle: AccountHandle) -> None:
        self._tls.handle = handle

    def current(self) -> AccountHandle | None:
        return getattr(self._tls, "handle", None)

    def unbind(self) -> None:
        if hasattr(self._tls, "handle"):
            del self._tls.handle

    # ---------------- 选择 / 释放 ----------------

    def _semaphore(self, account_id: str) -> threading.BoundedSemaphore:
        with self._lock:
            sem = self._semaphores.get(account_id)
            if sem is None:
                sem = threading.BoundedSemaphore(self.per_account_concurrency)
                self._semaphores[account_id] = sem
            return sem

    def _candidates(self, account_ids: list[str] | None = None) -> list[dict[str, Any]]:
        allowed = {x for x in (account_ids or []) if x and x != "*"}
        now = time.time()
        out: list[dict[str, Any]] = []
        for item in list_accounts():
            if not item.get("enabled", True):
                continue
            if item.get("status") in ("error", "importing"):
                continue
            if float(item.get("cooldown_until") or 0) > now:
                continue
            if allowed and item["id"] not in allowed:
                continue
            out.append(item)
        return out

    def begin(
        self,
        key_record: dict[str, Any] | None = None,
        *,
        timeout: float = 600.0,
        account_id: str = "",
    ) -> AccountHandle | None:
        """为一次请求选择并锁定账号；超时返回 None。"""
        if account_id:
            allowed = [account_id]
        else:
            allowed = list((key_record or {}).get("accounts") or [])
        deadline = time.monotonic() + max(1.0, timeout)
        while True:
            with self._lock:
                candidates = self._candidates(allowed)
                candidates.sort(
                    key=lambda a: (
                        self._inflight.get(a["id"], 0),
                        self._last_used.get(a["id"], 0.0),
                    )
                )
            if not candidates:
                # 没有任何启用中的账号（不是“全部忙”）：立即返回，让上层给出 503。
                return None
            for item in candidates:
                sem = self._semaphore(item["id"])
                if not sem.acquire(blocking=False):
                    continue
                directory = _account_dir(item["id"])
                cookie = ""
                try:
                    cookie = ga.parse_cookie_input((directory / "cookie.txt").read_text(encoding="utf-8"))
                except OSError:
                    sem.release()
                    continue
                state = _read_json(directory / "session_state.json", {})
                if not isinstance(state, dict) or not cookie:
                    sem.release()
                    continue
                with self._lock:
                    self._inflight[item["id"]] = self._inflight.get(item["id"], 0) + 1
                    self._last_used[item["id"]] = time.time()
                return AccountHandle(
                    account_id=item["id"],
                    label=str(item.get("label") or item["id"]),
                    cookie=cookie,
                    state=state,
                    meta=item,
                )
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.15)

    def end(self, handle: AccountHandle, status_code: int = 0, error: str = "") -> None:
        """释放账号并回写 session_state（统计由 record_status 单独完成）。"""
        directory = _account_dir(handle.account_id)
        if directory.is_dir() and isinstance(handle.state, dict) and handle.state:
            try:
                ga.write_secret_file(
                    directory / "session_state.json",
                    json.dumps(handle.state, ensure_ascii=False, indent=2) + "\n",
                )
            except OSError:
                pass
        with self._lock:
            self._inflight[handle.account_id] = max(0, self._inflight.get(handle.account_id, 1) - 1)
        try:
            self._semaphore(handle.account_id).release()
        except ValueError:
            pass

    def record_status(self, handle: AccountHandle, status_code: int, action: str = "", detail: str = "") -> None:
        """记录一次请求结果，供管理端观察账号健康度。"""
        directory = _account_dir(handle.account_id)
        if not directory.is_dir():
            return
        meta = _load_meta(directory)
        meta["requests"] = int(meta.get("requests", 0) or 0) + 1
        meta["last_used_at"] = _now()
        ok = 200 <= int(status_code or 0) < 400
        if ok:
            meta["successes"] = int(meta.get("successes", 0) or 0) + 1
            meta["status"] = "ok"
            meta["last_error"] = ""
        else:
            meta["failures"] = int(meta.get("failures", 0) or 0) + 1
            if status_code in (401, 403):
                meta["status"] = "error"
                meta["last_error"] = f"HTTP {status_code}: 会话可能已过期，请重新导入 Cookie"
            elif status_code >= 500:
                meta["status"] = "degraded"
                meta["last_error"] = f"HTTP {status_code}" + (f" ({action})" if action else "") + (f": {detail[:300]}" if detail else "")
        _save_meta(directory, meta)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            inflight = dict(self._inflight)
        accounts = list_accounts()
        return {
            "accounts": len(accounts),
            "enabled": sum(1 for a in accounts if a.get("enabled")),
            "error": sum(1 for a in accounts if a.get("status") == "error"),
            "inflight": inflight,
        }
