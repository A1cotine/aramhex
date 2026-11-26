"""1.3.0 数据/网络/并发优化与打包精简/扩展离线自检回归测试。"""
from __future__ import annotations

import ast
import base64
import gzip
import hashlib
import json
import lzma
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from conftest import make_dataset
from lolhex import cloud, config, crashlog, panel, patch, rank, recommend, update
from lolhex.data import http, icons, official as official_data, public, tencent

ROOT = Path(__file__).resolve().parent.parent


# ---------- 1. lolhex/panel.py ----------

def test_by_win_rejects_zero_games_when_min_games_positive():
    rows = [
        {"item": "1", "win": 0.90, "pick": 0.5, "games": 0},
        {"item": "2", "win": 0.55, "pick": 0.4, "games": 200},
        {"item": "3", "win": 0.60, "pick": 0.3},  # 无 games 字段的旧格式仍放行
        {"item": "4", "win": 0.80, "pick": 0.3, "games": 50},
    ]
    out = panel.by_win(rows, min_games=100)
    assert [r["item"] for r in out] == ["3", "2"]


def test_hero_panel_filters_hidden_excluded_reuses_augments_and_formats_names(store, monkeypatch):
    # 验证 store.augments 在单次 hero_panel 中仅访问一次（循环外复用）
    orig_prop = type(store).augments
    access_count = [0]

    def counting_augments(self):
        access_count[0] += 1
        return orig_prop.fget(self)

    monkeypatch.setattr(type(store), "augments", property(counting_augments))

    # 注入隐藏海克斯 3176、excluded 海克斯 1373、五杀乐队 3170 以及缺省中文名条目
    store.dataset.meta["excluded_augments"] = {"1373": {"reason": "测试剔除"}}
    hero = store.official_hero("17", allow_network=False)
    hero["augments"].extend([
        {"id": "3176", "rarity": "gold"},
        {"id": "3170", "rarity": "gold"},
        {"id": "999901", "rarity": "silver"},
    ])
    store.static["augments"]["3170"] = {"id": "3170", "name": "重型", "rarity": "gold", "modes": ["KIWI"]}
    store.static["augments"].pop("999901", None)
    monkeypatch.setattr("lolhex.i18n.chinese_augment_name", lambda aid: "外服测试名" if aid == "999901" else None)

    # 选分段 high，且 2128 在 high 分段无局数但全体有局数（由 blend 提供 delta）
    store.set_band("high")
    result = panel.hero_panel(store, "17")
    assert len(result["augments"]) >= 5
    # 仅 hero_panel 循环外访问 1 次 + store.status() 访问 1 次，不随海克斯数量线性增长
    assert access_count[0] == 2

    by_id = {a["id"]: a for a in result["augments"]}
    assert "3176" not in by_id
    assert "1373" not in by_id
    assert by_id["3170"]["name"] == "重型（强化 Q）"
    assert by_id["999901"]["name"] == "外服测试名"
    assert by_id["2128"]["source"] == "public" and by_id["2128"]["delta"] is not None


# ---------- 2. lolhex/data/http.py ----------

def test_http_thread_local_sessions_and_monkeypatch_compat(monkeypatch):
    s_main = http._get_session()
    assert s_main is http._session
    other = []

    def worker():
        s1 = http._get_session()
        s2 = http._get_session()
        assert s1 is s2
        other.append(s1)

    t = threading.Thread(target=worker)
    t.start()
    t.join(5)
    assert other and other[0] is not s_main

    # 外部测试替换 http._session 时仍能拦截 _get_session()
    fake = object()
    monkeypatch.setattr(http, "_session", fake)
    assert http._get_session() is fake


