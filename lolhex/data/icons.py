"""装备、召唤师技能的小图标：按需从腾讯 CDN 下载到本地，界面用本地文件显示。

界面线程只查本地文件，不等网络：没有就先返回 None（界面先显示文字），同时交给后台线程下载；
下载完成后 version 加一，界面据此重新渲染。
本地没有的先从内置的 item_icons.json（1.1.2，scripts/update_static.py 生成）解出来，连不上腾讯也有图标；
解出来的文件日期记成过期，联网时照样换成最新的。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import http

log = logging.getLogger(__name__)
MAX_AGE_S = 14 * 86400  # 图标很少变；两周后顺手重下一次，跟上版本改图
MAX_ICON_BYTES = 512 * 1024  # 单个图标大小上限 512 KB，防止异常大响应耗尽内存
BUNDLED = Path(__file__).with_name("item_icons.json")
_bundled: dict[str, dict[str, str]] | None = None


def _replace_with_retry(tmp: Path, dst: Path, attempts: int = 4) -> None:
    """原子替换图标文件：Windows 遇到杀毒/渲染短暂占用时退避重试。"""
    for attempt in range(attempts):
        try:
            tmp.replace(dst)
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == attempts - 1:
                raise
            time.sleep(0.02 * (attempt + 1))


class _LazyPool:
    """按需创建 ThreadPoolExecutor：allow_network=False 时不提前建线程池，同时兼容 ._threads 与 .shutdown()。"""
    def __init__(self, workers: int):
        self._workers = workers
        self._executor: ThreadPoolExecutor | None = None
        self._lock = threading.Lock()

    @property
    def _threads(self) -> set:
        return self._executor._threads if self._executor is not None else set()

    def submit(self, fn, *args, **kwargs):
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix="icons")
            ex = self._executor
        return ex.submit(fn, *args, **kwargs)

    def shutdown(self, wait: bool = True, **kwargs) -> None:
        with self._lock:
            ex, self._executor = self._executor, None
        if ex is not None:
            ex.shutdown(wait=wait, **kwargs)


def bundled_icons(path: Path = BUNDLED) -> dict[str, dict[str, str]]:
    """内置图标 {kind: {key: PNG 的 base64}}；没有或坏了返回空。读一次就记住。"""
    global _bundled
    if _bundled is not None and path == BUNDLED:
        return _bundled
    try:
        d = json.loads(path.read_text(encoding="utf-8"))["icons"]
        out = {k: v for k, v in d.items() if isinstance(v, dict)}
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.info("内置图标读不到：%s", e)
        out = {}
    if path == BUNDLED:
        _bundled = out
    return out


class IconCache:
    def __init__(self, folder: Path, workers: int = 4, *, allow_network: bool = True):
        self.folder = folder
        self.version = 0
        self.allow_network = allow_network
        self._pending: set[str] = set()
        self._failed: dict[str, float] = {}
        # Only successfully decoded bundled keys enter this set (bounded by the
        # reviewed snapshot). Compare cached bytes once per process, not per paint.
        self._bundled_ready: set[tuple[str, str]] = set()
        self._bundled_paths: dict[tuple[str, str], str] = {}
        self._bundled_missing: set[tuple[str, str]] = set()
        self._lock = threading.Lock()
        self._pool = _LazyPool(workers)

    def local(self, kind: str, key: str, url: str | None) -> str | None:
        """本地图标路径（给 Qt 富文本 <img> 用），还没有就后台下载并返回 None。"""
        if not key:
            return None
        skey = str(key)
        bundled_key = (kind, skey)
        if not self.allow_network:
            cached = self._bundled_paths.get(bundled_key)
            if cached is not None:
                return cached
            if bundled_key in self._bundled_missing:
                return None
            path = self.folder / kind / f"{skey}.png"
            if bundled_key not in self._bundled_ready:
                changed = self._unpack(kind, skey, path)
                if changed is not None:
                    posix = path.as_posix()
                    with self._lock:
                        self._bundled_ready.add(bundled_key)
                        self._bundled_paths[bundled_key] = posix
                        if changed:
                            self.version += 1
                    return posix
            if path.exists():
                posix = path.as_posix()
                with self._lock:
                    self._bundled_paths[bundled_key] = posix
                return posix
            with self._lock:
                if len(self._bundled_missing) < 4096:
                    self._bundled_missing.add(bundled_key)
            return None
        path = self.folder / kind / f"{skey}.png"
        if not path.exists():
            self._unpack(kind, skey, path)
        fresh = path.exists() and time.time() - path.stat().st_mtime < MAX_AGE_S
        if not fresh and url and self.allow_network:
            self._fetch(path, url)
        return path.as_posix() if path.exists() else None

    @staticmethod
    def _unpack(kind: str, key: str, path: Path) -> bool | None:
        blob = (bundled_icons().get(kind) or {}).get(key)
        if not blob:
            return None
        tmp: Path | None = None
        try:
            body = base64.b64decode(blob)
            if path.is_file() and path.read_bytes() == body:
                return False
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")
            tmp.write_bytes(body)
            _replace_with_retry(tmp, path)
            tmp = None
            old = time.time() - MAX_AGE_S - 1
            os.utime(path, (old, old))  # 记成过期：能联网时照样下最新的
            return True
        except (OSError, ValueError) as e:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            log.info("内置图标解不出 %s/%s：%s", kind, key, e)
            return None

    def _fetch(self, path: Path, url: str) -> None:
        tag = str(path)
        with self._lock:
            if tag in self._pending or time.time() - self._failed.get(tag, 0) < 600:
                return
            self._pending.add(tag)
        self._pool.submit(self._download, path, url, tag)

    @staticmethod
    def _read_png(r) -> bytes:
        if r.status_code != 200:
            raise ValueError(f"HTTP {r.status_code}")
        headers = getattr(r, "headers", None)
        cl = headers.get("Content-Length") if hasattr(headers, "get") else None
        if cl is not None:
            try:
                content_len = int(str(cl).strip())
            except ValueError:
                content_len = None
            if content_len is not None and content_len > MAX_ICON_BYTES:
                raise ValueError(f"图标超过大小上限（{MAX_ICON_BYTES} 字节）")
        if hasattr(r, "iter_content"):
            chunks, total = [], 0
            for chunk in r.iter_content(64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_ICON_BYTES:
                    raise ValueError(f"图标超过大小上限（{MAX_ICON_BYTES} 字节）")
                chunks.append(chunk)
            body = b"".join(chunks)
        else:
            body = r.content
            if len(body) > MAX_ICON_BYTES:
                raise ValueError(f"图标超过大小上限（{MAX_ICON_BYTES} 字节）")
        if not body.startswith(b"\x89PNG"):
            raise ValueError("不是有效的 PNG 图标")
        return body

    def _download(self, path: Path, url: str, tag: str) -> None:
        tmp: Path | None = None
        r = None
        try:
            if url.startswith("//"):
                url = "https:" + url
            sess = http._get_session()
            try:
                r = sess.get(url, timeout=(5, 15), stream=True)
            except TypeError:
                r = sess.get(url, timeout=(5, 15))
            body = self._read_png(r)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")
            tmp.write_bytes(body)
            _replace_with_retry(tmp, path)
            tmp = None
            with self._lock:
                self.version += 1
        except Exception as e:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            log.info("图标下载失败 %s：%s", url, e)
            with self._lock:
                self._failed[tag] = time.time()
        finally:
            if r is not None and hasattr(r, "close"):
                try:
                    r.close()
                except Exception:
                    pass
            with self._lock:
                self._pending.discard(tag)
