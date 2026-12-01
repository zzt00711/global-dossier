#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Global Dossier 鉴权：Okta OAuth2 access_token 缓存 / refresh / 自动登录兜底。

GD 的 API 必须携带 ``x-authorization-token: Bearer <access_token>`` 与
``user-type: external``，否则返回 401 "Malformed Authorization header"。

- access_token 有效期 30 分钟（expires_in=1800）
- refresh_token 可纯 HTTP 续期（每次刷新会轮换，需回写缓存）
- refresh_token 失效时用 Playwright 打开门户，自动填账号密码，捕获 /v1/token 响应

账号来源：环境变量 GD_USER / GD_PASS > 项目 .env
无头模式：环境变量 GD_HEADLESS=1（服务器/无桌面环境使用）
"""
import json
import os
import time
from pathlib import Path

from curl_cffi import requests as cr

ISSUER = "https://auth.uspto.gov/oauth2/aus4qv50b0BRaFZMp4h7"
CLIENT_ID = "0oa8chjofqpvy1EXW4h7"
SCOPE = "openid profile email offline_access"
PORTAL = "https://globaldossier.uspto.gov/"
TOKEN_FILE = Path(__file__).parent / ".gd_token.json"
SKEW = 120  # 提前刷新（秒），避免临界过期


class GDAuthError(RuntimeError):
    pass


def load_env(path: Path = Path(__file__).parent / ".env") -> dict:
    """读取 .env 键值（与 gd_helper.load_env 同规则，避免循环导入）。"""
    env = {}
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class GDAuth:
    def __init__(self, token_file: Path = TOKEN_FILE):
        self.token_file = Path(token_file)
        self._data = self._load()

    # ── 缓存 ──
    def _load(self) -> dict:
        try:
            return json.loads(self.token_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save(self, data: dict) -> None:
        self.token_file.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
        self._data = data

    def _valid(self, data: dict) -> bool:
        return bool(data.get("access_token")) and \
            float(data.get("expires_at") or 0) - SKEW > time.time()

    # ── 对外入口 ──
    def token(self, force: bool = False) -> str:
        """返回有效 access_token；必要时 refresh，最后兜底浏览器登录。"""
        if not force and self._valid(self._data):
            return self._data["access_token"]
        rt = self._data.get("refresh_token")
        if rt:
            try:
                return self._refresh(rt)
            except Exception as e:
                print(f"  [GD 鉴权] refresh 失败({str(e)[:120]})，转浏览器登录 ...", flush=True)
                # 多进程并发刷新时 refresh_token 可能已被另一进程轮换，先重读缓存
                self._data = self._load()
                if self._valid(self._data):
                    return self._data["access_token"]
        return self._login()

    # ── refresh_token 续期 ──
    def _refresh(self, refresh_token: str) -> str:
        r = cr.post(f"{ISSUER}/v1/token", data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": CLIENT_ID,
        }, timeout=40)
        if r.status_code != 200:
            raise GDAuthError(f"HTTP {r.status_code}: {r.text[:200]}")
        body = r.json()
        if not body.get("access_token"):
            raise GDAuthError(f"响应无 access_token: {str(body)[:200]}")
        body.setdefault("refresh_token", refresh_token)  # 未轮换时沿用旧值
        self._store(body)
        return body["access_token"]

    def _store(self, body: dict) -> None:
        body["expires_at"] = time.time() + int(body.get("expires_in") or 1800)
        self._save(body)

    # ── 浏览器自动登录（refresh 失效兜底）──
    def _login(self) -> str:
        env = load_env()
        user = os.environ.get("GD_USER") or env.get("GD_USER", "")
        pwd = os.environ.get("GD_PASS") or env.get("GD_PASS", "")
        if not user or not pwd:
            raise GDAuthError("缺少 GD_USER / GD_PASS（放入环境变量或项目 .env）")
        headless = str(os.environ.get("GD_HEADLESS") or env.get("GD_HEADLESS") or "0") \
            .strip().lower() in ("1", "true", "yes", "on")
        from playwright.sync_api import sync_playwright

        captured = {}

        def on_resp(resp):
            if "/v1/token" in resp.url and resp.request.method == "POST":
                try:
                    body = resp.json()
                except Exception:
                    return
                if body.get("access_token"):
                    captured.update(body)

        print("  [GD 鉴权] 打开浏览器登录 Global Dossier ...", flush=True)
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=headless,
                args=["--disable-blink-features=AutomationControlled"])
            ctx = browser.new_context(locale="en-US",
                                      viewport={"width": 1400, "height": 900})
            page = ctx.new_page()
            page.on("response", on_resp)
            try:
                page.goto(PORTAL, timeout=120000)
                page.wait_for_timeout(6000)
                if "auth.uspto.gov" in page.url:
                    page.fill("input[name='identifier']", user)
                    page.get_by_role("button", name="Next").first.click()
                    page.wait_for_timeout(6000)
                    page.fill("input[name='credentials.passcode']", pwd)
                    page.get_by_role("button", name="Verify").first.click()
                deadline = time.time() + 120
                while time.time() < deadline and not captured:
                    page.wait_for_timeout(1000)
            finally:
                browser.close()
        if not captured:
            raise GDAuthError("自动登录未捕获到 token（检查账号或改为 GD_HEADLESS=0 观察页面）")
        self._store(captured)
        print("  [GD 鉴权] 登录成功，token 已缓存", flush=True)
        return captured["access_token"]
