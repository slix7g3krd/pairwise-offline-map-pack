"""六个线上缺陷修复点 + 生命周期入口的行为测试。

每个测试使用独立临时目录的 :class:`MapStore`，互不影响。
"""

import json

import pytest

from mobile.offlinemap import (
    MapStore,
    NetworkKind,
    PackInUseError,
    PackNotFoundError,
    IntegrityError,
    TILES_DIRNAME,
    TILE_INDEX_NAME,
    build_offlinemap,
    determinism_offlinemap,
    fallback_offlinemap,
    load_offlinemap,
    metrics_offlinemap,
    audit_offlinemap,
    ofm_local_search,
    ofm_nav_protect,
    ofm_network_policy,
    ofm_old_pack_clean,
    ofm_pack_index,
    ofm_pack_integrity,
    render_offlinemap,
    replay_offlinemap,
    validate_offlinemap,
)

SEARCH_ENTRIES = [
    {
        "name": "杭州",
        "aliases": ["杭州市", "hangzhou"],
        "point": [120.155, 30.274],
        "tile": "tiles/z10.tile",
    },
    {
        "name": "宁波",
        "aliases": ["宁波市", "ningbo"],
        "point": [121.544, 29.868],
        "tile": "tiles/z9.tile",
    },
]


@pytest.fixture()
def store(tmp_path):
    return MapStore(tmp_path / "ofm", seed=False)


# --------------------------------------------------------------------------- #
# 修复点 1：加载按包内索引
# --------------------------------------------------------------------------- #


def test_load_uses_in_pack_index_not_hardcoded_list(store):
    store.build_pack("测试省", 1, tile_levels=(8, 12),
                     search_entries=SEARCH_ENTRIES)
    result = store.load_pack("测试省")
    # 瓦片集合必须来自包内 tiles/index.json，而不是模块里写死的层级
    index_file = store.pack_dir("测试省", 1) / TILES_DIRNAME / TILE_INDEX_NAME
    index_doc = json.loads(index_file.read_text(encoding="utf-8"))
    assert [t["zoom"] for t in result["tiles"]] == [8, 12]
    assert [t["zoom"] for t in result["tiles"]] == [
        t["zoom"] for t in index_doc["tiles"]
    ]
    assert all(t["exists"] for t in result["tiles"])


def test_pack_index_reflects_tampered_index_file(store):
    store.build_pack("测试省", 1, tile_levels=(8, 9),
                     search_entries=SEARCH_ENTRIES)
    index_path = store.pack_dir("测试省", 1) / TILES_DIRNAME / TILE_INDEX_NAME
    doc = json.loads(index_path.read_text(encoding="utf-8"))
    doc["tiles"].append({"name": "z99.tile", "zoom": 99, "path": "tiles/z99.tile"})
    index_path.write_text(json.dumps(doc), encoding="utf-8")

    indexed = ofm_pack_index(store, region="测试省")
    assert 99 in [t["zoom"] for t in indexed["tiles"]]
    loaded = store.load_pack("测试省", zoom=99)
    assert loaded["tiles"][0]["exists"] is False


def test_load_missing_index_raises_integrity_error(store):
    store.build_pack("测试省", 1, tile_levels=(8,),
                     search_entries=SEARCH_ENTRIES)
    index_path = store.pack_dir("测试省", 1) / TILES_DIRNAME / TILE_INDEX_NAME
    index_path.unlink()
    with pytest.raises(IntegrityError):
        store.load_pack("测试省")


# --------------------------------------------------------------------------- #
# 修复点 2：删除按导航保护
# --------------------------------------------------------------------------- #


def test_delete_blocked_while_navigation_active(store):
    store.build_pack("测试省", 1, search_entries=SEARCH_ENTRIES)
    route = store.register_route("测试省", version=1)

    protection = ofm_nav_protect(store, region="测试省", version=1)
    assert protection["protected"] is True
    assert route.route_id in protection["active_route_ids"]

    with pytest.raises(PackInUseError):
        store.delete_pack("测试省", 1)
    # 包必须还在
    assert store.latest_version("测试省") == 1


