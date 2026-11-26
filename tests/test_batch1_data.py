"""Batch 1：数据、推荐、网络与并发隐私健壮性单元测试。"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import logging
import lzma
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import requests

from conftest import make_dataset
from lolhex import cloud, cloudsettings, config, crashlog, logupload, panel, patch, rank, recommend, update
from lolhex.config import Settings, atomic_write_text
from lolhex.data import http, icons, official, public, tencent


# ==================== 1. 原子写盘、Settings 锁纪律与字段校验 ====================


def test_atomic_write_text_retries_permission_error_and_cleans_on_failure(tmp_path, monkeypatch):
    target = tmp_path / "demo.json"
    target.write_text("old", encoding="utf-8")

    real_replace = os.replace
    attempts = [0]

    def flaky_replace(src, dst):
        attempts[0] += 1
        if attempts[0] < 3:
            raise PermissionError("busy")
        return real_replace(src, dst)

    monkeypatch.setattr(config.os, "replace", flaky_replace)
    monkeypatch.setattr(config.time, "sleep", lambda _: None)
    atomic_write_text(target, "new-data")
    assert target.read_text(encoding="utf-8") == "new-data"
    assert attempts[0] == 3
    assert [p.name for p in tmp_path.iterdir()] == ["demo.json"]

    def always_fail(src, dst):
        raise PermissionError("locked")

    monkeypatch.setattr(config.os, "replace", always_fail)
    with pytest.raises(PermissionError):
        atomic_write_text(target, "broken")
    assert target.read_text(encoding="utf-8") == "new-data"
    assert [p.name for p in tmp_path.iterdir()] == ["demo.json"]  # 失败必须清理临时文件


def test_cloud_refresh_uses_atomic_write_under_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("ARAMHEX_HOME", str(tmp_path))
    monkeypatch.setattr(cloud, "_cache", None)
    writes = []
    real_atomic = cloud.atomic_write_text

    def tracked_atomic(path, text):
        # 在 refresh 的写盘点，_lock 应处于已获取状态
        assert not cloud._lock.acquire(blocking=False)
        writes.append(path)
        return real_atomic(path, text)

    class Resp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"min_version": "1.2.3"}

    monkeypatch.setattr(cloud, "atomic_write_text", tracked_atomic)
    monkeypatch.setattr(cloud.requests, "get", lambda *a, **k: Resp())
    cfg = cloud.refresh()
    assert cfg["min_version"] == "1.2.3"
    assert writes == [tmp_path / "cloud.json"]
    assert json.loads((tmp_path / "cloud.json").read_text(encoding="utf-8"))["min_version"] == "1.2.3"


def test_cloudsettings_apply_concurrent_with_save(tmp_path):
    p = tmp_path / "config.json"
    s = Settings.load(p)
    errors = []

    def applier():
        try:
            for i in range(40):
                cfg = cloud._merge({"settings": [{"id": f"r{i % 2}", "force": {"badge_position": "bottom" if i % 2 else "top"}}]})
                cloudsettings.apply(s, cfg, "1.2.0")
        except Exception as e:
            errors.append(e)

    def saver():
        try:
            for _ in range(40):
                s.set_by_user("overlay_corner", "top-left")
                s.save(p)
        except Exception as e:
            errors.append(e)

    t1, t2 = threading.Thread(target=applier), threading.Thread(target=saver)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errors
    saved = json.loads(p.read_text(encoding="utf-8"))
    assert saved["overlay_corner"] == "top-left"


def test_logupload_merges_extra_without_lost_update(tmp_path, monkeypatch):
    monkeypatch.setenv("ARAMHEX_HOME", str(tmp_path))
    (tmp_path / "aramhex.log").write_text("hello\n", encoding="utf-8")
    p = tmp_path / "config.json"
    s = Settings.load(p)
    s.install_id = "0123456789abcdef"
    s.extra["logs_sent"] = [s.install_id + ":old"]

    class Resp:
        status_code = 200

    def post(url, **kw):
        # 模拟上传期间并发往 extra 写入其他单号和失败记录
        with s._lock:
            s.extra["logs_sent"] = [*s.extra["logs_sent"], s.install_id + ":concurrent"]
            s.extra["logs_tries"] = {s.install_id + ":other": 2}
        return Resp()

    monkeypatch.setattr(logupload.requests, "post", post)
    cfg = cloud._merge({"logs": {"request": [s.install_id + ":new1"]}})
    done = logupload.maybe_upload(s, cfg)
    assert done == [s.install_id + ":new1"]
    assert s.extra["logs_sent"] == [
        s.install_id + ":old",
        s.install_id + ":concurrent",
        s.install_id + ":new1",
    ]
    assert s.extra["logs_tries"] == {s.install_id + ":other": 2}


def test_settings_load_sanitizes_invalid_fields_and_logs_warning(tmp_path, caplog):
    p = tmp_path / "config.json"
    bad = {
        "install_id": "0123456789abcdef",
        "smoothing_games": -10,
        "scan_interval_ms": 0,
        "idle_scan_ms": -1,
        "refresh_hours": 0,
        "bootstrap_interval_s": "3",
        "recheck_seconds": -2.0,
        "pending_seconds": True,
        "low_match_reads": 0,
        "match_threshold": 150,
        "my_rank": ["not-a-dict"],
        "riot_id": 12345,
        "seen_notice": None,
        "last_version": {"v": 1},
        "vision_priority": "turbo",
        "color_check": "invalid",
        "overlay_corner": "center",
        "badge_position": "left",
        "data_band": "challenger",
        "check_data_updates": "yes",
    }
    p.write_text(json.dumps(bad), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="lolhex.config"):
        s = Settings.load(p)
    d = Settings()
    assert s.smoothing_games == d.smoothing_games
    assert s.scan_interval_ms == d.scan_interval_ms
    assert s.idle_scan_ms == d.idle_scan_ms
    assert s.refresh_hours == d.refresh_hours
    assert s.bootstrap_interval_s == d.bootstrap_interval_s
    assert s.recheck_seconds == d.recheck_seconds
    assert s.pending_seconds == d.pending_seconds
    assert s.low_match_reads == d.low_match_reads
    assert s.match_threshold == d.match_threshold
    assert s.my_rank == {}
    assert s.riot_id == "" and s.seen_notice == "" and s.last_version == ""
    assert s.vision_priority == d.vision_priority
    assert s.color_check == d.color_check
    assert s.overlay_corner == d.overlay_corner
    assert s.badge_position == d.badge_position
    assert s.data_band == ""
    assert s.check_data_updates is True
    assert any("无效，回退" in r.getMessage() for r in caplog.records)

    # 合法边界 0 值必须保留
    p.write_text(json.dumps({
        "install_id": "0123456789abcdef",
        "smoothing_games": 0,
        "full_scan_gap_x": 0,
        "auto_idle_factor": 0,
        "active_hold_s": 0,
        "garbled_rescan_max": 0,
    }), encoding="utf-8")
    s2 = Settings.load(p)
    assert (s2.smoothing_games, s2.full_scan_gap_x, s2.auto_idle_factor, s2.active_hold_s, s2.garbled_rescan_max) == (0, 0.0, 0.0, 0.0, 0)


# ==================== 2. 隐私脱敏与安全边界加固 ====================


def test_logupload_redact_normalizes_riot_id_fullwidth_hash_and_home_name(monkeypatch):
    for key in ("USERNAME", "USER", "COMPUTERNAME", "USERDOMAIN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(logupload.Path, "home", classmethod(lambda cls: Path("C:/Users/SecretHome")))

    raw_id = "\u2066魅 惑\u2069＃ 60051"
    sample = (
        "玩家 \u2066魅 惑\u2069＃ 60051 清洗后 魅 惑#60051 单独 魅 惑 "
        "他人 亚索＃AB12 目录 SecretHome 内含 SecretHomeExtra\n"
    )
    out = logupload.redact(sample, raw_id)
    assert "魅 惑" not in out and "60051" not in out and "亚索" not in out and "AB12" not in out
    assert "SecretHome " not in out and "SecretHomeExtra" in out  # ASCII 完整词边界


def test_cloud_merge_validates_rank_api_https_only():
    for bad in ("http://evil.example/api", "javascript:alert(1)", "", 123):
        cfg = cloud._merge({"rank": {"api": bad}})
        assert cfg["rank"]["api"].startswith("https://")
        assert cfg["rank"]["api"].endswith("/api/rank")
    ok = cloud._merge({"rank": {"api": "https://rank.example/v2/rank"}})
    assert ok["rank"]["api"] == "https://rank.example/v2/rank"


def test_cloud_event_supports_trailing_z_and_rejects_naive_or_bad_types(monkeypatch):
    monkeypatch.setattr(cloud, "_cache", cloud._merge({
        "event": {"mode": "first-prismatic", "label": "首次必棱彩",
                  "start": "2020-01-01T00:00:00Z", "end": "2099-01-01T00:00:00Z"}
    }))
    ev = cloud.event()
    assert ev == {"mode": "first-prismatic", "label": "首次必棱彩"}

    # 无时区 naive 时间不抛 TypeError，返回 None
    monkeypatch.setattr(cloud, "_cache", cloud._merge({
        "event": {"mode": "first-prismatic", "start": "2020-01-01T00:00:00", "end": "2099-01-01T00:00:00"}
    }))
    assert cloud.event() is None

    # 非字符串类型不抛异常，返回 None
    monkeypatch.setattr(cloud, "_cache", {
        **cloud._merge({}),
        "event": {"mode": "first-prismatic", "start": 123456, "end": ""},
    })
    assert cloud.event() is None


def test_rank_describe_escapes_html_and_handles_malformed_payloads():
    res = {
        "as_of": "2026-<b>10</b>",
        "results": [
            {"top": 0.031, "band_name": "<高分>", "region_name": "艾&欧", "games": 120,
             "solo_top": 0.05, "solo_games": 30},
            {"region_name": "<script>x</script>", "band_name": "中分"},
            {"broken": True},
        ],
    }
    html_out = rank.describe(res)
    assert "&lt;高分&gt;" in html_out and "艾&amp;欧" in html_out
    assert "&lt;script&gt;x&lt;/script&gt;" in html_out
    assert "<br>" in html_out

    for malformed in (
        None,
        [],
        {},
        {"results": []},
        {"results": ["bad"]},
        {"results": [{"top": "nan", "band_name": "高分", "region_name": "一区", "games": 10}]},
        {"results": [{"top": True, "band_name": "高分", "region_name": "一区", "games": 10}]},
        {"results": [{"top": 0.1, "band_name": 123, "region_name": "一区", "games": 10}]},
        {"results": [{"top": 0.1, "region_name": "一区"}]},
    ):
        assert rank.describe(malformed) == ""


# ==================== 3. 推荐评分与面板一致性 ====================


def test_recommend_low_score_thin_few_marked_reroll_and_high_score_stays_ok(store):
    heroes, augs = store.dataset.table(None)
    base = heroes["17"]["win_rate"]
    # 1029 样本充足且为基准，2128 为 500 局（thin="few"）且低分陷阱卡，1373 为 500 局（thin="few"）但高分
    augs["17"]["1029"] = {"games": 2000, "wins": round(2000 * (base + 0.01)), "win_rate": base + 0.01}
    augs["17"]["2128"] = {"games": 500, "wins": round(500 * (base - 0.08)), "win_rate": base - 0.08}
    augs["17"]["1373"] = {"games": 500, "wins": round(500 * (base + 0.06)), "win_rate": base + 0.06}
    ev = recommend.evaluate(store, "17", ["1029", "2128", "1373"])
    assert ev["best_index"] == 0
    assert ev["slots"][1]["thin"] == "few" and ev["slots"][1]["verdict"] == "reroll"
    assert ev["slots"][2]["thin"] == "few" and ev["slots"][2]["verdict"] == "ok"


def test_recommend_win_text_zero_global_win_new_band_and_clamped_rank_src(store):
    assert recommend.win_text({"win": None, "win_all": 0.5234}) == "全体胜率52.3%"
    assert recommend.win_text({"win": None, "win_all": None}) == ""

    # 未识别英雄且某海克斯胜率为 0.0 时，不应因 falsy 被跳过
    store.ranks["augments"]["2128"] = {"win": 0.0, "games": 100}
    ev_no_hero = recommend.evaluate(store, None, ["2128", "1029", None])
    assert ev_no_hero["slots"][0]["basis"] == "global_win"
    assert ev_no_hero["slots"][0]["win"] == 0.0

    # 选分段时：新海克斯本段 5 局、全体 40000 局（>=30）不切 display_win_scope="global"；
    # 全体 10 局（<30）才切 display_win_scope="global"
    store.set_band("high")
    store.augments["1029"] = {**store.augments["1029"], "new": True}
    store.dataset.table("high")[1]["17"]["1029"] = {"games": 5, "wins": 3, "win_rate": 0.6}
    ev_big_all = recommend.evaluate(store, "17", ["1029", None, None])
    assert "display_win_scope" not in ev_big_all["slots"][0]

    store.dataset.table(None)[1]["17"]["1029"] = {"games": 10, "wins": 6, "win_rate": 0.6}
    ev_small_all = recommend.evaluate(store, "17", ["1029", None, None])
    assert ev_small_all["slots"][0]["display_win_scope"] == "global"

    # rank_src 合成 win 超过 1.0 时夹紧至 [0.0, 1.0]，仍保留排名
    store.dataset.table("high")[0]["17"]["win_rate"] = 0.95
    store.dataset.table("high")[1]["17"]["2128"] = {"games": 50000, "wins": 50000, "win_rate": 1.0}
    store.dataset.table(None)[1]["17"]["2128"] = {"games": 50000, "wins": 50000, "win_rate": 1.0}
    ev_clamp = recommend.evaluate(store, "17", ["2128", None, None])
    assert ev_clamp["slots"][0].get("rank") is not None


def test_panel_consistency_and_by_win_zero_games(store):
    # by_win 过滤 games=0 的行，保留 games=None 的行
    rows = [
        {"win": 0.9, "pick": 0.5, "games": 0},
        {"win": 0.6, "pick": 0.5, "games": 20},
        {"win": 0.7, "pick": 0.5},
    ]
    out = panel.by_win(rows, min_games=10)
    assert [r["win"] for r in out] == [0.7, 0.6]

    # hero_panel 过滤 excluded、HIDDEN_AUGMENTS，并应用 display_name、i18n 中文名与分段 0 局 blend source="public"
    store.dataset.meta["excluded_augments"] = {"1373": {"reason": "任务替换"}}
    store.augments["3170"] = {"id": "3170", "name": "重型", "rarity": "gold"}
    store.augments["3176"] = {"id": "3176", "name": "", "rarity": "gold"}
    store.augments.pop("3262", None)
    hero_data = store.official_hero("17", allow_network=False)
    hero_data["augments"].extend([
        {"id": "3170", "rarity": "gold", "tier": "A"},
        {"id": "3176", "rarity": "gold", "tier": "B"},
        {"id": "3262", "rarity": "gold", "tier": "A"},
    ])
    store.set_band("high")
    # 2128 在 high 分段删掉（本段 0 局），但全体有数据 → blend 有值，source 必须为 "public"
    store.dataset.table("high")[1]["17"].pop("2128", None)
    p = panel.hero_panel(store, "17", allow_network=False)
    by_id = {a["id"]: a for a in p["augments"]}
    assert "1373" not in by_id and "3176" not in by_id
    assert by_id["3170"]["name"] == "重型（强化 Q）"
    assert by_id["3262"]["name"] == "史莱姆时间"
    assert by_id["2128"]["win"] is None and by_id["2128"]["delta"] is not None and by_id["2128"]["source"] == "public"


def test_tencent_dollar_list_skips_empty_items():
    raw = {
        "code": 0,
        "data": {
            "_fieldValues": {
                "R1": json.dumps({
                    "dtstatdate": "20261010",
                    "itemshoes": "$0.1$0.5#, ,$0.1$0.5#3020$0.4$0.55",
                    "itemout": "$0.2$0.5#1042,3113$0.3$0.52",
                })
            }
        },
    }
    parsed = tencent.parse_hero_hex(raw)
    assert [x["item"] for x in parsed["builds"]["shoes"]] == ["3020"]
    assert [x["items"] for x in parsed["builds"]["start"]] == [["1042", "3113"]]


# ==================== 4. 数据激活、网络健壮性、内存与缓存优化 ====================


def test_public_activation_outside_guard_and_single_read(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    make_dataset(bundled, snapshot_at="2026-10-13T00:00:00+08:00")
    store = public.PublicStore(tmp_path / "data", bundled=bundled, base_url=[], check_updates=False)
    assert not hasattr(store, "_views")

    # 先放一份旧下载版，使切换产生 backup
    make_dataset(store.downloaded, snapshot_at="2026-10-15T00:00:00+08:00", patch="16.21")
    store.reload_dataset()
    pending = store.downloaded.with_name("public-pending")
    make_dataset(pending, snapshot_at="2026-10-20T00:00:00+08:00", patch="16.22")

    in_guard = [False]
    dataset_in_guard = []
    rmtree_in_guard = []

    @contextmanager
    def guard():
        in_guard[0] = True
        try:
            yield
        finally:
            in_guard[0] = False

    real_init = public.Dataset.__init__
    real_rmtree = public.shutil.rmtree

    def spy_init(self, *a, **k):
        dataset_in_guard.append(in_guard[0])
        return real_init(self, *a, **k)

    def spy_rmtree(*a, **k):
        rmtree_in_guard.append(in_guard[0])
        return real_rmtree(*a, **k)

    store.activation_guard = guard
    monkeypatch.setattr(public.Dataset, "__init__", spy_init)
    monkeypatch.setattr(public.shutil, "rmtree", spy_rmtree)

    assert store._activate_pending_data() is True
    assert store.dataset.patch == "16.22"
    assert store.dataset.folder == store.downloaded
    assert dataset_in_guard and not any(dataset_in_guard)  # Dataset 预校验全部在锁外
    assert rmtree_in_guard and not any(rmtree_in_guard)    # backup 删除全部在锁外
    assert "" in store.dataset._tables                     # 全体表已在单次读盘校验中缓存


def test_public_dynamic_urls_backoff_pack_limit_and_hold_event(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    make_dataset(bundled)

    mirrors = ["https://m1.example/data"]
    sites = ["https://s1.example"]
    monkeypatch.setattr(public.cloud, "mirrors", lambda kind: list(mirrors) if kind == "data" else [])
    monkeypatch.setattr(public.cloud, "sites", lambda: list(sites))
    store = public.PublicStore(tmp_path / "data", bundled=bundled, check_updates=True)
    assert store._active_base_urls() == ["https://m1.example/data", "https://s1.example/u/data"]

    # 云控更新后自动拿到最新源
    mirrors[:] = ["https://m2.example/data"]
    sites[:] = ["https://s2.example"]
    assert store._active_base_urls() == ["https://m2.example/data", "https://s2.example/u/data"]

    # 外部手动覆写 base_urls 时沿用固定列表
    store.base_urls = ["http://127.0.0.1:9"]
    assert store._active_base_urls() == ["http://127.0.0.1:9"]

    # 全部源失败：不更新 _last_sync，写入 _failed_at，按 min(sync_every_s, 600) 退避重试
    clock = [10000.0]
    monkeypatch.setattr(public.time, "time", lambda: clock[0])
    calls = []
    monkeypatch.setattr(public.requests, "get", lambda url, **k: calls.append(url) or (_ for _ in ()).throw(requests.ConnectionError("offline")))
    assert store.sync_data() is False
    assert store._last_sync == 0.0 and store._failed_at == 10000.0 and len(calls) == 1
    clock[0] += 300
    assert store.sync_data() is False and len(calls) == 1  # 退避期内不重复请求
    clock[0] += 301
    assert store.sync_data() is False and len(calls) == 2  # 超过 600s 自动重试（不锁死 6 小时）

    # hold() 变为 True 时不提前污染 self.event / self.event_fallback
    busy = [False]
    store.hold = lambda: busy[0]
    store.event = None
    store.event_fallback = False

    @contextmanager
    def race_guard():
        # 模拟进入双锁前瞬间进入对局
        busy[0] = True
        yield

    store.activation_guard = race_guard
    assert store.reload_dataset(event={"mode": "first-prismatic", "label": "首次必棱彩"}) is False
    assert store.event is None and store.event_fallback is False

    # unpack 解压上限保护
    monkeypatch.setattr(public, "PACK_MAX_UNPACKED", 1024)
    bomb = lzma.compress(b"A" * 4096)
    with pytest.raises(public.DatasetError, match="上限"):
        public.unpack(bomb)


def test_official_prune_outside_guard_and_sync_does_not_block_status(tmp_path, monkeypatch):
    from test_official_data import Server, package, payload

    data = payload()
    static_path, heroes_path = tmp_path / "static.json", tmp_path / "heroes.json"
    static_path.write_text(json.dumps(data["static"]), encoding="utf-8")
    heroes_path.write_text(json.dumps(data["heroes"]), encoding="utf-8")
    server = Server(revision=1)
    now = [1000000.0]
    client = official.ManagedOfficial(
        tmp_path / "official", static_path, heroes_path,
        minutes=lambda: 60, sources=lambda: ["https://own.example/official"],
        hold=lambda: False, clock=lambda: now[0], session=server,
    )
    assert client.sync()

    # 第 2 版激活时校验 _prune_revisions 在 activation_guard 之外执行
    in_guard = [False]
    prune_in_guard = []

    @contextmanager
    def guard():
        in_guard[0] = True
        try:
            yield
        finally:
            in_guard[0] = False

    real_prune = client._prune_revisions

    def spy_prune(*a, **k):
        prune_in_guard.append(in_guard[0])
        return real_prune(*a, **k)

    client.activation_guard = guard
    monkeypatch.setattr(client, "_prune_revisions", spy_prune)
    server.manifest, server.blob = package(revision=2)
    now[0] += 3600
    assert client.sync()
    assert prune_in_guard == [False]

    # 网络请求阻塞期间：status()/seconds_until_check() 不被 _lock 阻塞，且并发 sync() 立即返回 False
    started, release = threading.Event(), threading.Event()
    orig_get = server.get

    def blocking_get(url, **kw):
        started.set()
        assert release.wait(5)
        return orig_get(url, **kw)

    server.manifest, server.blob = package(revision=3)
    server.get = blocking_get
    now[0] += 3600
    t = threading.Thread(target=client.sync)
    t.start()
    try:
        assert started.wait(2)
        assert client.status()["official_revision"] == 2
        assert client.sync() is False  # 并发 sync 由 _sync_lock 非阻塞跳过
    finally:
        release.set()
        t.join(5)
    assert client.snapshot.revision == 3


def test_http_retry_shortcircuit_thread_local_session_and_max_bytes(monkeypatch):
    # 4xx（非 429）短路不重试、不 sleep；5xx 重试且最后一次失败不再 sleep
    sleeps = []
    monkeypatch.setattr(http.time, "sleep", sleeps.append)
    monkeypatch.setattr(http, "_throttle", lambda: None)

    class FakeResp:
        def __init__(self, code, chunks=(b"ok",)):
            self.status_code = code
            self._chunks = chunks
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(str(self.status_code))
        def iter_content(self, n):
            yield from self._chunks

    calls = []

    class FakeSess:
        def __init__(self, codes):
            self._codes = iter(codes)
        def get(self, url, timeout=None, headers=None):
            calls.append((url, timeout))
            return FakeResp(next(self._codes))

    monkeypatch.setattr(http, "_get_session", lambda: FakeSess([400]))
    with pytest.raises(http.FetchError):
        http.get("https://example.invalid/a", retries=2)
    assert len(calls) == 1 and sleeps == []  # 400 短路，不重试不 sleep

    calls.clear()
    monkeypatch.setattr(http, "_get_session", lambda: FakeSess([429, 200]))
    resp = http.get("https://example.invalid/rate", retries=2)
    assert resp.status_code == 200 and len(calls) == 2 and len(sleeps) == 1  # 429 正常重试

    calls.clear()
    sleeps.clear()
    monkeypatch.setattr(http, "_get_session", lambda: FakeSess([503, 503, 503]))
    with pytest.raises(http.FetchError):
        http.get("https://example.invalid/b", retries=2)
    assert len(calls) == 3 and len(sleeps) == 2  # 最后一次失败不再 sleep

    # _throttle 锁外 sleep
    monkeypatch.undo()
    sleep_lock_held = []
    monkeypatch.setattr(http, "_last_request", time.monotonic())
    monkeypatch.setattr(http.time, "sleep", lambda _: sleep_lock_held.append(not http._lock.acquire(blocking=False)) or (
        http._lock.release() if sleep_lock_held and not sleep_lock_held[-1] else None))
    http._throttle()
    assert sleep_lock_held == [False]

    # 每线程独立 Session（保留对象引用避免线程结束后 GC 复用同地址）
    monkeypatch.undo()
    sessions = []
    barrier = threading.Barrier(2)

    def grab():
        s = http._get_session()
        sessions.append(s)
        barrier.wait(timeout=2)

    ts = [threading.Thread(target=grab), threading.Thread(target=grab)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(sessions) == 2 and sessions[0] is not sessions[1]

    # fetch 支持 session、分离超时与 max_bytes
    seen_timeout = []
    class StreamSess:
        def get(self, url, headers=None, timeout=None, stream=False):
            seen_timeout.append(timeout)
            return FakeResp(200, chunks=[b"a" * 50, b"b" * 60])

    with pytest.raises(http.FetchError, match="上限"):
        http.fetch("https://example.invalid/big", timeout=20, session=StreamSess(), max_bytes=100)
    assert seen_timeout == [(6.0, 20.0)]


def test_icons_bundled_cache_skips_repeated_disk_io(tmp_path, monkeypatch):
    png = b"\x89PNG\r\n\x1a\nfake"
    monkeypatch.setattr(icons, "bundled_icons", lambda: {"item": {"1001": base64.b64encode(png).decode()}})
    cache = icons.IconCache(tmp_path, allow_network=False)
    try:
        p1 = cache.local("item", "1001", None)
        assert p1 == (tmp_path / "item" / "1001.png").as_posix()
        # 二次调用命中 _bundled_paths，不再触碰 Path.exists / Path.stat
        monkeypatch.setattr(Path, "exists", lambda self: (_ for _ in ()).throw(AssertionError("should not stat/exists")))
        monkeypatch.setattr(Path, "stat", lambda self: (_ for _ in ()).throw(AssertionError("should not stat")))
        assert cache.local("item", "1001", None) == p1
    finally:
        cache._pool.shutdown()


def test_patch_404_only_fallback_demotes_bad_source_and_probes_gz(tmp_path, monkeypatch):
    body1 = b"file-one-content"
    body2 = b"file-two-content"
    manifest = {
        "schema_version": 1,
        "version": "1.2.3",
        "encoding": "gzip",
        "files": {
            "AramHex.exe": {"sha256": hashlib.sha256(body1).hexdigest(), "size": len(body1)},
            "_internal/lolhex/a.py": {"sha256": hashlib.sha256(body2).hexdigest(), "size": len(body2)},
        },
        "patchable": ["AramHex.exe", "_internal/lolhex/a.py"],
    }
    asked = []

    def fake_fetch(url, **kw):
        asked.append(url)
        if url.startswith("https://bad.example"):
            resp = requests.Response()
            resp.status_code = 503
            raise requests.HTTPError("503", response=resp)
        if url.endswith("AramHex.exe.gz"):
            resp = requests.Response()
            resp.status_code = 404
            raise requests.HTTPError("404", response=resp)
        if url.endswith("AramHex.exe"):
            return body1
        if url.endswith("a.py.gz"):
            return gzip.compress(body2)
        raise AssertionError(f"unexpected {url}")

    monkeypatch.setattr(http, "fetch", fake_fetch)
    staging = patch.download(
        manifest,
        ["AramHex.exe", "_internal/lolhex/a.py"],
        tmp_path,
        sources=["https://bad.example", "https://good.example"],
    )
    assert (staging / "AramHex.exe").read_bytes() == body1
    assert (staging / "_internal/lolhex/a.py").read_bytes() == body2
    # bad.example 503 后不同源回退非 .gz；且被降权移至队尾，第二个文件直接先问 good.example
    assert "https://bad.example/files/AramHex.exe" not in asked
    assert asked == [
        "https://bad.example/files/AramHex.exe.gz",
        "https://good.example/files/AramHex.exe.gz",
        "https://good.example/files/AramHex.exe",
        "https://good.example/files/_internal/lolhex/a.py.gz",
    ]

    # 流式 gzip 限大小防炸弹
    bomb = gzip.compress(b"x" * 2048)
    with pytest.raises(ValueError, match="超出"):
        patch._gunzip_limited(bomb, 1024)

    # prepare() 在 encoding == "gzip" 时传 biggest + ".gz" 给 rank_by_speed
    probed = []
    root = tmp_path / "app"
    root.mkdir()
    big_manifest = {
        "schema_version": 1,
        "version": "1.2.3",
        "encoding": "gzip",
        "files": {"AramHex.exe": {"sha256": hashlib.sha256(body1).hexdigest(), "size": patch.RANK_MIN_BYTES + 1}},
        "patchable": ["AramHex.exe"],
    }
    monkeypatch.setattr(patch, "fetch_manifest", lambda v, s: (big_manifest, s[0]))
    monkeypatch.setattr(patch, "rank_by_speed", lambda order, rel: probed.append(rel) or order)
    monkeypatch.setattr(patch, "download", lambda *a, **k: root / patch.STAGING)
    patch.prepare("1.2.3", root=root, sources=["https://a.example", "https://b.example"])
    assert probed == ["AramHex.exe.gz"]


@pytest.mark.site
def test_update_check_site_https_and_download_slow_when_total_zero(tmp_path, monkeypatch):
    sha = "b" * 64

    class SiteResp:
        def __init__(self, data): self._data = data
        def raise_for_status(self): pass
        def json(self): return self._data

    monkeypatch.setattr(update.requests, "get", lambda url, **k: SiteResp({
        "version": "2.0.0",
        "setup": {"name": "AramHex-Setup-2.0.0.exe", "sha256": sha, "size": 100, "url": "http://insecure.example/a.exe"},
    }))
    info = update.check_site("1.0.0")
    assert info["mirror"] is True and info["url"] is None

    # total == 0 且慢速时同样触发 SlowDownload 并删除半截文件
    class SlowResp:
        headers = {}
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def raise_for_status(self): pass
        def iter_content(self, size):
            assert size == 64 * 1024
            yield b"x" * 100
            yield b"y" * 100

    times = iter([0.0, 15.0, 16.0])
    monkeypatch.setattr(update.requests, "get", lambda *a, **k: SlowResp())
    monkeypatch.setattr(time, "monotonic", lambda: next(times))
    dl_info = {"file": "AramHex-Setup-2.0.0.exe", "url": "https://example.invalid/a.exe", "sha256": sha}
    with pytest.raises(update.SlowDownload):
        update.download(dl_info, folder=tmp_path, slow_bps=1000, slow_after_s=10)
    assert not (tmp_path / "AramHex-Setup-2.0.0.exe").exists()

    # 下载中途网络中断也必须清理半截文件
    class BrokenResp:
        headers = {"Content-Length": "1000"}
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def raise_for_status(self): pass
        def iter_content(self, size):
            yield b"partial"
            raise requests.ConnectionError("reset")

    monkeypatch.setattr(update.requests, "get", lambda *a, **k: BrokenResp())
    monkeypatch.setattr(time, "monotonic", lambda: 0.0)
    with pytest.raises(requests.ConnectionError):
        update.download(dl_info, folder=tmp_path, slow_bps=0)
    assert not (tmp_path / "AramHex-Setup-2.0.0.exe").exists()


def test_crashlog_throttles_fstat_and_closes_previous_handle(tmp_path, monkeypatch):
    # 使用独立文件避免污染测试进程原有 faulthandler 状态
    old_file = crashlog._file
    old_check = crashlog._last_check
    old_size = crashlog._last_size
    try:
        crashlog._file = None
        clock = [100.0]
        fstats = []
        real_fstat = os.fstat

        monkeypatch.setattr(crashlog.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(crashlog.os, "fstat", lambda fd: fstats.append(fd) or real_fstat(fd))
        monkeypatch.setattr(crashlog.faulthandler, "enable", lambda **k: None)
        monkeypatch.setattr(crashlog.faulthandler, "disable", lambda: None)

        crashlog.enable(tmp_path)
        first_handle = crashlog._file
        assert first_handle is not None and not first_handle.closed

        # 再次调用 enable() 应先关闭旧句柄
        crashlog.enable(tmp_path)
        assert first_handle.closed and crashlog._file is not first_handle

        # 空文件 5 秒内节流跳过 os.fstat
        crashlog.enforce_limit()
        assert len(fstats) == 1
        clock[0] += 1.0
        crashlog.enforce_limit()
        clock[0] += 3.9
        crashlog.enforce_limit()
        assert len(fstats) == 1
        clock[0] += 0.2
        crashlog.enforce_limit()
        assert len(fstats) == 2
    finally:
        if crashlog._file is not None:
            crashlog._file.close()
        crashlog._file = old_file
        crashlog._last_check = old_check
        crashlog._last_size = old_size
