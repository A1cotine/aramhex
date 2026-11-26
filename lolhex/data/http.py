"""公开数据源的最小 HTTP 封装：超时、重试、限速。"""

from __future__ import annotations

import json
import threading
import time

import requests

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0 Safari/537.36"
)

_tls = threading.local()
_lock = threading.Lock()
_last_request: float | None = None
# 两次请求之间至少间隔多少秒；所有数据源共用，保证低频。
MIN_INTERVAL = 0.35


class FetchError(RuntimeError):
    pass


def _new_session() -> requests.Session:
    sess = requests.Session()
    sess.headers.update({"User-Agent": UA, "Accept": "application/json,*/*"})
    return sess


# 保留主线程兼容引用；外部旧代码或测试替换 _session 时自动生效
_main_session = _new_session()
_tls.session = _main_session
_session = _main_session


def _get_session() -> requests.Session:
    """每线程独立 Session，避免跨线程共享 requests.Session 引发连接池竞争。"""
    if _session is not _main_session:
        return _session
    sess = getattr(_tls, "session", None)
    if sess is None:
        sess = _new_session()
        _tls.session = sess
    return sess


def _split_timeout(timeout):
    if isinstance(timeout, (int, float)):
        return (min(6.0, float(timeout)), float(timeout))
    return timeout


def _throttle() -> None:
    global _last_request
    with _lock:
        now = time.monotonic()
        target = now if _last_request is None else max(now, _last_request + MIN_INTERVAL)
        _last_request = target
    wait = target - now
    if wait > 0:
        time.sleep(wait)


def get(url: str, *, timeout: float = 20, retries: int = 2, referer: str | None = None) -> requests.Response:
    headers = {"Referer": referer} if referer else None
    last: Exception | None = None
    sess = _get_session()
    req_timeout = _split_timeout(timeout)
    for attempt in range(retries + 1):
        _throttle()
        try:
            r = sess.get(url, timeout=req_timeout, headers=headers)
            if r.status_code == 200:
                return r
            last = FetchError(f"HTTP {r.status_code} {url}")
            if 400 <= r.status_code < 500 and r.status_code != 429:
                break
        except requests.RequestException as e:  # 连接错误、超时
            last = e
        if attempt < retries:
            time.sleep(0.8 * (attempt + 1))
    raise FetchError(str(last))


def get_json(url: str, **kw):
    r = get(url, **kw)
    # 腾讯部分 .js 文件本身就是 JSON；统一用 utf-8 解。
    return json.loads(r.content.decode("utf-8-sig"))


def fetch(url: str, *, timeout: float = 30, headers: dict | None = None, on_bytes=None,
          request=None, session: requests.Session | None = None, max_bytes: int | None = None,
          total_timeout: float | None = 120.0) -> bytes:
    """边下边报进度的下载（更新文件、统计数据用）：每收到一块就调 on_bytes(这一块的字节数)。"""
    if request is not None:
        get_response = request
    elif session is not None:
        get_response = session.get
    else:
        get_response = requests.get
    req_timeout = _split_timeout(timeout)
    deadline = (time.monotonic() + float(total_timeout)) if total_timeout is not None and total_timeout > 0 else None
    with get_response(url, headers=headers, timeout=req_timeout, stream=True) as r:
        r.raise_for_status()
        if max_bytes is not None:
            resp_headers = getattr(r, "headers", None)
            cl = resp_headers.get("Content-Length") if hasattr(resp_headers, "get") else None
            if cl is not None:
                try:
                    content_len = int(str(cl).strip())
                except ValueError:
                    content_len = None
                if content_len is not None and content_len > max_bytes:
                    raise FetchError(f"响应超过大小上限（{max_bytes} 字节）：{url}")
        chunks = []
        total = 0
        for chunk in r.iter_content(64 * 1024):
            if deadline is not None and time.monotonic() > deadline:
                raise FetchError(f"下载超过总超时上限（{total_timeout:.0f} 秒）：{url}")
            if not chunk:
                continue
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise FetchError(f"响应超过大小上限（{max_bytes} 字节）：{url}")
            chunks.append(chunk)
            if on_bytes:
                on_bytes(len(chunk))
        return b"".join(chunks)


def head_ok(url: str, timeout: float = 10) -> bool:
    _throttle()
    try:
        r = _get_session().head(url, timeout=_split_timeout(timeout), allow_redirects=True)
        return r.status_code == 200
    except requests.RequestException:
        return False