def test_delete_allowed_after_navigation_stops(store):
    store.build_pack("测试省", 1, search_entries=SEARCH_ENTRIES)
    route = store.register_route("测试省", version=1)
    store.stop_route(route.route_id)
    outcome = store.delete_pack("测试省", 1)
    assert outcome["deleted"] is True
    assert store.list_versions("测试省") == []


def test_active_navigation_keeps_working_when_other_pack_deleted(store):
    store.build_pack("甲省", 1, search_entries=SEARCH_ENTRIES)
    store.build_pack("乙省", 1, search_entries=SEARCH_ENTRIES)
    route = store.register_route("甲省", version=1)
    store.delete_pack("乙省", 1)  # 不涉及导航，应正常删除
    assert route.route_id in ofm_nav_protect(store, region="甲省")["active_route_ids"]
    with pytest.raises(PackInUseError):
        store.delete_pack("甲省", 1)


# --------------------------------------------------------------------------- #
# 修复点 3：更新按旧包清理
# --------------------------------------------------------------------------- #


def test_clean_removes_old_versions_keeping_latest(store):
    store.build_pack("测试省", 1, search_entries=SEARCH_ENTRIES)
    store.build_pack("测试省", 2, search_entries=SEARCH_ENTRIES)
    store.build_pack("测试省", 3, search_entries=SEARCH_ENTRIES)

    result = ofm_old_pack_clean(store, region="测试省")
    assert store.list_versions("测试省") == [3]
    assert sorted(item["version"] for item in result["removed"]) == [1, 2]
    assert result["deferred"] == []
    assert result["kept_versions"]["测试省"] == [3]


def test_clean_defers_old_pack_still_under_navigation(store):
    store.build_pack("测试省", 1, search_entries=SEARCH_ENTRIES)
    store.build_pack("测试省", 2, search_entries=SEARCH_ENTRIES)
    route = store.register_route("测试省", version=1)

    result = store.clean_old_packs("测试省")
    assert store.list_versions("测试省") == [1, 2]  # 旧包被保留
    assert result["removed"] == []
    assert result["deferred"][0]["version"] == 1
    assert route.route_id in result["deferred"][0]["route_ids"]

    # 导航结束后再清理即可回收
    store.stop_route(route.route_id)
    second = store.clean_old_packs("测试省")
    assert store.list_versions("测试省") == [2]
    assert [item["version"] for item in second["removed"]] == [1]


def test_clean_reclaims_garbage_directory_space(store, tmp_path):
    store.build_pack("测试省", 2, search_entries=SEARCH_ENTRIES)
    garbage = store.pack_dir("测试省", 1)
    garbage.mkdir(parents=True)
    (garbage / "half.tile").write_bytes(b"x" * 4096)  # 无 manifest 的残留目录

    before = sum(f.stat().st_size for f in (tmp_path / "ofm").rglob("*") if f.is_file())
    store.clean_old_packs("测试省")
    after = sum(f.stat().st_size for f in (tmp_path / "ofm").rglob("*") if f.is_file())
    assert not garbage.exists()
    assert after < before  # 旧包/残留空间被回收，不再占两倍空间


# --------------------------------------------------------------------------- #
# 修复点 4：搜索按本地优先
# --------------------------------------------------------------------------- #


def test_offline_search_hits_local_index_without_network(store):
    store.build_pack("测试省", 1, search_entries=SEARCH_ENTRIES)
    result = ofm_local_search(store, "杭州", region="测试省", network=NetworkKind.NONE)
    assert result["source"] == "local"
    assert len(result["results"]) == 1
    assert result["results"][0]["point"] == [120.155, 30.274]

    # 别名也应命中
    alias = store.search("hangzhou", NetworkKind.NONE, region="测试省")
    assert alias["results"][0]["name"] == "杭州"


def test_offline_search_miss_returns_structured_failure_not_network_error(store):
    store.build_pack("测试省", 1, search_entries=SEARCH_ENTRIES)
    result = store.search("火星基地", NetworkKind.NONE, region="测试省")
    assert result["source"] == "failed"
    assert result["results"] == []
    assert "离线" in result["message"]


