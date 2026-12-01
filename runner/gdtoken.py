# -*- coding: utf-8 -*-
"""Global Dossier token 兜底刷新器（线上专用）。

GitHub Actions 里不能走 Playwright 登录（Okta 强制 MFA），因此线上采用
"单点续期"：由 gd-token.yml 定时调用本脚本刷新，把 refresh_token /
access_token / 过期时间写回仓库 Variables；业务任务只读 access_token，
自己绝不刷新，避免 refresh token 轮换被并发顶掉。

本地调试可加 --print 直接打印 access_token。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

import requests

API = "https://api.github.com"
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

VAR_REFRESH = "GD_REFRESH_TOKEN"
VAR_ACCESS = "GD_ACCESS_TOKEN"
VAR_EXPIRES = "GD_TOKEN_EXPIRES"


def _headers() -> dict[str, str]:
    pat = os.environ.get("GH_PAT", "").strip()
    if not pat:
        raise SystemExit("缺少 GH_PAT（需要 variables 读写权限）")
    return {"Authorization": f"token {pat}", "Accept": "application/vnd.github+json"}


def _repo() -> str:
    repo = os.environ.get("REPO", "").strip()
    if not repo:
        raise SystemExit("缺少 REPO（形如 owner/name）")
    return repo


def read_var(name: str) -> str:
    r = requests.get(f"{API}/repos/{_repo()}/actions/variables/{name}", headers=_headers(), timeout=30)
    if r.status_code == 404:
        return ""
    r.raise_for_status()
    return r.json().get("value", "")


def write_var(name: str, value: str) -> None:
    """存在则 PATCH，不存在则创建。"""
    h = _headers()
    r = requests.patch(f"{API}/repos/{_repo()}/actions/variables/{name}",
                       headers=h, data=json.dumps({"name": name, "value": value}), timeout=30)
    if r.status_code == 404:
        r = requests.post(f"{API}/repos/{_repo()}/actions/variables",
                          headers=h, data=json.dumps({"name": name, "value": value}), timeout=30)
    r.raise_for_status()


def refresh() -> dict:
    """用 Variables 里的 refresh_token 换新 token，并把轮换结果写回。"""
    from gd_auth import GDAuth

    old = read_var(VAR_REFRESH) or os.environ.get(VAR_REFRESH, "")
    if not old:
        raise SystemExit(f"仓库变量 {VAR_REFRESH} 为空，请先写入一个有效 refresh_token")

    cache = Path(tempfile.mkdtemp()) / "token.json"
    cache.write_text(json.dumps({"refresh_token": old}), encoding="utf-8")
    access = GDAuth(token_file=cache).token(force=True)
    data = json.loads(cache.read_text(encoding="utf-8"))

    new_refresh = data.get("refresh_token") or old
    expires = int(data.get("expires_at") or (time.time() + 1800))
    write_var(VAR_REFRESH, new_refresh)
    write_var(VAR_ACCESS, access)
    write_var(VAR_EXPIRES, str(expires))
    return {"access": access, "expires_at": expires, "rotated": new_refresh != old}


if __name__ == "__main__":
    try:
        info = refresh()
    except Exception as exc:  # noqa: BLE001
        print(f"token 刷新失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
    left = max(0, info["expires_at"] - int(time.time()))
    print(f"token 已刷新：有效期 {left}s，refresh_token{'已轮换' if info['rotated'] else '未变化'}")
    if "--print" in sys.argv:
        print(info["access"])
