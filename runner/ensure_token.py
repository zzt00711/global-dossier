#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务任务前置：确保 GD_ACCESS_TOKEN 可用。

gd-token.yml 的 cron 会被 GitHub 延迟（实测部署后 20+ 分钟一次都没跑），
而 access token 只有 30 分钟，一旦拖着不续期，任务就会在 GD 401 上失败。
这里在任务开始时读仓库变量里的过期时间：快过期/已过期且没有续期任务在跑时，
触发一次 gd-token.yml 并等它写完，再把新 token 写进 $GITHUB_ENV 供后续步骤使用。

任务自身仍然不直接刷新 token，refresh token 的轮换始终只发生在 gd-token.yml。
"""

from __future__ import annotations

import os
import sys
import time

import requests

API = "https://api.github.com"
VAR_ACCESS = "GD_ACCESS_TOKEN"
VAR_EXPIRES = "GD_TOKEN_EXPIRES"
MIN_LEFT = 300  # 剩余不足 5 分钟即视为不可用
WAIT_LIMIT = 300  # 最多等续期 5 分钟


def _headers() -> dict[str, str]:
    pat = os.environ.get("GH_PAT", "").strip()
    if not pat:
        raise SystemExit("缺少 GH_PAT（需要 variables 读写 + actions 权限）")
    return {"Authorization": f"token {pat}", "Accept": "application/vnd.github+json"}


def _repo() -> str:
    repo = os.environ.get("REPO", "").strip()
    if not repo:
        raise SystemExit("缺少 REPO（形如 owner/name）")
    return repo


def read_var(name: str) -> str:
    r = requests.get(f"{API}/repos/{_repo()}/actions/variables/{name}",
                     headers=_headers(), timeout=30)
    if r.status_code == 404:
        return ""
    r.raise_for_status()
    return r.json().get("value", "")


def _left() -> int:
    try:
        return int(read_var(VAR_EXPIRES) or 0) - int(time.time())
    except ValueError:
        return -1


def _broker_running() -> bool:
    r = requests.get(f"{API}/repos/{_repo()}/actions/workflows/gd-token.yml/runs",
                     headers=_headers(), params={"per_page": 5}, timeout=30)
    r.raise_for_status()
    return any(run.get("status") in ("queued", "in_progress", "waiting", "requested")
               for run in r.json().get("workflow_runs", []))


def _dispatch() -> bool:
    """只触发一次；重复触发会让两次刷新互相顶掉 refresh token。"""
    r = requests.post(f"{API}/repos/{_repo()}/actions/workflows/gd-token.yml/dispatches",
                      headers=_headers(), json={"ref": "main"}, timeout=30)
    if r.status_code not in (200, 201, 204):
        print(f"触发 gd-token.yml 失败: HTTP {r.status_code} {r.text[:200]}")
        return False
    print("已触发 gd-token.yml 续期", flush=True)
    return True


def _inject(token: str) -> None:
    path = os.environ.get("GITHUB_ENV")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"GD_ACCESS_TOKEN={token}\n")
    print("已注入 GD_ACCESS_TOKEN", flush=True)


def main() -> int:
    token = read_var(VAR_ACCESS)
    left = _left()
    print(f"GD token 剩余 {left}s", flush=True)
    if token and left >= MIN_LEFT:
        _inject(token)
        return 0

    if not _broker_running() and not _dispatch():
        return 1

    deadline = time.time() + WAIT_LIMIT
    while time.time() < deadline:
        time.sleep(10)
        left = _left()
        token = read_var(VAR_ACCESS)
        if token and left >= MIN_LEFT:
            print(f"token 已续期，剩余 {left}s", flush=True)
            _inject(token)
            return 0

    print("等待 GD token 续期超时，请检查 gd-token.yml 运行日志", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