def test_local_hits_win_over_remote_even_when_online(store):
    store.build_pack("测试省", 1, search_entries=SEARCH_ENTRIES)
    called = {"times": 0}

    def remote(_keyword):
        called["times"] += 1
        return [{"name": "远程杭州", "point": [0, 0], "tile": ""}]

    result = store.search("杭州", NetworkKind.WIFI, region="测试省",
                          remote_search=remote)
    assert result["source"] == "local"
    assert called["times"] == 0  # 本地命中不触发远程


def test_remote_only_used_when_local_misses_and_online(store):
    store.build_pack("测试省", 1, search_entries=SEARCH_ENTRIES)
    result = store.search(
        "上海", NetworkKind.WIFI, region="测试省",
        remote_search=lambda _k: [{"name": "上海", "point": [121.473, 31.230],
                                   "tile": "tiles/z10.tile"}],
    )
    assert result["source"] == "remote"
    assert result["results"][0]["name"] == "上海"


# --------------------------------------------------------------------------- #
# 修复点 5：下载按网络策略
# --------------------------------------------------------------------------- #


def test_wifi_only_download_pauses_on_cellular_without_burning_traffic(store):
    store.begin_download("测试省", total_bytes=100 * 1 << 20,
                         network=NetworkKind.WIFI, wifi_only=True)
    progress = store.continue_download("测试省", NetworkKind.WIFI, 40 * 1 << 20)
    assert progress["delta_bytes"] == 40 * 1 << 20

    # 切到移动网络：策略要求暂停，且本次字节数为 0
    paused = store.continue_download("测试省", NetworkKind.CELLULAR, 30 * 1 << 20)
    assert paused["status"] == "paused"
    assert paused["delta_bytes"] == 0
    assert paused["cellular_bytes"] == 0
    assert paused["decision"]["action"] == "pause"

    # 回到 Wi‑Fi 后可续传
    resumed = store.continue_download("测试省", NetworkKind.WIFI, 30 * 1 << 20)
    assert resumed["status"] == "running"
    assert resumed["transferred"] == 70 * 1 << 20


def test_network_policy_decision_matrix():
    assert ofm_network_policy(NetworkKind.NONE)["action"] == "abort"
    assert ofm_network_policy(0)["action"] == "abort"
    assert ofm_network_policy(NetworkKind.WIFI)["action"] == "proceed"
    cellular = ofm_network_policy(NetworkKind.CELLULAR, wifi_only=True)
    assert cellular["action"] == "pause"
    assert cellular["allowed"] is False
    # 显式允许蜂窝的任务可以继续
    assert ofm_network_policy(2, wifi_only=False)["action"] == "proceed"


def test_begin_download_on_cellular_starts_paused(store):
    session = store.begin_download("测试省", total_bytes=1024,
                                   network=NetworkKind.CELLULAR, wifi_only=True)
    assert session["status"] == "paused"
    assert session["transferred"] == 0


# --------------------------------------------------------------------------- #
# 修复点 6：校验按包完整性
# --------------------------------------------------------------------------- #


def test_integrity_detects_missing_tampered_and_unexpected_files(store):
    store.build_pack("测试省", 1, tile_levels=(8, 9),
                     search_entries=SEARCH_ENTRIES)
    pack_dir = store.pack_dir("测试省", 1)

    # 篡改一个瓦片
    tile = pack_dir / "tiles" / "z8.tile"
    tile.write_bytes(b"tampered content")
    # 删除一个瓦片
    (pack_dir / "tiles" / "z9.tile").unlink()
    # 塞一个清单外文件
    (pack_dir / "tiles" / "rogue.tile").write_bytes(b"rogue")

    report = ofm_pack_integrity(store, region="测试省")
    assert report["ok"] is False
    assert "tiles/z9.tile" in report["missing"]
    assert "tiles/z8.tile" in report["mismatched"]
    assert "tiles/rogue.tile" in report["unexpected"]
    assert any("多余文件" in msg for msg in report["errors"])


def test_integrity_passes_for_fresh_pack_and_validate_wrapper(store):
    store.build_pack("测试省", 1, search_entries=SEARCH_ENTRIES)
    report = store.verify_pack("测试省")
    assert report["ok"] is True
    wrapped = validate_offlinemap(store, region="测试省")
    assert wrapped["valid"] is True


def test_integrity_missing_pack_directory_reports_error(store):
    report = store.verify_pack("不存在省", 9)
    assert report["ok"] is False
    assert report["errors"]


