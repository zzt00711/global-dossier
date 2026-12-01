#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Global Dossier（GD）客户端适配器。

只实现 runner/fetch.py 需要的四个方法：family / doc_list / doc_content /
download_pdf（外加 probe_size），签名与 OpdClient 对齐，可直接传给
fetch.collect(client=...)。

鉴权复用仓库根目录 gd_auth.GDAuth（.gd_token.json 缓存 + refresh + Playwright
登录兜底），HTTP 细节与根目录 gd_helper.GDClient 一致；这里不 import gd_helper，
避免把 OCR / PyMuPDF 等重依赖带进 Actions。
"""

from __future__ import annotations

import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from curl_cffi import requests as cr

RUNNER_DIR = Path(__file__).resolve().parent
REPO_ROOT = RUNNER_DIR.parent
for _p in (str(REPO_ROOT), str(RUNNER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gd_auth import GDAuth, GDAuthError  # noqa: E402

from opd import OpdError  # noqa: E402

HOST = "https://d1kazzu6rbodne.cloudfront.net"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

_DATE_MDY = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})")
_DATE_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def _iso_date(value: Any, epoch: Any = None) -> str:
    """GD 的 MM/DD/YYYY（或毫秒时间戳）统一成 YYYY-MM-DD。

    fetch._date_key 只按字符串去横线排序，MM/DD/YYYY 会排错，必须在这里归一化。
    """
    s = str(value or "").strip()
    m = _DATE_MDY.match(s)
    if m:
        return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    if _DATE_ISO.match(s):
        return s[:10]
    try:
        if epoch:
            return datetime.fromtimestamp(
                float(epoch) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    return ""


def _strip_pub_kind(raw: str) -> str:
    """CN118742829A -> 118742829；family 接口带 kind 后缀会回 HTTP 417。"""
    s = re.sub(r"[\s\-]", "", (raw or "").strip().upper())
    if s.startswith("CN"):
        s = s[2:]
    return re.sub(r"[A-Z]\d?$", "", s)


def _clean_name(desc: str) -> str:
    """去掉 GD 文书名尾巴上的 (TRANSLATED) / (ORIGINAL)。"""
    return re.sub(r"\s*\((TRANSLATED|ORIGINAL)\)\s*$", "", desc or "", flags=re.I).strip()


class GDClient:
    """fetch.collect 所需的 GD 数据源客户端。SOURCE 用作数据源判别。"""

    SOURCE = "gd"

    def __init__(self, retries: int = 3, timeout: int = 60, min_gap: float = 0.6):
        self.retries = retries
        self.timeout = timeout
        self.min_gap = min_gap
        self._last = 0.0
        self.auth = GDAuth()
        # (country, app_num) -> docNumber；doclist 返回，doccontent 路径要用
        self._docnum: dict[tuple[str, str], str] = {}
        self._docs: dict[tuple[str, str, str], int] = {}
        self._dates: dict[tuple[str, str, str], str] = {}
        # 内部标记 url -> (country, app_num, doc_number, pages, doc_id)
        self._markers: dict[str, tuple[str, str, str, int, str]] = {}

    # ── HTTP ──
    def _token(self, force: bool = False) -> str:
        # 线上（Actions）由 gd-token.yml 定时续期后注入 GD_ACCESS_TOKEN，
        # 任务自身不刷新，避免 refresh token 轮换被并发顶掉。
        if not force:
            injected = os.environ.get("GD_ACCESS_TOKEN", "").strip()
            if injected:
                return injected
        elif os.environ.get("GD_ACCESS_TOKEN", "").strip():
            raise OpdError(
                "AUTH",
                "Global Dossier 访问令牌已过期（线上由 gd-token.yml 每 5 分钟续期），请稍后重提",
            )
        try:
            return self.auth.token(force=force)
        except GDAuthError as exc:
            raise OpdError("AUTH", f"Global Dossier 鉴权失败: {exc}") from exc

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": UA,
            "user-type": "external",
            "x-authorization-token": f"Bearer {self._token()}",
            "accept": "application/json, text/plain, */*",
            "accept-language": "en-US,en;q=0.9",
            "origin": "https://globaldossier.uspto.gov",
            "referer": "https://globaldossier.uspto.gov/",
        }

    def _throttle(self) -> None:
        gap = self.min_gap + random.uniform(0, self.min_gap)
        wait = self._last + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def _get(self, url: str, stream: bool = False, timeout: float | None = None) -> Any:
        last = ""
        renewed = False
        for attempt in range(1, self.retries + 1):
            self._throttle()
            try:
                r = cr.get(url, impersonate="chrome", timeout=timeout or self.timeout,
                           headers=self._headers(), stream=stream)
            except Exception as exc:  # 网络抖动
                last = str(exc)[:160]
                time.sleep(min(8.0, 2 ** attempt + random.random()))
                continue
            if r.status_code == 401 and not renewed:
                renewed = True
                r.close()
                self._token(force=True)
                continue
            if r.status_code == 429:
                raw = (r.headers.get("Retry-After") or "").strip()
                wait = float(raw) if raw.replace(".", "").isdigit() \
                    else min(3 * 2 ** (attempt - 1), 60)
                r.close()
                print(f"  [GD 429] 等待 {wait:.1f}s 后重试（{attempt}/{self.retries}）")
                time.sleep(wait)
                continue
            if r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                r.close()
                time.sleep(min(8.0, 3 * attempt + random.random()))
                continue
            return r
        raise OpdError("NETWORK", f"Global Dossier 请求失败: {url}（{last or '重试耗尽'}）")

    # ── 同族 ──
    def family(self, cn_pub: str) -> list[dict[str, Any]]:
        """按 CN 公开号查同族，转成 fetch 期望的成员结构。"""
        num = _strip_pub_kind(cn_pub)
        if not num:
            raise OpdError("BAD_INPUT", f"无法识别的 CN 公开号: {cn_pub!r}")
        r = self._get(f"{HOST}/patent-family/svc/family/publication/CN/{num}")
        if r.status_code != 200:
            raise OpdError("HTTP", f"同族查询 {cn_pub} 失败 HTTP {r.status_code}: {r.text[:160]}")
        rows = (r.json() or {}).get("list") or []
        members: list[dict[str, Any]] = []
        for row in rows:
            cc = str(row.get("countryCode") or "").strip().upper()
            app = str(row.get("appNum") or "").strip()
            if not cc or not app:
                continue
            kind = str(row.get("kindCode") or "").strip()
            pubs = []
            for pub in row.get("pubList") or []:
                pnum = str(pub.get("pubNum") or "").strip()
                if pnum:
                    pubs.append(f"{str(pub.get('pubCountry') or '').upper()}"
                                f"{pnum}{pub.get('kindCode') or ''}")
            members.append({
                "family_id": None,  # GD 同族接口不返回 family id
                "country": cc,
                # PCT 成员形如 KR.PCT/KR2021/018768.W，parse_member_num 可解析，
                # 但 doclist 无国家局案卷，由 doc_list 抛 SKIP 标记
                "app_num": f"{cc}.{app}.{kind}" if kind else f"{cc}.{app}",
                "app_date": _iso_date(row.get("appDateStr"), row.get("appDate")),
                "pub_nums": pubs,
                "info_exist": "",
            })
        if not members:
            raise OpdError("EMPTY", f"Global Dossier 未返回 {cn_pub} 的同族成员")
        return members

    # ── 文书列表 ──
    def doc_list(
        self,
        input_parts: dict[str, str],
        app_parts: dict[str, str],
        refr_type: str = "publication",
    ) -> dict[str, Any]:
        cc = str(app_parts.get("CNTRY_CD_PART") or "").strip().upper()
        app = str(app_parts.get("NUM_PART") or "").strip()
        kind = str(app_parts.get("KIND_CD_PART") or "").strip()
        if "/" in app:
            raise OpdError("SKIP", f"{cc} {app} 是 PCT 国际阶段成员，无国家局案卷，已跳过")
        if not cc or not app:
            raise OpdError("BAD_INPUT", f"无法识别的申请号: {app_parts}")
        url = f"{HOST}/doc-list/svc/doclist/{cc}/{app}" + (f"/{kind}" if kind else "")
        r = self._get(url)
        if r.status_code == 404:
            raise OpdError("NOT_FOUND", f"Global Dossier 无 {cc}/{app}/{kind} 的文书列表（HTTP 404）")
        if r.status_code != 200:
            raise OpdError("HTTP", f"文书列表 {cc}/{app} 失败 HTTP {r.status_code}: {r.text[:160]}")
        data = r.json() or {}
        if data.get("error"):
            raise OpdError("ERROR", f"文书列表 {cc}/{app} 返回错误: {str(data.get('error'))[:160]}")

        docs: list[dict[str, Any]] = []
        seen: set[str] = set()
        for d in data.get("docs") or []:
            doc_id = str(d.get("docId") or "").strip()
            if not doc_id or doc_id in seen:
                continue
            code = str(d.get("docCode") or "").strip().upper()
            if code.endswith(("-JP", "-KR", "-CN")):
                continue  # 原文（非英文译本），保留英文译本
            desc = str(d.get("docDesc") or "").strip()
            if re.search(r"\((ORIGINAL)\)\s*$", desc, re.I):
                continue
            name = _clean_name(desc) or desc
            pages = int(d.get("numberOfPages") or 1) or 1
            date = _iso_date(d.get("legalDateStr"), d.get("legalDate"))
            seen.add(doc_id)
            self._docs[(cc, app, doc_id)] = pages
            self._dates[(cc, app, doc_id)] = date
            docs.append({
                "doc_id": doc_id,
                "name": name,
                "name_en": name,
                "date": date,
                "group": str(d.get("docGroupCode") or ""),
            })
        self._docnum[(cc, app)] = str(data.get("docNumber") or "")
        return {"docs": docs, "title": str(data.get("title") or "")}

    # ── 文书直链（内部标记，下载时再拼真实 URL）──
    def doc_content(
        self,
        input_parts: dict[str, str],
        app_parts: dict[str, str],
        doc_id: str,
        file_type: str = "PDF",
        refr_type: str = "publication",
    ) -> dict[str, Any]:
        cc = str(app_parts.get("CNTRY_CD_PART") or "").strip().upper()
        app = str(app_parts.get("NUM_PART") or "").strip()
        key = (cc, app, doc_id)
        num = self._docnum.get((cc, app)) or app
        pages = self._docs.get(key) or 1
        marker = f"gd://{cc}/{app}/{num}/{pages}/{doc_id}"
        self._markers[marker] = (cc, app, num, pages, doc_id)
        return {
            "doc_url": marker,
            "tender_date": self._dates.get(key, ""),
            "app_num": f"{cc}.{app}",
        }

    @staticmethod
    def _candidates(cc: str, app: str, num: str) -> list[str]:
        """US 用 appNum；其他局依次试 appNum / 去后缀 docNumber / 带 kind docNumber。"""
        cands = [app]
        if cc != "US":
            cands += [num.rsplit(".", 1)[0], num]
        cands += [num]
        return [c for c in dict.fromkeys(cands) if c]

    @staticmethod
    def _content_url(cc: str, num: str, doc_id: str, pages: int) -> str:
        return f"{HOST}/doc-content/svc/doccontent/{cc}/{num}/{doc_id}/{pages}/PDF"

    def _resolve(self, marker: str) -> tuple[str, str, str, int, str]:
        info = self._markers.get(marker)
        if not info:
            raise OpdError("NO_URL", f"未知的 GD 文书地址: {marker}")
        return info

    # ── 下载 ──
    def download_pdf(self, doc_url: str, dest: Path, timeout: int = 300) -> int:
        cc, app, num, pages, doc_id = self._resolve(doc_url)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        last = ""
        for cand in self._candidates(cc, app, num):
            r = None
            try:
                r = self._get(self._content_url(cc, cand, doc_id, pages),
                              stream=True, timeout=timeout)
                if r.status_code != 200:
                    last = f"HTTP {r.status_code}（{cand}）"
                    continue
                if "application/pdf" not in (r.headers.get("Content-Type") or "").lower():
                    last = f"非 PDF 响应（{cand}）"
                    continue
                size = 0
                first = b""
                with part.open("wb") as fh:
                    for chunk in r.iter_content(65536):
                        if not chunk:
                            continue
                        if not first:
                            first = chunk[:5]
                            if not first.startswith(b"%PDF"):
                                raise OpdError("NOT_PDF", f"响应不是 PDF: {first!r}")
                        fh.write(chunk)
                        size += len(chunk)
                os.replace(part, dest)
                return size
            except OpdError as exc:
                part.unlink(missing_ok=True)
                if exc.status == "AUTH":
                    raise
                last = str(exc)  # 单个候选失败（如 KR 400）继续试下一个
            except Exception as exc:
                part.unlink(missing_ok=True)
                last = str(exc)[:160]
            finally:
                if r is not None:
                    r.close()
            time.sleep(1.0)
        raise OpdError("DOWNLOAD", f"{cc} {doc_id} PDF 下载失败: {last or '无可用下载地址'}")

    def probe_size(self, doc_url: str, timeout: int = 30) -> int | None:
        """只读 Content-Length，供 meta_only 文书填大小；不落盘。"""
        try:
            cc, app, num, pages, doc_id = self._resolve(doc_url)
        except OpdError:
            return None
        for cand in self._candidates(cc, app, num):
            r = None
            try:
                r = self._get(self._content_url(cc, cand, doc_id, pages),
                              stream=True, timeout=timeout)
                if r.status_code != 200:
                    continue
                if "application/pdf" not in (r.headers.get("Content-Type") or "").lower():
                    continue
                raw = (r.headers.get("Content-Length") or "").strip()
                if raw.isdigit():
                    return int(raw)
            finally:
                if r is not None:
                    r.close()
        return None
