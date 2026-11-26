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
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from conftest import make_dataset
from lolhex import cloud, crashlog, panel, recommend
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

    # 必须剔除的零引用插件
    for drop_name in (
        "PySide6/Qt6Svg.dll",
        "PySide6/plugins/iconengines/qsvgicon.dll",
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
    ):
        assert not keep((drop_name, "", "BINARY")), drop_name

    # 绝不能误删的关键运行时文件
    for must_keep in (
        "PySide6/plugins/imageformats/qico.dll",
        "PySide6/Qt6Network.dll",
        "PIL/_imagingft.cp312-win_amd64.pyd",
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
    report = tmp_path / "selftest.json"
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
    for key in ("gui_ok", "icon_ok", "ipc_ok", "theme_ok", "deps_ok", "ocr_ok", "mss_ok"):
        assert data[key] is True, (key, data)
    assert data["rapidfuzz_ratio"] == 100.0
