#!/usr/bin/env python3
"""Gemini 网页端 Cookie 保活守护进程（Plan A）。

思路：
1. 为每个导入账号维护一个独立的 Chromium 持久化 profile；
2. 周期性打开 `gemini.google.com/agent`（真实页面加载，让 Google 正常轮换
   `__Secure-1PSIDTS` / `__Secure-3PSIDTS` 等会话 Cookie）；
3. 导出浏览器 Cookie，写回该账号的 `cookie.txt`，并调用 `perform_sync`
   重新抓取 WIZ / XSRF / 模型列表，更新服务器账号状态。

依赖：playwright + chromium。Docker 部署见 `Dockerfile.keeper` 与
`docker-compose.yml` 的 `cookie-keeper` 服务。

用法：
    python3 -m cookie_keeper run
    python3 -m cookie_keeper once
    python3 -m cookie_keeper status
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import account_store as acct
import agx_cli as ga

DEFAULT_INTERVAL_SECONDS = 900
DEFAULT_JITTER_SECONDS = 90
DEFAULT_PAGE_TIMEOUT_MS = 60_000
DEFAULT_SETTLE_MS = 2_500

_STOP = False


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def keeper_dir() -> Path:
    d = ga.BASE_DIR / "keeper"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def status_file() -> Path:
    return keeper_dir() / "status.json"


def _read_status() -> dict[str, Any]:
    try:
        data = json.loads(status_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_status(data: dict[str, Any]) -> None:
    data["updated_at"] = _now()
    ga.write_secret_file(status_file(), json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _mark(account_id: str, **fields: Any) -> None:
    data = _read_status()
    accounts = data.setdefault("accounts", {})
    entry = accounts.setdefault(account_id, {})
    entry.update(fields)
    entry["updated_at"] = _now()
    _write_status(data)


def _account_record(account_id: str) -> dict[str, Any] | None:
    d = acct._account_dir(account_id)  # noqa: SLF001
    if not d.is_dir():
        return None
    meta = acct._load_meta(d)  # noqa: SLF001
    try:
        cookie = ga.parse_cookie_input((d / "cookie.txt").read_text(encoding="utf-8"))
    except OSError:
        cookie = ""
    state = acct._read_json(d / "session_state.json", {})  # noqa: SLF001
    return {"meta": meta, "cookie": cookie, "state": state if isinstance(state, dict) else {}}


def _cookie_pairs(cookie_str: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for part in (cookie_str or "").split(";"):
        name, sep, value = part.partition("=")
        if sep and name.strip():
            pairs.append((name.strip(), value.strip()))
    return pairs


def _seed_context(context: Any, cookie_str: str) -> None:
    """把账号 cookie.txt 注入持久化 context；已存在的同名 cookie 会被覆盖。"""
    cookies = []
    for name, value in _cookie_pairs(cookie_str):
        cookies.append(
            {
                "name": name,
                "value": value,
                "domain": ".google.com",
                "path": "/",
                "secure": True,
                "httpOnly": False,
                "sameSite": "Lax",
            }
        )
    if cookies:
        context.add_cookies(cookies)


def _collect_cookie_header(context: Any) -> str:
    allowed = set(ga.GOOGLE_SESSION_COOKIE_KEYS)
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in context.cookies():
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "").strip()
        if not name or not value or name in seen:
            continue
        # 只导出 Google / Gemini 登录态白名单，避免把无关 Cookie 带进服务器。
        if name not in allowed:
            continue
        seen.add(name)
        pairs.append((name, value))
    if not pairs:
        return ""
    return "; ".join(f"{k}={v}" for k, v in pairs)


def _page_path(meta: dict[str, Any], state: dict[str, Any]) -> str:
    raw = str(state.get("page_path") or meta.get("page_path") or "/agent").strip()
    return "/app" if raw.rstrip("/").endswith("/app") else "/agent"


def _chromium_executable() -> str | None:
    """优先使用镜像内的系统 Chromium（轻量镜像），否则交给 Playwright 自带浏览器。"""
    explicit = os.environ.get("KEEPER_CHROMIUM_EXECUTABLE", "").strip()
    if explicit:
        return explicit
    for candidate in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
        if os.path.exists(candidate):
            return candidate
    return None


def _run_one(playwright: Any, account_id: str, *, headless: bool) -> dict[str, Any]:
    rec = _account_record(account_id)
    if rec is None:
        return {"status": "missing", "error": f"账号目录不存在: {account_id}"}
    meta = rec["meta"]
    cookie = rec["cookie"]
    state = rec["state"]
    label = str(meta.get("label") or account_id)
    profile_dir = keeper_dir() / "profiles" / account_id
    profile_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(profile_dir, 0o700)
    except OSError:
        pass

    _mark(account_id, label=label, status="running", started_at=_now(), error="")
    context = None
    page = None
    try:
        launch_kwargs: dict[str, Any] = {}
        executable = _chromium_executable()
        if executable:
            launch_kwargs["executable_path"] = executable
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=headless,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--disable-features=Translate,MediaRouter",
            ],
            viewport={"width": 1366, "height": 900},
            locale=str(state.get("account_locale") or ga._get_effective_locale(state) or "en-US"),
            timezone_id=ga._get_effective_timezone() or "UTC",
            **launch_kwargs,
        )
        if cookie:
            _seed_context(context, cookie)

        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(DEFAULT_PAGE_TIMEOUT_MS)
        target = ga.build_agent_page_url(str(state.get("authuser") or "0"), _page_path(meta, state))
        page.goto(target, wait_until="domcontentloaded", timeout=DEFAULT_PAGE_TIMEOUT_MS)
        page.wait_for_timeout(DEFAULT_SETTLE_MS)
        final_url = page.url
        title = ""
        try:
            title = page.title()
        except Exception:  # noqa: BLE001
            pass

        if "accounts.google.com" in final_url or "/ServiceLogin" in final_url:
            raise RuntimeError(f"页面跳转到 Google 登录页，Cookie 已失效: {final_url}")

        wiz = page.evaluate(
            """() => {
                const w = window.WIZ_global_data || {};
                return {
                    SNlM0e: w.SNlM0e || '',
                    email: w.oPEP7c || '',
                    gaia: w.S06Grb || ''
                };
            }"""
        )
        if not (wiz and (wiz.get("SNlM0e") or wiz.get("email") or wiz.get("gaia"))):
            raise RuntimeError("页面为未登录状态（未检测到 Google 账号信息），请重新导入 Cookie")

        new_cookie = _collect_cookie_header(context)
        if not new_cookie:
            raise RuntimeError("页面加载后未读取到 Google 登录 Cookie")

        changed = ga.parse_cookie_input(new_cookie) != cookie
        if changed:
            # 先写回账号 cookie.txt，再执行 perform_sync 更新 WIZ/XSRF/模型缓存。
            ga.write_secret_file(acct._account_dir(account_id) / "cookie.txt", new_cookie + "\n")  # noqa: SLF001
            try:
                acct.refresh_account(account_id, timeout=90)
            except Exception as exc:  # noqa: BLE001
                _mark(
                    account_id,
                    label=label,
                    status="cookie-updated-sync-failed",
                    last_success=_now(),
                    cookie_changed=True,
                    url=final_url,
                    title=title,
                    error=str(exc),
                )
                return {"status": "cookie-updated-sync-failed", "error": str(exc), "url": final_url}
        _mark(
            account_id,
            label=label,
            status="ok",
            last_success=_now(),
            cookie_changed=changed,
            url=final_url,
            title=title,
            error="",
        )
        return {"status": "ok", "cookie_changed": changed, "url": final_url, "title": title}
    except Exception as exc:  # noqa: BLE001
        _mark(account_id, label=label, status="error", error=str(exc), url="")
        return {"status": "error", "error": str(exc)}
    finally:
        try:
            if page is not None:
                page.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if context is not None:
                context.close()
        except Exception:  # noqa: BLE001
            pass


def run_once(*, headless: bool = True, account_id: str = "") -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[keeper] 缺少 playwright，请使用 Dockerfile.keeper 镜像或 pip install playwright && playwright install chromium", file=sys.stderr)
        return 2

    accounts = acct.list_accounts()
    if account_id:
        accounts = [a for a in accounts if a.get("id") == account_id]
    if not accounts:
        print("[keeper] 没有可用账号，等待导入", flush=True)
        _write_status({"accounts": {}, "last_run": _now(), "last_result": "no-accounts"})
        return 0

    failed = 0
    with sync_playwright() as playwright:
        for idx, item in enumerate(accounts):
            aid = str(item.get("id") or "")
            if not aid or not item.get("enabled", True):
                continue
            print(f"[keeper] {_now()} 检查账号 {aid} ({item.get('label') or aid})", flush=True)
            result = _run_one(playwright, aid, headless=headless)
            print(f"[keeper] {aid}: {json.dumps(result, ensure_ascii=False)}", flush=True)
            if result.get("status") not in ("ok", "cookie-updated-sync-failed"):
                failed += 1
            if idx + 1 < len(accounts):
                time.sleep(2)
    _write_status({**_read_status(), "last_run": _now(), "last_result": "ok" if failed == 0 else "partial-failure"})
    return 0 if failed == 0 else 1


def run_forever(*, interval: int, jitter: int, headless: bool) -> int:
    global _STOP
    _write_status({"accounts": {}, "started_at": _now(), "last_result": "starting"})
    print(f"[keeper] 启动：interval={interval}s jitter={jitter}s headless={headless}", flush=True)
    while not _STOP:
        started = time.monotonic()
        try:
            run_once(headless=headless)
        except Exception:  # noqa: BLE001
            print("[keeper] 本轮执行异常:\n" + traceback.format_exc(), file=sys.stderr, flush=True)
            _write_status({**_read_status(), "last_run": _now(), "last_result": "error"})
        elapsed = time.monotonic() - started
        wait = max(30.0, interval - elapsed) + random.uniform(0, max(0, jitter))
        end = time.monotonic() + wait
        while not _STOP and time.monotonic() < end:
            time.sleep(min(5.0, max(0.2, end - time.monotonic())))
    print("[keeper] 已停止", flush=True)
    _write_status({**_read_status(), "last_result": "stopped"})
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    return run_forever(interval=max(60, args.interval), jitter=max(0, args.jitter), headless=not args.headful)


def cmd_once(args: argparse.Namespace) -> int:
    return run_once(headless=not args.headful, account_id=args.account or "")


def cmd_status(args: argparse.Namespace) -> int:
    print(json.dumps(_read_status(), ensure_ascii=False, indent=2))
    return 0


def _handle_signal(_signum: int, _frame: Any) -> None:
    global _STOP
    _STOP = True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agx2api-cookie-keeper", description="Gemini 网页端 Cookie 保活守护进程")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="持续运行（默认每 15 分钟一轮）")
    p_run.add_argument("--interval", type=int, default=int(os.environ.get("KEEPER_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS)))
    p_run.add_argument("--jitter", type=int, default=int(os.environ.get("KEEPER_JITTER_SECONDS", DEFAULT_JITTER_SECONDS)))
    p_run.add_argument("--headful", action="store_true", help="显示浏览器窗口（本机调试用）")
    p_run.set_defaults(func=cmd_run)

    p_once = sub.add_parser("once", help="只执行一轮")
    p_once.add_argument("--account", default="", help="只检查指定账号 ID")
    p_once.add_argument("--headful", action="store_true")
    p_once.set_defaults(func=cmd_once)

    p_status = sub.add_parser("status", help="查看最近一次保活状态")
    p_status.set_defaults(func=cmd_status)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    raise SystemExit(main())