def test_http_get_4xx_short_circuits_and_no_trailing_sleep(monkeypatch):
    sleeps = []
    calls = []
    monkeypatch.setattr(http.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(http, "_throttle", lambda: None)

    class FakeResp:
        def __init__(self, status_code):
            self.status_code = status_code

    class FakeSession:
        def __init__(self, codes):
            self.codes = iter(codes)

        def get(self, url, **kw):
            calls.append((url, kw["timeout"]))
            return FakeResp(next(self.codes))

    # 400 / 410 等 4xx 直接短路，不重试也不 sleep
    monkeypatch.setattr(http, "_session", FakeSession([400, 200]))
    with pytest.raises(http.FetchError, match="HTTP 400"):
        http.get("https://example.invalid/a", retries=2)
    assert len(calls) == 1 and sleeps == []
    assert calls[0][1] == (6.0, 20.0)

    # 429 / 503 重试，但最后一次失败不再有尾部无效 sleep
    calls.clear()
    sleeps.clear()
    monkeypatch.setattr(http, "_session", FakeSession([429, 503, 502]))
    with pytest.raises(http.FetchError, match="HTTP 502"):
        http.get("https://example.invalid/b", retries=2)
    assert len(calls) == 3 and sleeps == [0.8, 1.6]


def test_http_throttle_sleeps_outside_lock(monkeypatch):
    lock_held_during_sleep = []
    now = [100.0]

    def fake_sleep(s):
        # 在 sleep 期间尝试非阻塞获取 _lock：必须能立即拿到，证明 sleep 在锁外
        acquired = http._lock.acquire(blocking=False)
        lock_held_during_sleep.append(not acquired)
        if acquired:
            http._lock.release()
        now[0] += s

    monkeypatch.setattr(http, "_last_request", 100.0)
    monkeypatch.setattr(http.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(http.time, "sleep", fake_sleep)
    http._throttle()
    assert lock_held_during_sleep == [False]


def test_http_fetch_compat_request_session_and_max_bytes(monkeypatch):
    class FakeStream:
        def __init__(self, chunks):
            self._chunks = chunks

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            return iter(self._chunks)

    seen = []

    def custom_request(url, **kw):
        seen.append(("request", url, kw["timeout"]))
        return FakeStream([b"", b"ab", b"cd"])

    got_bytes = []
    out = http.fetch("https://example.invalid/f", timeout=10, on_bytes=got_bytes.append, request=custom_request)
    assert out == b"abcd" and got_bytes == [2, 2]
    assert seen == [("request", "https://example.invalid/f", (6.0, 10.0))]

    class FakeSession:
        def get(self, url, **kw):
            seen.append(("session", url))
            return FakeStream([b"1234", b"5678"])

    assert http.fetch("https://example.invalid/s", session=FakeSession(), max_bytes=8) == b"12345678"
    with pytest.raises(http.FetchError, match="大小上限"):
        http.fetch("https://example.invalid/big", session=FakeSession(), max_bytes=5)


# ---------- 3. lolhex/data/icons.py ----------

def test_icons_managed_path_cache_skips_repeat_stat_and_unique_tmp_cleanup(tmp_path, monkeypatch):
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    monkeypatch.setattr(icons, "bundled_icons", lambda: {"item": {"1001": base64.b64encode(png).decode()}})
    cache = icons.IconCache(tmp_path, allow_network=False)
    try:
        p1 = cache.local("item", "1001", None)
        assert p1 == (tmp_path / "item" / "1001.png").as_posix()
        assert cache.version == 1

        # 命中 _bundled_paths 后不再调用 Path.stat
        with monkeypatch.context() as mp:
            mp.setattr(Path, "stat", lambda self, *a, **kw: pytest.fail("should not stat cached bundled icon"))
            p2 = cache.local("item", "1001", None)
        assert p2 == p1 and cache.version == 1
    finally:
        cache._pool.shutdown()

    # 下载失败时清理唯一临时文件，不残留 .tmp
    cache2 = icons.IconCache(tmp_path / "dl", allow_network=True)
    try:
        class FakeSess:
            def get(self, url, timeout):
                assert timeout == (5, 15)
                return SimpleNamespace(status_code=200, content=png)

        monkeypatch.setattr(http, "_session", FakeSess())
        target = tmp_path / "dl" / "item" / "2002.png"
        orig_replace = Path.replace

        def fail_replace(self, dst):
            if self.name.endswith(".tmp"):
                raise OSError("disk full")
            return orig_replace(self, dst)

        monkeypatch.setattr(Path, "replace", fail_replace)
        cache2._download(target, "https://example.invalid/2002.png", str(target))
        assert not target.exists()
        assert list((tmp_path / "dl" / "item").glob("*.tmp")) == []
    finally:
        cache2._pool.shutdown()


# ---------- 4. lolhex/data/public.py ----------

def test_public_dataset_single_read_and_dynamic_mirrors(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    manifest = make_dataset(bundled)
    reads: dict[str, int] = {}
    orig_read_bytes = Path.read_bytes

    def counting_read(self):
        try:
            key = self.relative_to(bundled).as_posix()
        except ValueError:
            key = str(self)
        reads[key] = reads.get(key, 0) + 1
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", counting_read)
    ds = public.Dataset(bundled, "bundled")
    assert ds.table(None)[0]["17"]["games"] == 400000
    assert reads["heroes.json"] == 1
    assert reads["hero_augments.json"] == 1
    assert reads["meta.json"] == 1
    assert all(reads[name] == 1 for name in manifest["files"])

    # 动态跟随云控 mirrors.data，同时保留 1.3.0 的 official://data + RAW_BASE
    mirrors = ["https://m1.example/data"]
    monkeypatch.setattr(cloud, "mirrors", lambda kind: list(mirrors) if kind == "data" else [])
    store = public.PublicStore(tmp_path / "data", bundled=bundled, check_updates=False)
    assert store.base_urls == ["https://m1.example/data", "official://data", public.RAW_BASE]
    mirrors[:] = ["https://m2.example/data"]
    assert store._active_base_urls() == ["https://m2.example/data", "official://data", public.RAW_BASE]


def test_public_unpack_rejects_oversized_and_truncated_lzma(monkeypatch):
    monkeypatch.setattr(public, "PACK_MAX_UNPACKED", 64)
    huge = json.dumps({"format": public.PACK_FORMAT, "files": {"a.json": "x" * 200}}).encode("utf-8")
    blob = lzma.compress(huge)
    with pytest.raises(public.DatasetError, match="上限"):
        public.unpack(blob)

    # 截断的不完整 xz 数据
    small = lzma.compress(b'{"format":"aramhex-pack-1","files":{}}')
    with pytest.raises(public.DatasetError, match="不完整"):
        public.unpack(small[:-8])


def test_public_activate_pending_moves_validation_and_rmtree_outside_guard(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    make_dataset(bundled, snapshot_at="2026-10-13T00:00:00+08:00", seq=1)
    root = tmp_path / "data"
    make_dataset(root / "public", snapshot_at="2026-10-15T00:00:00+08:00", seq=2)
    make_dataset(root / "public-pending", snapshot_at="2026-10-20T00:00:00+08:00", patch="16.21", seq=3)

    store = public.PublicStore(root, bundled=bundled, base_url=[], check_updates=False)
    in_guard = [False]
    guard_events = []

    @contextmanager
    def guard():
        in_guard[0] = True
        try:
            with store._lock:
                yield
        finally:
            in_guard[0] = False

    orig_rmtree = shutil.rmtree
    orig_init = public.Dataset.__init__

    def tracked_rmtree(*a, **kw):
        guard_events.append(("rmtree", in_guard[0]))
        return orig_rmtree(*a, **kw)

    def tracked_dataset_init(self, *a, **kw):
        guard_events.append(("dataset", in_guard[0]))
        return orig_init(self, *a, **kw)

    store.activation_guard = guard
    monkeypatch.setattr(public.shutil, "rmtree", tracked_rmtree)
    monkeypatch.setattr(public.Dataset, "__init__", tracked_dataset_init)

    assert store._activate_pending_data() is True
    assert store.dataset.seq == 3 and store.dataset.patch == "16.21"
    # 预校验 Dataset 构造和删旧备份 rmtree 全部在 activation_guard 之外完成
    assert ("dataset", False) in guard_events
    assert ("rmtree", False) in guard_events
    assert not any(held for _, held in guard_events)
    assert sorted(p.name for p in root.iterdir() if p.name.startswith("public")) == ["public"]


def test_public_sync_failure_backoff_is_10min_not_6h(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    make_dataset(bundled)
    now = [100_000.0]
    monkeypatch.setattr(public.time, "time", lambda: now[0])

    attempts = []

    def fail_fetch(url, *a, **kw):
        attempts.append(url)
        raise requests.ConnectionError("offline")

    monkeypatch.setattr(cloud, "fetch", fail_fetch)
    store = public.PublicStore(tmp_path / "data", bundled=bundled, base_url="https://down.example/data")
    assert store.sync_data() is False
    assert len(attempts) == 1
    assert store._last_sync == 0.0 and store._failed_at == 100_000.0

    # 5 分钟内退避不重查
    now[0] += 300
    assert store.sync_data() is False
    assert len(attempts) == 1

    # 超过 10 分钟即可重查（不必等 6 小时）
    now[0] += 301
    assert store.sync_data() is False
    assert len(attempts) == 2

    # 时钟回拨也不锁死
    now[0] -= 3600
    assert store.sync_data() is False
    assert len(attempts) == 3


# ---------- 5. lolhex/data/official.py ----------

def _official_payload(patch="16.21", day="2026-10-22"):
    return {
        "static": {
            "patch": patch, "generated": day,
            "heroes": {"17": {"id": "17", "name": "提莫", "nick": "迅捷斥候", "alias": "Teemo"}},
            "augments": {"1": {"id": "1", "name": "测试", "rarity": "silver"}},
            "items": {"1001": {}}, "spells": {"4": {}},
        },
        "heroes": {
            "patch": patch, "generated": day,
            "heroes": {"17": {"patch": patch, "date": day.replace("-", ""),
                              "augments": [], "builds": {}, "splash": None}},
        },
    }


def _official_package(data=None, revision=1):
    data = data or _official_payload()
    decoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
    blob = gzip.compress(decoded, mtime=0)
    manifest = {
        "schema_version": 1, "revision": revision, "patch": data["static"]["patch"],
        "source_date": data["static"]["generated"], "generated_at": "2026-10-24T20:00:00+08:00",
        "min_client": "1.1.2",
        "package": {
            "path": f"revisions/{revision}/official.json.gz",
            "size": len(blob), "unpacked_size": len(decoded),
            "sha256": hashlib.sha256(blob).hexdigest(),
        },
    }
    return manifest, blob


def test_official_sync_network_and_prune_run_outside_lock(tmp_path, monkeypatch):
    data = _official_payload()
    static_path, heroes_path = tmp_path / "static.json", tmp_path / "heroes.json"
    static_path.write_text(json.dumps(data["static"]), encoding="utf-8")
    heroes_path.write_text(json.dumps(data["heroes"]), encoding="utf-8")

    manifest1, blob1 = _official_package(data, revision=1)
    manifest2, blob2 = _official_package(_official_payload(day="2026-10-23"), revision=2)
    started, release = threading.Event(), threading.Event()
    current_pkg = [manifest1, blob1]

    class BlockingSession:
        def get(self, url, **kw):
            if not release.is_set():
                started.set()
                assert release.wait(5)
            body = json.dumps(current_pkg[0]).encode() if url.endswith("/latest.json") else current_pkg[1]
            return SimpleNamespace(status_code=200, iter_content=lambda n: iter([body]), close=lambda: None)

    client = official_data.ManagedOfficial(
        tmp_path / "official", static_path, heroes_path,
        minutes=lambda: 60, sources=lambda: ["https://own.example/official"],
        session=BlockingSession(),
    )

    done = []
    worker = threading.Thread(target=lambda: done.append(client.sync(force=True)))
    worker.start()
    try:
        assert started.wait(5)
        # 网络阻塞期间，status() 与 seconds_until_check() 均不得阻塞
        got = {}
        probe = threading.Thread(target=lambda: got.update(st=client.status(), sec=client.seconds_until_check()))
        probe.start()
        probe.join(1)
        assert not probe.is_alive()
        assert got["st"]["official_revision"] == 0
        # 并发第二次 sync 应立即返回 False（被 _sync_lock 挡住，不卡主锁）
        assert client.sync(force=True) is False
    finally:
        release.set()
        worker.join(5)
    assert done == [True] and client.snapshot.revision == 1

    # 第二次更新激活时，_prune_revisions 在 activation_guard 之外执行
    in_guard = [False]
    prune_in_guard = []

    @contextmanager
    def guard():
        in_guard[0] = True
        try:
            yield
        finally:
            in_guard[0] = False

    orig_prune = client._prune_revisions

    def tracked_prune(keep):
        prune_in_guard.append(in_guard[0])
        return orig_prune(keep)

    client.activation_guard = guard
    monkeypatch.setattr(client, "_prune_revisions", tracked_prune)
    current_pkg[:] = [manifest2, blob2]
    assert client.sync(force=True) is True
    assert prune_in_guard == [False]
    assert client.snapshot.revision == 2


# ---------- 6. lolhex/crashlog.py & lolhex/data/tencent.py ----------

def test_crashlog_reenable_closes_old_handle_and_throttles_empty_fstat(tmp_path, monkeypatch):
    monkeypatch.setattr(crashlog.faulthandler, "enable", lambda **kw: None)
    monkeypatch.setattr(crashlog.faulthandler, "disable", lambda: None)
    try:
        h1, h2 = tmp_path / "h1", tmp_path / "h2"
        h1.mkdir()
        h2.mkdir()
        crashlog.enable(h1)
        first_handle = crashlog._file
        assert first_handle is not None and not first_handle.closed
        crashlog.enable(h2)
        assert first_handle.closed
        assert crashlog._file is not None and crashlog._file is not first_handle

        fstat_calls = [0]
        orig_fstat = os.fstat

        def counting_fstat(fd):
            fstat_calls[0] += 1
            return orig_fstat(fd)

        now = [10.0]
        monkeypatch.setattr(crashlog.os, "fstat", counting_fstat)
        monkeypatch.setattr(crashlog.time, "monotonic", lambda: now[0])

        crashlog.enforce_limit()
        assert fstat_calls[0] == 1
        # CHECK_INTERVAL_S 内空文件被节流，不再 fstat
        now[0] += 1.0
        crashlog.enforce_limit()
        assert fstat_calls[0] == 1

        # 写入字节后 tell() != 0，立即可见不跳过
        crashlog._file.write("abc")
        crashlog._file.flush()
        now[0] += 0.1
        crashlog.enforce_limit()
        assert fstat_calls[0] == 2
    finally:
        if crashlog._file is not None:
            crashlog._file.close()
            crashlog._file = None


def test_tencent_dollar_list_skips_empty_items():
    raw = {"code": 0, "data": {"_fieldValues": {"R1": json.dumps({
        "dtstatdate": "20261120",
        "itemshoes": " , $0.1$0.5#3006$0.4$0.52",
        "itemout": ", ,$0.2$0.49#1001,2003$0.5$0.53",
    })}}}
    parsed = tencent.parse_hero_hex(raw)
    assert [r["item"] for r in parsed["builds"]["shoes"]] == ["3006"]
    assert [r["items"] for r in parsed["builds"]["start"]] == [["1001", "2003"]]


# ---------- 7. packaging/lolhex.spec & packaging/build.ps1 ----------

def test_spec_drops_unused_plugins_and_keeps_required_runtime_files():
    src = (ROOT / "packaging" / "lolhex.spec").read_text(encoding="utf-8")
    # 1.3.0 官方架构字段全部保留
    assert "from version_resource import version_resource" in src
    assert "version=version_resource(" in src
    assert 'lolhex._official' in src
    assert '("../lolhex/ui/*.png", "lolhex/ui")' in src

    tree = ast.parse(src)
    ns: dict = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in ("DROP_BINARIES", "_DROP_LOWER") for t in node.targets):
            exec(compile(ast.Module(body=[node], type_ignores=[]), "lolhex.spec", "exec"), ns)
        elif isinstance(node, ast.FunctionDef) and node.name == "_keep":
            exec(compile(ast.Module(body=[node], type_ignores=[]), "lolhex.spec", "exec"), ns)
    keep = ns["_keep"]

    # 必须剔除的零引用插件与冗余产物
    for drop_name in (
        "PySide6/Qt6Svg.dll",
        "PySide6/plugins/iconengines/qsvgicon.dll",
        "PySide6/plugins/imageformats/qico.dll",
        "PySide6/plugins/imageformats/qjpeg.dll",
        "PySide6/plugins/imageformats/qwebp.dll",
        "PySide6/plugins/tls/qschannelbackend.dll",
        "PySide6/plugins/networkinformation/qnetworklistmanager.dll",
        "PySide6/plugins/platforms/qoffscreen.dll",
        "PySide6/plugins/platforms/qminimal.dll",
        "PySide6/plugins/generic/qtuiotouchplugin.dll",
        "PIL/_webp.cp312-win_amd64.pyd",
        "PIL/_imagingcms.cp312-win_amd64.pyd",
        "PIL/_imagingtk.cp312-win_amd64.pyd",
        "PIL/_imagingft.cp312-win_amd64.pyd",
        "numpy/_core/_multiarray_tests.cp312-win_amd64.pyd",
        "rapidocr/inference_engine/pytorch/main.py",
        "numpy-2.2.0.dist-info/licenses/LICENSE.txt",
    ):
        assert not keep((drop_name, "", "BINARY")), drop_name

    # 绝不能误删的关键运行时文件
    for must_keep in (
        "NOTICE.md",
        "PySide6/Qt6Network.dll",
        "PySide6/plugins/platforms/qwindows.dll",
        "rapidocr/models/ch_PP-OCRv4_det_infer.onnx",
        "lolhex/ui/check.png",
        "lolhex/ui/icon.png",
    ):
        assert keep((must_keep, "", "BINARY")), must_keep


def test_build_ps1_preserves_130_flags_cleans_buildinfo_in_finally_and_parses_cleanly():
    ps1 = ROOT / "packaging" / "build.ps1"
    text = ps1.read_text(encoding="utf-8")
    for token in ("-Official", "[switch]$Official", "[string]$Terms", "check_release_data.py",
                  "package.ps1", "UTF8Encoding", "WriteAllText", "} finally {", "Remove-Item -LiteralPath $buildInfo -Force"):
        assert token in text, token

    if sys.platform == "win32":
        shell = shutil.which("pwsh") or shutil.which("powershell.exe")
        if shell:
            cmd = (
                f"$e=$null;$t=$null;"
                f"[System.Management.Automation.Language.Parser]::ParseFile('{ps1}',[ref]$t,[ref]$e)|Out-Null;"
                f"if($e.Count -gt 0){{$e|ForEach-Object{{Write-Error $_.Message}};exit 1}}"
            )
            r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", cmd],
                               capture_output=True, text=True, timeout=30)
            assert r.returncode == 0, r.stderr


# ---------- 8. lolhex/gui_selftest.py ----------

def test_gui_selftest_runs_offline_and_reports_extended_fields(tmp_path):
    # 报告放在尚不存在的嵌套子目录里，验证自动创建父目录
    report = tmp_path / "nested" / "sub" / "selftest.json"
    code = (
        "import os, sys, requests\n"
        "from lolhex import config, gui_selftest\n"
        "config.Settings.load = staticmethod(lambda *a, **k: (_ for _ in ()).throw(AssertionError('no settings')))\n"
        "requests.adapters.HTTPAdapter.send = lambda *a, **k: (_ for _ in ()).throw(AssertionError('no network'))\n"
        "rc = gui_selftest.run(sys.argv[1])\n"
        "sys.exit(rc)\n"
    )
    env = {**os.environ, "PYTHONUTF8": "1", "QT_QPA_PLATFORM": "offscreen"}
    r = subprocess.run([sys.executable, "-c", code, str(report)], cwd=ROOT, env=env,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    assert r.returncode == 0, f"stdout={r.stdout}\nstderr={r.stderr}\nreport={report.read_text(encoding='utf-8') if report.exists() else None}"
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["success"] is True
    assert "official" in data and isinstance(data["official"], bool)
    for key in ("gui_ok", "icon_ok", "ipc_ok", "theme_ok", "deps_ok", "data_ok", "i18n_ok", "cacert_ok", "jpg_ok", "ocr_ok", "mss_ok"):
        assert data[key] is True, (key, data)
    assert data["rapidfuzz_ratio"] == 100.0


# ---------- 9. 审计全量 P0 / P1 / P2 回归测试 ----------

def test_package_ps1_utf8_bom_short_work_long_path_and_cleanup(tmp_path):
    from zipfile import ZipFile

    ps1 = ROOT / "packaging" / "package.ps1"
    raw = ps1.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    assert "'.p-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)" in text
    assert "[IO.Path]::GetTempPath()" in text
    assert "ahx-" in text
    assert "Remove-Item -LiteralPath $stageRoot" in text

    if sys.platform != "win32":
        return
    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not shell:
        pytest.skip("需要 Windows PowerShell")

    # 验证 PS5.1 语法解析无错
    parse_cmd = (
        f'$e=$null;$t=$null;'
        f'[System.Management.Automation.Language.Parser]::ParseFile("{ps1}",[ref]$t,[ref]$e)|Out-Null;'
        f'if($e.Count -gt 0){{$e|ForEach-Object{{Write-Error $_.Message}};exit 1}}'
    )
    parsed = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", parse_cmd],
                            capture_output=True, text=True, timeout=30)
    assert parsed.returncode == 0, parsed.stderr

    # 构造接近 MAX_PATH 临界的深路径输出与输入目录：
    # 旧方案把便携暂存建在 $Out\.aramhex-package-<32hex>\AramHex-<ver>\... 会超过 260 字符崩溃，
    # 新方案将暂存放到 %TEMP%\ahx-<8hex> 且缩短 $work 为 .p-<8hex>，可顺利打包并彻底清理。
    base_len = len(str(tmp_path))
    pad = max(12, 165 - base_len)
    seg1 = "d" * (pad // 2)
    seg2 = "e" * (pad - len(seg1))
    deep_root = tmp_path / seg1 / seg2
    dist = deep_root / "dist"
    nested_payload = dist / "_internal" / "pkg" / "deep_mod" / "payload.bin"
    nested_payload.parent.mkdir(parents=True)
    (dist / "AramHex.exe").write_bytes(b"fake test exe")
    nested_payload.write_bytes(b"long-path-portable-ok")
    out = deep_root / "release"
    legacy_stage_len = len(str(out / (".aramhex-package-" + "0" * 32) / "AramHex-1.3.0-test.9" / nested_payload.relative_to(dist)))
    assert legacy_stage_len > 260, legacy_stage_len

    temp_dir = Path(os.environ.get("TEMP") or os.environ.get("TMP") or tempfile.gettempdir())
    before_ahx = {p.name for p in temp_dir.glob("ahx-*")}
    proc = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ps1),
         "-Dist", str(dist), "-Out", str(out), "-Version", "1.3.0-test.9", "-PortableOnly"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    archive = out / "AramHex-Portable-1.3.0-test.9.zip"
    assert archive.is_file()
    with ZipFile(archive) as zf:
        rel_inside = "AramHex-1.3.0-test.9/" + nested_payload.relative_to(dist).as_posix()
        assert zf.read(rel_inside) == b"long-path-portable-ok"
        assert "AramHex-1.3.0-test.9/portable.txt" in zf.namelist()
    assert (out / "SHA256SUMS.txt").is_file()
    assert not list(out.glob(".p-*"))
    after_ahx = {p.name for p in temp_dir.glob("ahx-*")}
    assert after_ahx <= before_ahx


def test_lolhex_iss_utf8_bom_uninstall_cleanup_and_prepare_to_install():
    iss = ROOT / "packaging" / "LolHex.iss"
    raw = iss.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    for item in (
        'Type: filesandordirs; Name: "{app}\\_internal"',
        'Type: filesandordirs; Name: "{app}\\_update_old"',
        'Type: filesandordirs; Name: "{app}\\_update_new"',
        'Type: files; Name: "{app}\\update-failed.txt"',
        'Type: files; Name: "{app}\\update-rollback-incomplete.txt"',
    ):
        assert item in text, item
    assert "function PrepareToInstall(var NeedsRestart: Boolean): String;" in text
    prep_body = text.split("function PrepareToInstall", 1)[1].split("procedure CurStepChanged", 1)[0]
    assert "CloseInstalledAramHex(ExpandConstant('{app}\\AramHex.exe'));" in prep_body


def test_http_fetch_content_length_precheck_total_timeout_and_throttle_sentinel(monkeypatch):
    # Content-Length 预检应在不消费响应体前直接拒绝
    iterated = [False]

    class OversizeStream:
        headers = {"Content-Length": "1024"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            iterated[0] = True
            yield b"x" * 1024

    with pytest.raises(http.FetchError, match="大小上限"):
        http.fetch("https://example.invalid/huge", request=lambda *a, **k: OversizeStream(), max_bytes=128)
    assert iterated[0] is False

    # total_timeout 墙钟超时在慢速持续吐块时及时熔断
    clock = [10.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])

    class SlowStream:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            for _ in range(5):
                clock[0] += 3.0
                yield b"a"

    with pytest.raises(http.FetchError, match="总超时"):
        http.fetch("https://example.invalid/slow", request=lambda *a, **k: SlowStream(), total_timeout=5.0)

    # _throttle 初始哨兵为 None，即使 monotonic() 为 0.0 也不会误判
    sleeps = []
    monkeypatch.setattr(http, "_last_request", None)
    monkeypatch.setattr(http.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(http.time, "sleep", sleeps.append)
    http._throttle()
    assert sleeps == [] and http._last_request == 0.0
    http._throttle()
    assert len(sleeps) == 1 and sleeps[0] == pytest.approx(http.MIN_INTERVAL)


def test_public_seconds_until_data_check_and_deferred_reasons(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    make_dataset(bundled)
    now = [50_000.0]
    monkeypatch.setattr(public.time, "time", lambda: now[0])

    store = public.PublicStore(tmp_path / "data", bundled=bundled, base_url="https://example.invalid/data")
    assert store.sync_deferred_reason is None
    assert store.seconds_until_data_check() == 0.0

    # 对局中推迟记录 "ingame"
    store.hold = lambda: True
    assert store.sync_data() is False
    assert store.sync_deferred_reason == "ingame"
    store.hold = lambda: False

    # 并发同步占用记录 "busy"
    assert store._sync_lock.acquire(blocking=False)
    try:
        assert store.sync_data() is False
        assert store.sync_deferred_reason == "busy"
    finally:
        store._sync_lock.release()

    # 失败后按 min(sync_every_s, 600) 退避
    monkeypatch.setattr(cloud, "fetch", lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("down")))
    assert store.sync_data() is False
    assert store.sync_deferred_reason is None
    assert store.seconds_until_data_check() == pytest.approx(600.0)
    store.sync_every_s = 120.0
    assert store.seconds_until_data_check() == pytest.approx(120.0)
    # 时钟回拨立即重查
    now[0] -= 3600.0
    assert store.seconds_until_data_check() == 0.0


def test_public_manifest_size_bounds_compressed_cap_and_json_limit(tmp_path, monkeypatch):
    manifest = make_dataset(tmp_path / "src", bands=False)
    for bad_size in (-1, public.PACK_MAX_UNPACKED + 1, True, "100"):
        bad = json.loads(json.dumps(manifest))
        bad["files"]["heroes.json"]["size"] = bad_size
        with pytest.raises(public.DatasetError, match="大小无效"):
            public.check_manifest(bad)

    # .pack.xz 传独立上限 PACK_MAX_COMPRESSED；单文件传 min(size, PACK_MAX_UNPACKED)
    seen_caps = []

    def fake_fetch(url, timeout, on_bytes, maximum=None, *, session=None):
        seen_caps.append((url, maximum))
        if url.endswith(".pack.xz"):
            raise OSError("no pack")
        name = url.split("/patches/16.20/", 1)[1]
        return (tmp_path / "src" / name).read_bytes()

    monkeypatch.setattr(public, "_fetch_file", fake_fetch)
    public.download("https://example.invalid/data", manifest, tmp_path / "dst")
    pack_cap = next(m for u, m in seen_caps if u.endswith(".pack.xz"))
    assert pack_cap == public.PACK_MAX_COMPRESSED
    hero_cap = next(m for u, m in seen_caps if u.endswith("/heroes.json"))
    assert hero_cap == manifest["files"]["heroes.json"]["size"]

    # _fetch_json 非 official:// 强制 256 KB 上限与 (5, 15) 超时
    captured = {}

    def fake_http_fetch(url, **kw):
        captured.update(url=url, kw=kw)
        raise http.FetchError("响应超过大小上限")

    monkeypatch.setattr(public.http, "fetch", fake_http_fetch)
    with pytest.raises(http.FetchError, match="大小上限"):
        public._fetch_json("https://example.invalid/latest.json")
    assert captured["kw"]["max_bytes"] == 256 * 1024
    assert captured["kw"]["timeout"] == (5, 15)


def test_public_hero_and_panel_preserve_overall_augments_when_band_has_zero_games(tmp_path):
    bundled = tmp_path / "bundled"
    make_dataset(bundled)
    store = public.PublicStore(tmp_path / "data", bundled=bundled, base_url=[], check_updates=False, managed_official=True)
    # 托管模式下把 2128 从官方英雄海克斯列表里移除，且 2128 在 high 分段 0 局、全体 30000 局
    hero17 = store.official.snapshot.heroes["17"]
    hero17["augments"] = [a for a in hero17["augments"] if a.get("id") != "2128"]
    store.set_band("high")
    assert "2128" not in (store.win_data("17")["augments"] or {})
    assert "2128" in (store.win_data_all("17")["augments"] or {})

    merged_hero = store.hero("17", allow_network=False)
    assert any(a["id"] == "2128" for a in merged_hero["augments"])

    # 即使自定义 store.hero() 漏掉了 2128，panel.hero_panel 也能依据 blend 补齐展示
    res = panel.hero_panel(store, "17", allow_network=False)
    by_id = {a["id"]: a for a in res["augments"]}
    assert "2128" in by_id
    assert by_id["2128"]["source"] == "public"
    assert by_id["2128"]["delta"] is not None
    assert by_id["2128"]["win_all"] == pytest.approx(0.52)
    assert by_id["2128"]["games_all"] == 30000

    # 模拟未合并 win_data_all 的外部 store.hero()，验证 panel.py 独立兜底补齐
    orig_hero = store.hero
    store.hero = lambda hid, allow_network=True: {**orig_hero(hid, allow_network),
                                                  "augments": [a for a in orig_hero(hid, allow_network)["augments"] if a["id"] != "2128"]}
    res2 = panel.hero_panel(store, "17", allow_network=False)
    assert "2128" in {a["id"] for a in res2["augments"]}


def test_public_rename_retry_rollback_and_cleanup_coexisting_previous(tmp_path, monkeypatch):
    # 1. _rename_with_retry 在 Windows PermissionError 时退避重试并成功
    monkeypatch.setattr(public.sys, "platform", "win32")
    monkeypatch.setattr(public.time, "sleep", lambda s: None)
    src = tmp_path / "r_src"
    dst = tmp_path / "r_dst"
    src.mkdir()
    orig_rename = Path.rename
    flaky = [0]

    def flaky_rename(self, target):
        if self == src and flaky[0] < 2:
            flaky[0] += 1
            raise PermissionError("antivirus lock")
        return orig_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky_rename)
    public._rename_with_retry(src, dst)
    assert dst.is_dir() and not src.exists() and flaky[0] == 2
    monkeypatch.setattr(Path, "rename", orig_rename)

    # 2. 多目录激活：第 2 个目录失败时，第 1 个目录必须回滚且 backup 不被删
    bundled = tmp_path / "bundled"
    make_dataset(bundled, seq=1)
    root = tmp_path / "data"
    make_dataset(root / "public", seq=2)
    ev_cur = make_dataset(root / "public-event", seq=2, bands=False)
    (root / "public-event" / "latest.json").write_text(json.dumps({**ev_cur, "mode": "first-prismatic"}), encoding="utf-8")
    make_dataset(root / "public-pending", snapshot_at="2026-10-20T00:00:00+08:00", seq=3)
    ev_new = make_dataset(root / "public-event-pending", snapshot_at="2026-10-20T00:00:00+08:00", seq=3, bands=False)
    (root / "public-event-pending" / "latest.json").write_text(json.dumps({**ev_new, "mode": "first-prismatic"}), encoding="utf-8")
    stale_prev = root / "public.previous-999"
    make_dataset(stale_prev, seq=1)

    store = public.PublicStore(root, bundled=bundled, base_url=[], check_updates=False)
    store.event = {"mode": "first-prismatic", "label": "首次必棱彩"}

    def fail_second(self, target):
        if self.name == "public-event-pending":
            raise OSError("event rename failed")
        return orig_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_second)
    with pytest.raises(OSError, match="event rename failed"):
        store._activate_pending_data()
    # 回滚完成：旧的 public 与 public-pending、历史 previous 都未被误删
    assert public.Dataset(root / "public", "downloaded").seq == 2
    assert (root / "public-pending" / "latest.json").is_file()
    assert stale_prev.is_dir()

    # 3. 正常激活后，与 dest 共存的历史 public.previous-999 一并清理
    monkeypatch.setattr(Path, "rename", orig_rename)
    assert store._activate_pending_data() is True
    assert public.Dataset(root / "public", "downloaded").seq == 3
    assert not stale_prev.exists()
    assert not list(root.glob("public.previous-*"))


def test_public_github_retry_reuse_and_no_double_disk_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(public.time, "sleep", lambda s: None)
    bundled = tmp_path / "bundled"
    make_dataset(bundled, snapshot_at="2026-10-13T00:00:00+08:00", seq=1)
    root = tmp_path / "data"
    # 当前已有 seq=2，其中 meta.json 与即将更新的 seq=3 字节相同，可本地复用
    make_dataset(root / "public", snapshot_at="2026-10-15T00:00:00+08:00", seq=2, bands=False)
    remote = tmp_path / "remote"
    m3 = make_dataset(remote, snapshot_at="2026-10-20T00:00:00+08:00", seq=3, bands=False)
    # 改 heroes.json 让其与 seq=2 不同，meta.json / hero_augments.json 与 seq=2 相同
    heroes = json.loads((remote / "heroes.json").read_text(encoding="utf-8"))
    heroes["17"]["win_rate"] = 0.54
    body = json.dumps(heroes, ensure_ascii=False).encode("utf-8")
    (remote / "heroes.json").write_bytes(body)
    m3["files"]["heroes.json"] = {"sha256": hashlib.sha256(body).hexdigest(), "size": len(body)}

    net_calls: dict[str, int] = {}

    def flaky_http_fetch(url, **kw):
        if url.endswith("/latest.json"):
            return json.dumps(m3).encode("utf-8")
        if url.endswith(".pack.xz"):
            raise requests.ConnectionError("no pack on github")
        name = url.split("/patches/16.20/", 1)[1]
        net_calls[name] = net_calls.get(name, 0) + 1
        # heroes.json 前两次瞬时失败，第 3 次成功（验证 2 次短重试）
        if name == "heroes.json" and net_calls[name] <= 2:
            raise requests.ConnectionError("transient reset")
        return (remote / name).read_bytes()

    monkeypatch.setattr(public.http, "fetch", flaky_http_fetch)
    store = public.PublicStore(root, bundled=bundled, base_url="https://raw.githubusercontent.com/x/y/main")

    # 监控 Dataset.__init__：download() + _activate_pending_data() 不再对新下载目录全量二次读盘哈希
    disk_inits = []
    orig_init = public.Dataset.__init__

    def tracked_init(self, folder, origin):
        disk_inits.append(Path(folder).name)
        return orig_init(self, folder, origin)

    monkeypatch.setattr(public.Dataset, "__init__", tracked_init)
    assert store.sync_data(force=True) is True
    assert store.dataset.seq == 3
    # meta.json 与 hero_augments.json 复用本地 SHA-256 一致文件，不发网络请求；heroes.json 经 2 次重试第 3 次成功
    assert "meta.json" not in net_calls and "hero_augments.json" not in net_calls
    assert net_calls["heroes.json"] == 3
    # 未对 public-pending 或 public-pending.new 执行额外 Dataset.__init__ 全量读盘校验
    assert "public-pending" not in disk_inits and "public-pending.new" not in disk_inits


def test_public_event_sync_failure_not_masked_by_last_sync(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    m = make_dataset(bundled, snapshot_at="2026-10-13T00:00:00+08:00", seq=1)
    now = [200_000.0]
    monkeypatch.setattr(public.time, "time", lambda: now[0])

    event = {"mode": "first-prismatic", "label": "首次必棱彩"}
    store = public.PublicStore(tmp_path / "data", bundled=bundled, base_url="https://example.invalid/data",
                               event_source=lambda: event)
    calls = []

    def fake_fetch_json(url, **kw):
        calls.append(url)
        if url.endswith("/latest.json"):
            return m
        raise requests.ConnectionError("event index down")

    monkeypatch.setattr(public, "_fetch_json", fake_fetch_json)
    assert store.sync_data() is False
    # 活动失败后不得被 _last_sync 掩盖成 6 小时冷却，必须走 10 分钟退避
    assert store._last_sync == 0.0 and store._failed_at == 200_000.0
    assert store.seconds_until_data_check() == pytest.approx(600.0)
    now[0] += 601.0
    assert store.seconds_until_data_check() == 0.0
    assert store.sync_data() is False
    assert calls.count("https://example.invalid/data/index.json") == 2


def test_official_same_pending_clears_error_atomic_bytes_and_no_spin_storm(tmp_path, monkeypatch):
    data = _official_payload()
    static_path, heroes_path = tmp_path / "static.json", tmp_path / "heroes.json"
    static_path.write_text(json.dumps(data["static"]), encoding="utf-8")
    heroes_path.write_text(json.dumps(data["heroes"]), encoding="utf-8")
    m1, b1 = _official_package(data, revision=1)
    now = [1_000_000.0]
    hold = [True]

    class FakeSess:
        def get(self, url, **kw):
            body = json.dumps(m1).encode() if url.endswith("/latest.json") else b1
            return SimpleNamespace(status_code=200, iter_content=lambda n: iter([body]), close=lambda: None)

    client = official_data.ManagedOfficial(
        tmp_path / "official", static_path, heroes_path,
        minutes=lambda: 60, sources=lambda: ["https://own.example/official"],
        hold=lambda: hold[0], clock=lambda: now[0], session=FakeSess(),
    )
    # 先下载并挂到 pending，再人为制造一个旧错误，same_pending 重查时必须清掉 last_error
    assert client.sync(force=True) is False
    assert client.status()["official_pending"] == 1
    client.last_error = "stale network error"
    now[0] += 3600
    assert client.sync() is False
    assert client.last_error is None

    # 首次启动（_last_sources 为 None）激活异常时，必须记录退避且不再返回 0.0 引发每秒自旋
    restarted = official_data.ManagedOfficial(
        tmp_path / "official2", static_path, heroes_path,
        minutes=lambda: 60, sources=lambda: ["https://own.example/official"],
        hold=lambda: False, clock=lambda: now[0], session=FakeSess(),
    )
    assert restarted._last_sources is None
    monkeypatch.setattr(restarted, "_activate", lambda: (_ for _ in ()).throw(OSError("disk busy")))
    assert restarted.sync() is False
    assert restarted.last_error == "disk busy"
    assert restarted.seconds_until_check() == pytest.approx(600.0)

    # atomic_write_bytes 失败不留 .tmp，Windows PermissionError 重试成功
    target = tmp_path / "pkg" / "package.gz"
    monkeypatch.setattr(official_data.sys, "platform", "win32")
    monkeypatch.setattr(official_data.time, "sleep", lambda s: None)
    orig_replace = official_data.os.replace
    tries = [0]

    def flaky_replace(a, b):
        if tries[0] < 2:
            tries[0] += 1
            raise PermissionError("locked")
        return orig_replace(a, b)

    monkeypatch.setattr(official_data.os, "replace", flaky_replace)
    official_data.atomic_write_bytes(target, b"gz-payload")
    assert target.read_bytes() == b"gz-payload" and tries[0] == 2
    assert list(target.parent.glob("*.tmp")) == []

    monkeypatch.setattr(official_data.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("denied")))
    with pytest.raises(OSError, match="denied"):
        official_data.atomic_write_bytes(target, b"bad")
    assert list(target.parent.glob("*.tmp")) == []


def test_crashlog_enable_failure_and_enforce_limit_split_no_leak(tmp_path, monkeypatch, caplog):
    assert crashlog.CHECK_INTERVAL_S == 4.0
    opened = []
    orig_open = open

    def tracking_open(path, mode="r", *a, **kw):
        fh = orig_open(path, mode, *a, **kw)
        if mode == "w":
            opened.append(fh)
        return fh

    monkeypatch.setattr("builtins.open", tracking_open)
    monkeypatch.setattr(crashlog.faulthandler, "enable", lambda **kw: (_ for _ in ()).throw(RuntimeError("cannot enable")))
    monkeypatch.setattr(crashlog.faulthandler, "disable", lambda: None)
    try:
        crashlog.enable(tmp_path)
        assert crashlog._file is None
        assert opened and opened[-1].closed
    finally:
        monkeypatch.undo()

    # enforce_limit 在 fstat 失败时关闭句柄且不误报超限 warning
    monkeypatch.setattr(crashlog.faulthandler, "enable", lambda **kw: None)
    monkeypatch.setattr(crashlog.faulthandler, "disable", lambda: None)
    try:
        crashlog.enable(tmp_path)
        fh = crashlog._file
        assert fh is not None and not fh.closed
        monkeypatch.setattr(crashlog.os, "fstat", lambda fd: (_ for _ in ()).throw(OSError("bad fd")))
        with caplog.at_level("WARNING", logger="lolhex.crashlog"):
            crashlog.enforce_limit()
        assert fh.closed and crashlog._file is None
        assert not any("超过" in r.getMessage() for r in caplog.records)
    finally:
        if crashlog._file is not None:
            crashlog._file.close()
            crashlog._file = None


def test_cloud_get_update_stream_keeps_pool_alive_and_doc_lists_features(monkeypatch):
    for feat in ("crash_log", "full_row_filter", "narrow_det_guard"):
        assert feat in (cloud.__doc__ or ""), feat

    monkeypatch.setattr(cloud, "_install_id", "0123456789abcdef")
    monkeypatch.setattr(cloud, "sites", lambda: ["https://site.example"])
    monkeypatch.setattr(cloud._update_tls, "session", None, raising=False)
    closed_flag = [False]

    orig_close = cloud._UpdateSession.close

    def tracked_close(self):
        closed_flag[0] = True
        return orig_close(self)

    monkeypatch.setattr(cloud._UpdateSession, "close", tracked_close)

    def fake_send(self, request, stream=False, **kw):
        assert stream is True
        assert request.headers.get("X-AramHex-Id") == "0123456789abcdef"
        resp = requests.Response()
        resp.request = request
        resp.url = request.url
        resp.status_code = 200
        resp._content = b"stream-body-chunk"
        resp._content_consumed = True
        return resp

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    with cloud.get_update("https://site.example/u/setup.exe", stream=True) as r:
        assert closed_flag[0] is False
        assert b"".join(r.iter_content(4)) == b"stream-body-chunk"
    assert closed_flag[0] is False


def test_recommend_global_win_smoothing_new_display_band_and_pbe_low_sample(store):
    # 1. global_win 应用贝叶斯平滑与低样本保护：全英雄 15 局 95% 不应压倒 45000 局 58%
    store.ranks["augments"]["9001"] = {"win": 0.95, "games": 15}
    store.augments["9001"] = {"id": "9001", "name": "极小样本全局", "rarity": "gold"}
    ev = recommend.evaluate(store, None, ["9001", "1029", "2128"])
    assert ev["best_index"] == 1
    tiny_global = ev["slots"][0]
    assert tiny_global["basis"] == "global_win"
    assert tiny_global["sample_warning"] is True and tiny_global["thin"] == "too_few"
    assert tiny_global["score"] < 10.0  # 平滑后远低于原始 +39pp

    # 2. 正式服新海克斯展示改用 (games_all or games) < PBE_DISPLAY_MIN_GAMES
    store.augments["2128"] = {**store.augments["2128"], "new": True}
    # 让其他英雄在 high 分段有 2128 的全局统计，而提莫在 high 分段为 0 局、全体有 30000 局
    store.dataset.table("high")[1]["1"] = {"2128": {"games": 200, "wins": 108, "win_rate": 0.54}}
    store.set_band("high")
    # 2128 在 high 为 0 局，但全体 30000 局 >= 30，不应误走 display_win_scope="global"
    row_band = recommend.evaluate(store, "17", ["2128"])["slots"][0]
    assert row_band.get("display_win_scope") is None
    # 把全体降到 10 局 (< 30)，此时应切换为 global 显示且文案展示本英雄 10 局
    store.dataset.table(None)[1]["17"]["2128"] = {"games": 10, "wins": 6, "win_rate": 0.6}
    row_small = recommend.evaluate(store, "17", ["2128"])["slots"][0]
    assert row_small["display_win_scope"] == "global"
    assert "本英雄10局" in recommend.win_text(row_small)
    store.set_band(None)

    # 3. pbe 极低样本（pbe_games < 1000）补 sample_warning=True 且不压倒正式服高样本首选
    store.dataset.meta["provisional_augments"] = {"3086": {"games": 150, "wins": 135, "win_rate": 0.90}}
    store.augments["3086"] = {"id": "3086", "name": "低样本测试服", "rarity": "gold", "new": True}
    store.dataset.table(None)[1]["17"]["1029"] = {"games": 40000, "wins": 22000, "win_rate": 0.55}
    store.dataset.table(None)[1]["17"]["2128"] = {"games": 30000, "wins": 15600, "win_rate": 0.52}
    ev_pbe = recommend.evaluate(store, "17", ["3086", "1029", "2128"])
    pbe_row = ev_pbe["slots"][0]
    assert pbe_row["basis"] == "pbe" and pbe_row["sample_warning"] is True and pbe_row["thin"] == "few"
    assert ev_pbe["best_index"] == 1  # 正式服高样本首选不被低样本测试服压倒


def test_icons_negative_cache_lazy_pool_size_cap_and_retry(tmp_path, monkeypatch):
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    monkeypatch.setattr(icons, "bundled_icons", lambda: {"item": {"1001": base64.b64encode(png).decode()}})
    cache = icons.IconCache(tmp_path, allow_network=False)
    try:
        # allow_network=False 不提前建 ThreadPoolExecutor，且兼容 ._threads / .shutdown()
        assert cache._pool._executor is None
        assert not cache._pool._threads
        assert cache.local("item", "missing_key", None) is None
        # 命中负缓存后不再调用磁盘 exists / stat
        with monkeypatch.context() as mp:
            mp.setattr(Path, "exists", lambda self: pytest.fail("negative cache must not touch disk"))
            assert cache.local("item", "missing_key", None) is None
    finally:
        cache._pool.shutdown()

    # _download 限制大小 512 KB：超大响应被拒绝且不落盘
    cache_dl = icons.IconCache(tmp_path / "dl", allow_network=True)
    try:
        oversized = b"\x89PNG\r\n\x1a\n" + b"x" * (icons.MAX_ICON_BYTES + 10)

        class BigSess:
            def get(self, url, timeout, stream=False):
                return SimpleNamespace(status_code=200, headers={}, iter_content=lambda n: iter([oversized]), close=lambda: None)

        monkeypatch.setattr(http, "_session", BigSess())
        dst = tmp_path / "dl" / "item" / "999.png"
        cache_dl._download(dst, "https://example.invalid/999.png", str(dst))
        assert not dst.exists()
        assert str(dst) in cache_dl._failed

        # Windows PermissionError 重试替换成功
        monkeypatch.setattr(icons.sys, "platform", "win32")
        monkeypatch.setattr(icons.time, "sleep", lambda s: None)
        orig_replace = Path.replace
        tries = [0]

        def flaky_replace(self, target):
            if self.name.endswith(".tmp") and tries[0] < 2:
                tries[0] += 1
                raise PermissionError("busy")
            return orig_replace(self, target)

        monkeypatch.setattr(Path, "replace", flaky_replace)

        class GoodSess:
            def get(self, url, timeout, stream=False):
                return SimpleNamespace(status_code=200, headers={}, iter_content=lambda n: iter([png]), close=lambda: None)

        monkeypatch.setattr(http, "_session", GoodSess())
        dst_ok = tmp_path / "dl" / "item" / "1002.png"
        cache_dl._download(dst_ok, "https://example.invalid/1002.png", str(dst_ok))
        assert dst_ok.read_bytes() == png and tries[0] == 2
    finally:
        cache_dl._pool.shutdown()


def test_patch_max_bytes_and_streaming_gzip_bomb_guard(tmp_path, monkeypatch):
    real_body = b"small-valid-body"
    bomb_raw = gzip.compress(b"A" * 500_000)
    manifest = {
        "schema_version": 1, "version": "1.3.0", "encoding": "gzip",
        "files": {"AramHex.exe": {"size": len(real_body), "sha256": hashlib.sha256(real_body).hexdigest()}},
        "patchable": ["AramHex.exe"],
        "packed": {"AramHex.exe": len(bomb_raw)},
    }
    seen_max_bytes = []

    def fake_fetch(url, **kw):
        seen_max_bytes.append((url, kw.get("max_bytes")))
        if url.endswith(".gz"):
            return bomb_raw
        raise http.FetchError("响应超过大小上限")

    monkeypatch.setattr(http, "fetch", fake_fetch)
    with pytest.raises(patch.NeedFullInstall, match="AramHex.exe"):
        patch.download(manifest, ["AramHex.exe"], tmp_path / "app", sources=["https://example.invalid"])
    assert seen_max_bytes == [
        ("https://example.invalid/files/AramHex.exe.gz", len(bomb_raw)),
        ("https://example.invalid/files/AramHex.exe", len(real_body)),
    ]


def test_update_slow_download_triggers_without_content_length(monkeypatch, tmp_path):
    clock = [0.0]

    class NoLenResp:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, n):
            for _ in range(5):
                clock[0] += 5.0
                yield b"x" * 1024

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cloud, "get_update", lambda *a, **k: NoLenResp())
    info = {"file": "AramHex-Setup-9.exe", "url": "https://example.invalid/s.exe", "sha256": "0" * 64}
    with pytest.raises(update.SlowDownload):
        update.download(info, folder=tmp_path)