# --------------------------------------------------------------------------- #
# 生命周期 / 工程质量入口
# --------------------------------------------------------------------------- #


def test_render_returns_tile_bytes_by_index(store):
    store.build_pack("测试省", 1, tile_levels=(8, 10),
                     search_entries=SEARCH_ENTRIES)
    rendered = render_offlinemap(store, region="测试省", zoom=10)
    assert rendered["zoom"] == 10
    assert bytes.fromhex(rendered["payload"]).startswith(b"tile|")
    with pytest.raises(PackNotFoundError):
        render_offlinemap(store, region="测试省", zoom=99)


def test_metrics_reflect_packs_navigation_and_sizes(store):
    store.build_pack("测试省", 1, search_entries=SEARCH_ENTRIES)
    store.register_route("测试省", version=1)
    metrics = metrics_offlinemap(store)
    assert metrics["pack_count"] == 1
    assert metrics["total_bytes"] > 0
    assert metrics["status_count"]["ready"] == 1
    assert metrics["active_navigations"] == 1


def test_audit_log_records_lifecycle_actions(store):
    store.build_pack("测试省", 1, search_entries=SEARCH_ENTRIES)
    store.verify_pack("测试省")
    entries = audit_offlinemap(store)
    actions = [entry["action"] for entry in entries]
    assert "build" in actions
    assert "verify" in actions
    limited = audit_offlinemap(store, limit=1)
    assert len(limited) == 1


def test_fallback_prefers_local_pack_then_suggests_other_region(store):
    store.build_pack("甲省", 1, search_entries=SEARCH_ENTRIES)
    local = fallback_offlinemap(store, "甲省", network=NetworkKind.NONE)
    assert local["strategy"] == "local_pack"
    assert local["degraded"] is False

    missing = store.fallback_plan("乙省", NetworkKind.NONE)
    assert missing["degraded"] is True
    assert missing["suggested_region"] == "甲省"


def test_deterministic_build_produces_identical_checksums(store):
    result = determinism_offlinemap(
        store, region="确定性省", version=1,
        tile_levels=(8, 9), search_entries=SEARCH_ENTRIES,
    )
    assert result["deterministic"] is True
    assert result["first_checksum"] == result["second_checksum"]


def test_replay_rebuilds_lifecycle_in_isolated_store(tmp_path):
    source = MapStore(tmp_path / "source", seed=False)
    source.build_pack("回放省", 1, tile_levels=(8, 9),
                      search_entries=SEARCH_ENTRIES)
    events = source.audit_log()
    build_events = [e for e in events if e["action"] == "build"]

    replay_store = MapStore(tmp_path / "replay", seed=False)
    outcomes = replay_store.replay(build_events)
    assert all(item["ok"] for item in outcomes)
    assert replay_store.verify_pack("回放省", 1)["ok"] is True

    # 无事件参数的入口自带演示流程并返回逐条结果
    demo = replay_offlinemap()
    assert len(demo) == 6
    assert all("ok" in item for item in demo)


def test_replay_keeps_going_after_one_bad_event(store):
    outcomes = store.replay([
        {"event_id": "ok", "action": "verify",
         "payload": {"region": "不存在省", "version": 1}},
        {"event_id": "bad", "action": "unknown-action", "payload": {}},
        {"event_id": "build", "action": "build",
         "payload": {"region": "新省", "version": 1, "tile_levels": [8]}},
    ])
    # 包目录不存在时 verify 返回结构化失败报告（不抛异常）
    assert outcomes[0]["ok"] is True
    assert outcomes[0]["result"]["ok"] is False
    assert outcomes[1]["ok"] is False
    assert outcomes[2]["ok"] is True
    assert store.latest_version("新省") == 1


def test_public_build_and_load_entrypoints(store):
    manifest = build_offlinemap(store, region="入口省", version=2,
                                tile_levels=(8, 9),
                                search_entries=SEARCH_ENTRIES)
    assert manifest["region"] == "入口省"
    assert manifest["version"] == 2
    loaded = load_offlinemap(store, region="入口省")
    assert loaded["version"] == 2
    assert len(loaded["tiles"]) == 2