def test_config_mark_user_locked_numeric_bounds_and_rank_bidi_escapes(tmp_path):
    # config.Settings.load 数值与枚举兜底
    p = tmp_path / "config.json"
    p.write_text(json.dumps({
        "install_id": "0123456789abcdef",
        "scan_interval_ms": -5,
        "idle_scan_ms": "fast",
        "refresh_hours": float("999"),
        "match_threshold": True,
        "smoothing_games": 300.5,
        "vision_priority": "realtime",
        "badge_position": "middle",
        "data_band": "challenger",
        "check_data_updates": "yes",
        "idle_ocr_guard": True,
    }), encoding="utf-8")
    s = config.Settings.load(p)
    dflt = config.Settings()
    assert s.scan_interval_ms == dflt.scan_interval_ms
    assert s.idle_scan_ms == dflt.idle_scan_ms
    assert s.refresh_hours == dflt.refresh_hours
    assert s.match_threshold == dflt.match_threshold
    assert s.smoothing_games == dflt.smoothing_games
    assert s.vision_priority == dflt.vision_priority
    assert s.badge_position == dflt.badge_position
    assert s.data_band == ""
    assert s.check_data_updates is True
    # 既有官方测试契约（test_idle_ocr_guard.py）要求本地配置读入归 False
    assert s.idle_ocr_guard is False

    # mark_user 并发加锁不丢失键
    threads = [threading.Thread(target=lambda idx=i: [s.mark_user(f"k{idx}_{j}") for j in range(30)]) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert len({k for k in s.user_set if k.startswith("k")}) == 120

    # rank.py 源码中不得再含裸不可见 Bidi 控制字符，且 normalize 清理 U+061C
    rank_src = (ROOT / "lolhex" / "rank.py").read_text(encoding="utf-8")
    forbidden_bidi = set("\u061c\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2066\u2067\u2068\u2069\ufeff")
    assert not (forbidden_bidi & set(rank_src))
    assert r"\u061c" in rank_src
    assert rank.normalize("\u061c提莫\u2066#\u206912345\u200f") == "提莫#12345"
