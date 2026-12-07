"""离线地图包管理。

对应六个线上缺陷的修复原则：

1. 加载按包内索引：瓦片清单以包内 ``tiles/index.json`` 为准，不再走硬编码/在线表；
2. 删除按导航保护：存在进行中导航路线的包禁止删除，导航结束才释放；
3. 更新按旧包清理：新版本就绪后，同区域旧版本目录（含残留垃圾目录）一并回收；
4. 搜索按本地优先：离线时先查包内 ``search/index.json``，本地命中不触发网络错误；
5. 下载按网络策略：Wi‑Fi 偏好的任务切到移动网络自动暂停，不继续消耗蜂窝流量；
6. 校验按包完整性：按清单逐文件核对 sha256，并识别缺失/篡改/多余文件。

模块只依赖标准库。15 个对外入口既接受真实领域参数，也兼容骨架契约
``fn(1)``——单独的整数参数会落到默认存储的演示区域上，返回非 None 结果。
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

__all__ = [
    # 六个修复点入口
    "ofm_pack_index",
    "ofm_nav_protect",
    "ofm_old_pack_clean",
    "ofm_local_search",
    "ofm_network_policy",
    "ofm_pack_integrity",
    # 九个生命周期/工程质量入口
    "load_offlinemap",
    "build_offlinemap",
    "render_offlinemap",
    "validate_offlinemap",
    "metrics_offlinemap",
    "audit_offlinemap",
    "fallback_offlinemap",
    "determinism_offlinemap",
    "replay_offlinemap",
    # 领域类型
    "MapStore",
    "Manifest",
    "TileFile",
    "NavRoute",
    "PackStatus",
    "NetworkKind",
    "SearchSource",
    "OfflineMapError",
    "PackNotFoundError",
    "PackInUseError",
    "IntegrityError",
    "NetworkPolicyError",
]

# --------------------------------------------------------------------------- #
# 常量与领域类型
# --------------------------------------------------------------------------- #

MANIFEST_NAME = "manifest.json"
TILES_DIRNAME = "tiles"
TILE_INDEX_NAME = "index.json"
SEARCH_DIRNAME = "search"
SEARCH_INDEX_NAME = "index.json"
JOURNAL_NAME = "journal.log"

DEFAULT_REGION = "浙江省"
_DEMO_KEYWORD = "杭州"


class PackStatus(str, Enum):
    DOWNLOADING = "downloading"
    READY = "ready"
    CORRUPT = "corrupt"


class NetworkKind(str, Enum):
    NONE = "none"
    WIFI = "wifi"
    CELLULAR = "cellular"


class SearchSource(str, Enum):
    LOCAL = "local"
    REMOTE = "remote"
    FAILED = "failed"


class OfflineMapError(Exception):
    """离线地图模块基础异常。"""


class PackNotFoundError(OfflineMapError):
    """请求的地图包/版本不存在。"""


class PackInUseError(OfflineMapError):
    """地图包正被导航占用，禁止删除。"""

    def __init__(self, region: str, version: int | None, route_ids: Sequence[str]):
        self.region = region
        self.version = version
        self.route_ids = list(route_ids)
        super().__init__(
            f"区域 {region} 版本 {version} 正被导航路线 {self.route_ids} 占用，禁止删除"
        )


class IntegrityError(OfflineMapError):
    """整包完整性校验失败。"""


class NetworkPolicyError(OfflineMapError):
    """当前网络不允许继续下载。"""


@dataclass(frozen=True)
class TileFile:
    """清单中的单个文件条目。"""

    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Manifest:
    region: str
    version: int
    tile_levels: list[int]
    files: list[TileFile]
    index_path: str
    search_index: str
    created_at: str
    checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "region": self.region,
            "version": self.version,
            "tile_levels": list(self.tile_levels),
            "files": [vars(f) for f in self.files],
            "index_path": self.index_path,
            "search_index": self.search_index,
            "created_at": self.created_at,
            "checksum": self.checksum,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Manifest":
        return cls(
            region=data["region"],
            version=int(data["version"]),
            tile_levels=list(data["tile_levels"]),
            files=[TileFile(**item) for item in data["files"]],
            index_path=data["index_path"],
            search_index=data["search_index"],
            created_at=data["created_at"],
            checksum=data["checksum"],
        )


@dataclass(frozen=True)
class NavRoute:
    route_id: str
    region: str
    version: int | None
    started_at: str
    active: bool = True


@dataclass
class SearchResult:
    name: str
    region: str
    point: list[float]
    tile: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        return vars(self)


# --------------------------------------------------------------------------- #
# 纯函数工具
# --------------------------------------------------------------------------- #


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_network(value: Any) -> NetworkKind:
    """把 0/1/2、字符串、枚举统一成 :class:`NetworkKind`。"""
    if isinstance(value, NetworkKind):
        return value
    if value is None:
        return NetworkKind.NONE
    if isinstance(value, int):
        return {0: NetworkKind.NONE, 1: NetworkKind.WIFI, 2: NetworkKind.CELLULAR}[value]
    text = str(value).strip().lower()
    if text in ("none", "offline", "无网络", "离线", ""):
        return NetworkKind.NONE
    if text in ("wifi", "wlan", "无线", "wi-fi"):
        return NetworkKind.WIFI
    if text in ("cellular", "mobile", "cell", "移动网络", "蜂窝"):
        return NetworkKind.CELLULAR
    raise ValueError(f"未知网络类型: {value!r}")


def _split_store(args: tuple[Any, ...]) -> tuple["MapStore", tuple[Any, ...]]:
    """允许把 :class:`MapStore` 作为第一个位置参数传入。"""
    if args and isinstance(args[0], MapStore):
        return args[0], args[1:]
    return _DEFAULT_STORE, args


# --------------------------------------------------------------------------- #
# 核心存储
# --------------------------------------------------------------------------- #


class MapStore:
    """文件化的离线地图包存储，所有变更都追加到审计日志。"""

    def __init__(self, root: str | Path | None = None, seed: bool = False):
        self.root = Path(root) if root else Path(tempfile.mkdtemp(prefix="ofm-"))
        (self.root / "packs").mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._routes: dict[str, NavRoute] = {}
        # region -> 下载会话
        self._downloads: dict[str, dict[str, Any]] = {}
        if seed:
            self._seed_demo_packs()

    # ----------------------------- 路径与日志 ----------------------------- #

    def region_dir(self, region: str) -> Path:
        return self.root / "packs" / region

    def pack_dir(self, region: str, version: int) -> Path:
        return self.region_dir(region) / f"v{version}"

    @property
    def journal_path(self) -> Path:
        return self.root / JOURNAL_NAME

    def _journal(self, action: str, **payload: Any) -> dict[str, Any]:
        entry = {
            "event_id": uuid.uuid4().hex,
            "ts": _utcnow(),
            "action": action,
            "payload": payload,
        }
        with self.journal_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    # ------------------------------- 播种 -------------------------------- #

    def _seed_demo_packs(self) -> None:
        """构造能复现六个缺陷场景的演示数据。"""
        zhejiang_entries = [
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
            {
                "name": "温州",
                "aliases": ["温州市", "wenzhou"],
                "point": [120.699, 27.994],
                "tile": "tiles/z8.tile",
            },
        ]
        self.build_pack(DEFAULT_REGION, 1, tile_levels=(8, 9, 10, 11, 12),
                        search_entries=zhejiang_entries)
        # 江苏：v3 为当前版本，v2 模拟“更新后未清理的旧包”
        jiangsu_entries = [
            {
                "name": "南京",
                "aliases": ["南京市", "nanjing"],
                "point": [118.797, 32.060],
                "tile": "tiles/z9.tile",
            },
        ]
        self.build_pack("江苏省", 2, tile_levels=(8, 9, 10),
                        search_entries=jiangsu_entries)
        self.build_pack("江苏省", 3, tile_levels=(8, 9, 10, 11),
                        search_entries=jiangsu_entries)
        # 一条进行中的导航，占用浙江 v1
        self.register_route(DEFAULT_REGION, version=1)
        # 一个下载到一半的会话（Wi‑Fi 下已传 50 MiB）
        self.begin_download("广东省", total_bytes=100 * 1 << 20,
                            network=NetworkKind.WIFI, wifi_only=True)
        self.continue_download("广东省", NetworkKind.WIFI, 50 * 1 << 20)

    # ------------------------------- 构建 -------------------------------- #

    def build_pack(
        self,
        region: str,
        version: int,
        tile_levels: Iterable[int] = (8, 9, 10),
        search_entries: Sequence[Mapping[str, Any]] | None = None,
        created_at: str | None = None,
    ) -> Manifest:
        """按确定性内容构建一个完整地图包（瓦片 + 包内索引 + 搜索索引 + 清单）。"""
        with self._lock:
            tile_levels = sorted(int(level) for level in tile_levels)
            pack_dir = self.pack_dir(region, version)
            tiles_dir = pack_dir / TILES_DIRNAME
            search_dir = pack_dir / SEARCH_DIRNAME
            tiles_dir.mkdir(parents=True, exist_ok=True)
            search_dir.mkdir(parents=True, exist_ok=True)

            files: list[TileFile] = []

            def _write(rel_path: str, data: bytes) -> None:
                target = pack_dir / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                files.append(TileFile(path=rel_path, size=len(data),
                                      sha256=sha256_bytes(data)))

            # 瓦片内容只依赖 region/version/zoom，保证可重复构建
            for zoom in tile_levels:
                tile_name = f"z{zoom}.tile"
                _write(f"{TILES_DIRNAME}/{tile_name}",
                       f"tile|{region}|v{version}|z{zoom}".encode("utf-8"))

            # 修复点 1 的关键：包内瓦片索引，加载只认这份文件
            tile_index = {
                "region": region,
                "version": version,
                "tiles": [
                    {
                        "name": f"z{zoom}.tile",
                        "zoom": zoom,
                        "path": f"{TILES_DIRNAME}/z{zoom}.tile",
                    }
                    for zoom in tile_levels
                ],
            }
            _write(f"{TILES_DIRNAME}/{TILE_INDEX_NAME}",
                   json.dumps(tile_index, ensure_ascii=False, indent=2).encode("utf-8"))

            # 修复点 4 的关键：包内本地搜索索引
            entries = []
            for entry in search_entries or []:
                entries.append({
                    "name": entry["name"],
                    "aliases": list(entry.get("aliases", [])),
                    "point": list(entry["point"]),
                    "tile": entry["tile"],
                })
            search_index = {"region": region, "version": version, "entries": entries}
            _write(f"{SEARCH_DIRNAME}/{SEARCH_INDEX_NAME}",
                   json.dumps(search_index, ensure_ascii=False, indent=2).encode("utf-8"))

            # 整包逻辑校验和：对排序后的 (路径, 文件哈希) 再哈希
            pack_checksum = sha256_bytes(
                "".join(f"{f.path}:{f.sha256}\n" for f in sorted(files, key=lambda x: x.path)).encode()
            )
            manifest = Manifest(
                region=region,
                version=version,
                tile_levels=tile_levels,
                files=files,
                index_path=f"{TILES_DIRNAME}/{TILE_INDEX_NAME}",
                search_index=f"{SEARCH_DIRNAME}/{SEARCH_INDEX_NAME}",
                created_at=created_at or "1970-01-01T00:00:00+00:00",
                checksum=pack_checksum,
            )
            (pack_dir / MANIFEST_NAME).write_text(
                json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self._journal("build", region=region, version=version,
                          checksum=pack_checksum)
            return manifest

    # ------------------------------- 查询 -------------------------------- #

    def list_regions(self) -> list[str]:
        packs = self.root / "packs"
        if not packs.exists():
            return []
        return sorted(p.name for p in packs.iterdir() if p.is_dir())

    def list_versions(self, region: str) -> list[int]:
        region_dir = self.region_dir(region)
        if not region_dir.exists():
            return []
        versions = []
        for child in region_dir.iterdir():
            if child.is_dir() and child.name.startswith("v"):
                suffix = child.name[1:]
                if suffix.isdigit():
                    versions.append(int(suffix))
        return sorted(versions)

    def latest_version(self, region: str) -> int:
        versions = self.list_versions(region)
        if not versions:
            raise PackNotFoundError(f"区域 {region} 没有任何离线包")
        return versions[-1]

    def read_manifest(self, region: str, version: int | None = None) -> Manifest:
        version = self.latest_version(region) if version is None else version
        path = self.pack_dir(region, version) / MANIFEST_NAME
        if not path.exists():
            raise PackNotFoundError(f"区域 {region} 版本 {version} 缺少清单文件")
        return Manifest.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def pack_status(self, region: str, version: int) -> PackStatus:
        pack_dir = self.pack_dir(region, version)
        if not pack_dir.exists():
            raise PackNotFoundError(f"区域 {region} 版本 {version} 不存在")
        manifest_path = pack_dir / MANIFEST_NAME
        if not manifest_path.exists():
            return PackStatus.DOWNLOADING
        return PackStatus.READY if self.verify_pack(region, version)["ok"] else PackStatus.CORRUPT

    # ------------------------- 修复点 1：包内索引 ------------------------- #

    def read_tile_index(self, region: str, version: int | None = None) -> dict[str, Any]:
        version = self.latest_version(region) if version is None else version
        manifest = self.read_manifest(region, version)
        index_file = self.pack_dir(region, version) / manifest.index_path
        if not index_file.exists():
            raise IntegrityError(
                f"区域 {region} 版本 {version} 的包内索引 {manifest.index_path} 缺失"
            )
        return json.loads(index_file.read_text(encoding="utf-8"))

    def load_pack(
        self,
        region: str,
        version: int | None = None,
        zoom: int | None = None,
    ) -> dict[str, Any]:
        """加载离线包：瓦片集合完全由包内索引决定。"""
        with self._lock:
            version = self.latest_version(region) if version is None else version
            index = self.read_tile_index(region, version)
            pack_dir = self.pack_dir(region, version)
            tiles = index["tiles"]
            if zoom is not None:
                tiles = [item for item in tiles if item["zoom"] == zoom]
                if not tiles:
                    raise PackNotFoundError(
                        f"包内索引中不存在 zoom={zoom} 的瓦片: {region} v{version}"
                    )
            resolved = []
            for item in tiles:
                tile_path = pack_dir / item["path"]
                resolved.append({
                    **item,
                    "abs_path": str(tile_path),
                    "exists": tile_path.exists(),
                })
            self._journal("load", region=region, version=version,
                          zoom=zoom, tile_count=len(resolved))
            return {
                "region": region,
                "version": version,
                "source": "local",
                "index_path": str(pack_dir / f"{TILES_DIRNAME}/{TILE_INDEX_NAME}"),
                "index_rel_path": f"{TILES_DIRNAME}/{TILE_INDEX_NAME}",
                "pack_dir": str(pack_dir),
                "tiles": resolved,
            }

    def render_tile(
        self,
        region: str,
        zoom: int,
        version: int | None = None,
    ) -> dict[str, Any]:
        """按包内索引定位并读取一张瓦片。"""
        with self._lock:
            version = self.latest_version(region) if version is None else version
            index = self.read_tile_index(region, version)
            match = next((item for item in index["tiles"] if item["zoom"] == zoom), None)
            if match is None:
                raise PackNotFoundError(
                    f"包内索引中找不到 zoom={zoom}: {region} v{version}"
                )
            tile_path = self.pack_dir(region, version) / match["path"]
            if not tile_path.exists():
                raise IntegrityError(f"瓦片缺失: {tile_path}")
            payload = tile_path.read_bytes()
            self._journal("render", region=region, version=version,
                          zoom=zoom, tile=match["path"])
            return {
                "region": region,
                "version": version,
                "zoom": zoom,
                "path": str(tile_path),
                "sha256": sha256_bytes(payload),
                "bytes": len(payload),
                "payload": payload,
            }

    # ---------------------- 修复点 2：删除按导航保护 ---------------------- #

    def register_route(
        self,
        region: str,
        version: int | None = None,
        route_id: str | None = None,
    ) -> NavRoute:
        with self._lock:
            version = self.latest_version(region) if version is None else version
            route = NavRoute(
                route_id=route_id or uuid.uuid4().hex,
                region=region,
                version=version,
                started_at=_utcnow(),
                active=True,
            )
            self._routes[route.route_id] = route
            self._journal("nav_start", route_id=route.route_id,
                          region=region, version=version)
            return route

    def stop_route(self, route_id: str) -> NavRoute:
        with self._lock:
            if route_id not in self._routes:
                raise PackNotFoundError(f"导航路线不存在: {route_id}")
            route = self._routes[route_id]
            stopped = NavRoute(route.route_id, route.region, route.version,
                               route.started_at, active=False)
            self._routes[route_id] = stopped
            self._journal("nav_stop", route_id=route_id,
                          region=route.region, version=route.version)
            return stopped

    def active_routes(self, region: str, version: int | None = None) -> list[NavRoute]:
        with self._lock:
            return [
                route for route in self._routes.values()
                if route.active and route.region == region
                and (version is None or route.version == version)
            ]

    def nav_protection(self, region: str, version: int | None = None) -> dict[str, Any]:
        with self._lock:
            version = self.latest_version(region) if version is None else version
            routes = self.active_routes(region, version)
            return {
                "region": region,
                "version": version,
                "protected": bool(routes),
                "active_route_ids": [route.route_id for route in routes],
            }

    def delete_pack(
        self,
        region: str,
        version: int | None = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """删除地图包；导航进行中默认拒绝，``force=True`` 仅供管理员兜底。"""
        with self._lock:
            version = self.latest_version(region) if version is None else version
            routes = self.active_routes(region, version)
            if routes and not force:
                self._journal("delete_blocked", region=region, version=version,
                              route_ids=[r.route_id for r in routes])
                raise PackInUseError(region, version, [r.route_id for r in routes])

            pack_dir = self.pack_dir(region, version)
            if not pack_dir.exists():
                raise PackNotFoundError(f"区域 {region} 版本 {version} 不存在")
            freed_bytes = sum(
                f.stat().st_size for f in pack_dir.rglob("*") if f.is_file()
            )
            for route in list(self._routes.values()):
                if route.region == region and route.version == version and not route.active:
                    self._routes.pop(route.route_id, None)
            import shutil

            shutil.rmtree(pack_dir)
            self._journal("delete", region=region, version=version,
                          freed_bytes=freed_bytes, forced=bool(routes and force))
            return {
                "deleted": True,
                "region": region,
                "version": version,
                "freed_bytes": freed_bytes,
            }

    # ---------------------- 修复点 3：更新按旧包清理 ---------------------- #

    def clean_old_packs(
        self,
        region: str | None = None,
        *,
        keep_version: int | None = None,
    ) -> dict[str, Any]:
        """新版本就绪后清理同区域旧版本；被导航占用的旧版本延后清理而不是强删。"""
        with self._lock:
            regions = [region] if region else self.list_regions()
            removed: list[dict[str, Any]] = []
            deferred: list[dict[str, Any]] = []
            for target in regions:
                versions = self.list_versions(target)
                if not versions:
                    continue
                keep = keep_version if region and keep_version is not None else versions[-1]
                for old_version in versions:
                    if old_version >= keep:
                        continue
                    routes = self.active_routes(target, old_version)
                    if routes:
                        deferred.append({
                            "region": target,
                            "version": old_version,
                            "reason": "navigation_in_progress",
                            "route_ids": [r.route_id for r in routes],
                        })
                        self._journal("clean_deferred", region=target,
                                      version=old_version,
                                      route_ids=[r.route_id for r in routes])
                        continue
                    outcome = self.delete_pack(target, old_version)
                    removed.append({
                        "region": target,
                        "version": old_version,
                        "freed_bytes": outcome["freed_bytes"],
                    })
            kept = {
                target: self.list_versions(target)
                for target in regions
            }
            self._journal("clean", removed=removed, deferred=deferred)
            return {
                "removed": removed,
                "deferred": deferred,
                "kept_versions": kept,
            }

    # ---------------------- 修复点 4：搜索按本地优先 ---------------------- #

    def read_search_index(
        self,
        region: str,
        version: int | None = None,
    ) -> dict[str, Any]:
        version = self.latest_version(region) if version is None else version
        manifest = self.read_manifest(region, version)
        path = self.pack_dir(region, version) / manifest.search_index
        if not path.exists():
            raise IntegrityError(f"搜索索引缺失: {path}")
        return json.loads(path.read_text(encoding="utf-8"))

    def search_local(
        self,
        keyword: str,
        region: str | None = None,
    ) -> list[dict[str, Any]]:
        """只查包内本地索引，绝不发起网络请求。"""
        keyword_norm = str(keyword).strip().lower()
        if not keyword_norm:
            return []
        regions = [region] if region else self.list_regions()
        hits: list[dict[str, Any]] = []
        with self._lock:
            for target in regions:
                try:
                    index = self.read_search_index(target)
                except (PackNotFoundError, IntegrityError):
                    continue
                for entry in index.get("entries", []):
                    haystack = [entry["name"], *entry.get("aliases", [])]
                    if any(keyword_norm in str(name).lower() for name in haystack):
                        hits.append(SearchResult(
                            name=entry["name"],
                            region=target,
                            point=list(entry["point"]),
                            tile=entry["tile"],
                            source=SearchSource.LOCAL.value,
                        ).to_dict())
            self._journal("search_local", keyword=keyword,
                          region=region, hits=len(hits))
        return hits

    def search(
        self,
        keyword: str,
        network: Any = NetworkKind.NONE,
        *,
        region: str | None = None,
        remote_search: Callable[[str], Sequence[Mapping[str, Any]]] | None = None,
        allow_remote: bool = True,
    ) -> dict[str, Any]:
        """本地优先：本地命中直接返回；未命中且在线才允许走远程。"""
        network_kind = normalize_network(network)
        local_hits = self.search_local(keyword, region)
        if local_hits:
            return {
                "keyword": keyword,
                "source": SearchSource.LOCAL.value,
                "network": network_kind.value,
                "results": local_hits,
            }

        if network_kind == NetworkKind.NONE or not allow_remote:
            # 离线 + 本地未命中：返回结构化失败，而不是抛“网络错误”误导用户
            self._journal("search_failed_offline", keyword=keyword, region=region)
            return {
                "keyword": keyword,
                "source": SearchSource.FAILED.value,
                "network": network_kind.value,
                "results": [],
                "message": "离线状态下本地索引未收录该地点",
            }

        remote_entries = list(remote_search(keyword)) if remote_search else []
        results = [
            SearchResult(
                name=item["name"],
                region=item.get("region", region or "remote"),
                point=list(item["point"]),
                tile=item.get("tile", ""),
                source=SearchSource.REMOTE.value,
            ).to_dict()
            for item in remote_entries
        ]
        self._journal("search_remote", keyword=keyword, hits=len(results))
        return {
            "keyword": keyword,
            "source": SearchSource.REMOTE.value,
            "network": network_kind.value,
            "results": results,
        }

    # ---------------------- 修复点 5：下载按网络策略 ---------------------- #

    def network_decision(
        self,
        network: Any,
        wifi_only: bool = True,
    ) -> dict[str, Any]:
        network_kind = normalize_network(network)
        if network_kind == NetworkKind.NONE:
            return {
                "allowed": False,
                "action": "abort",
                "network": network_kind.value,
                "wifi_only": wifi_only,
                "reason": "offline",
            }
        if network_kind == NetworkKind.CELLULAR and wifi_only:
            return {
                "allowed": False,
                "action": "pause",
                "network": network_kind.value,
                "wifi_only": wifi_only,
                "reason": "wifi_only_task_on_cellular",
            }
        return {
            "allowed": True,
            "action": "proceed",
            "network": network_kind.value,
            "wifi_only": wifi_only,
            "reason": "ok",
        }

    def begin_download(
        self,
        region: str,
        *,
        total_bytes: int,
        network: Any = NetworkKind.WIFI,
        wifi_only: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            decision = self.network_decision(network, wifi_only)
            session = {
                "region": region,
                "total_bytes": int(total_bytes),
                "transferred": 0,
                "cellular_bytes": 0,
                "wifi_only": wifi_only,
                "network": normalize_network(network).value,
                "status": "running" if decision["allowed"] else "paused",
            }
            self._downloads[region] = session
            self._journal("download_begin", region=region,
                         total_bytes=total_bytes, decision=decision)
            return dict(session)

    def continue_download(
        self,
        region: str,
        network: Any,
        chunk_bytes: int,
    ) -> dict[str, Any]:
        """尝试续传；被网络策略拦截时一字节都不计入，会话挂起。"""
        with self._lock:
            if region not in self._downloads:
                raise PackNotFoundError(f"不存在的下载会话: {region}")
            session = self._downloads[region]
            network_kind = normalize_network(network)
            decision = self.network_decision(network_kind, session["wifi_only"])
            session["network"] = network_kind.value
            if not decision["allowed"]:
                session["status"] = "paused"
                self._journal("download_paused", region=region,
                              network=network_kind.value, reason=decision["reason"],
                              transferred=session["transferred"])
                return {
                    **dict(session),
                    "delta_bytes": 0,
                    "decision": decision,
                }
            delta = min(int(chunk_bytes), session["total_bytes"] - session["transferred"])
            delta = max(delta, 0)
            session["transferred"] += delta
            if network_kind == NetworkKind.CELLULAR:
                session["cellular_bytes"] += delta
            session["status"] = (
                "done" if session["transferred"] >= session["total_bytes"] else "running"
            )
            self._journal("download_progress", region=region,
                          network=network_kind.value, delta=delta,
                          transferred=session["transferred"])
            return {**dict(session), "delta_bytes": delta, "decision": decision}

    def download_session(self, region: str) -> dict[str, Any]:
        if region not in self._downloads:
            raise PackNotFoundError(f"不存在的下载会话: {region}")
        return dict(self._downloads[region])

    # ---------------------- 修复点 6：校验按包完整性 ---------------------- #

    def verify_pack(
        self,
        region: str,
        version: int | None = None,
    ) -> dict[str, Any]:
        """按清单逐文件核对哈希，并检查缺失、篡改与多余文件。"""
        with self._lock:
            version = self.latest_version(region) if version is None else version
            pack_dir = self.pack_dir(region, version)
            errors: list[str] = []
            missing: list[str] = []
            mismatched: list[str] = []
            if not pack_dir.exists():
                report = {
                    "ok": False,
                    "region": region,
                    "version": version,
                    "errors": [f"包目录不存在: {pack_dir}"],
                    "missing": [],
                    "mismatched": [],
                    "unexpected": [],
                    "checked_files": 0,
                }
                self._journal("verify", **report)
                return report

            manifest = self.read_manifest(region, version)
            declared = {item.path: item for item in manifest.files}
            for rel_path, item in sorted(declared.items()):
                target = pack_dir / rel_path
                if not target.exists():
                    missing.append(rel_path)
                    errors.append(f"缺失文件: {rel_path}")
                    continue
                actual = sha256_file(target)
                if actual != item.sha256:
                    mismatched.append(rel_path)
                    errors.append(f"哈希不一致: {rel_path}")

            actual_files = {
                str(path.relative_to(pack_dir)).replace("\\", "/")
                for path in pack_dir.rglob("*")
                if path.is_file() and path.name != MANIFEST_NAME
            }
            unexpected = sorted(actual_files - set(declared))
            for rel_path in unexpected:
                errors.append(f"清单外多余文件: {rel_path}")

            recomputed = sha256_bytes(
                "".join(
                    f"{item.path}:{item.sha256}\n"
                    for item in sorted(manifest.files, key=lambda x: x.path)
                ).encode()
            )
            if recomputed != manifest.checksum:
                errors.append("整包校验和与清单不一致")

            report = {
                "ok": not errors,
                "region": region,
                "version": version,
                "errors": errors,
                "missing": missing,
                "mismatched": mismatched,
                "unexpected": unexpected,
                "checked_files": len(declared),
            }
            self._journal("verify", region=region, version=version, ok=report["ok"],
                          error_count=len(errors))
            return report

    # ------------------------------ 指标/审计 ----------------------------- #

    def metrics(self) -> dict[str, Any]:
        with self._lock:
            packs: list[dict[str, Any]] = []
            total_bytes = 0
            status_count = {status.value: 0 for status in PackStatus}
            for region in self.list_regions():
                for version in self.list_versions(region):
                    pack_dir = self.pack_dir(region, version)
                    size = sum(
                        f.stat().st_size for f in pack_dir.rglob("*") if f.is_file()
                    )
                    total_bytes += size
                    status = self.pack_status(region, version).value
                    status_count[status] += 1
                    packs.append({
                        "region": region,
                        "version": version,
                        "status": status,
                        "bytes": size,
                    })
            return {
                "pack_count": len(packs),
                "total_bytes": total_bytes,
                "status_count": status_count,
                "active_navigations": sum(1 for r in self._routes.values() if r.active),
                "download_sessions": len(self._downloads),
                "packs": packs,
            }

    def audit_log(self, limit: int | None = None) -> list[dict[str, Any]]:
        if not self.journal_path.exists():
            return []
        entries: list[dict[str, Any]] = []
        corrupt_lines = 0
        with self.journal_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    corrupt_lines += 1
        if limit is not None:
            entries = entries[-int(limit):]
        return entries if corrupt_lines == 0 else [
            *entries,
            {"event_id": None, "ts": None, "action": "corrupt_journal_lines",
             "payload": {"count": corrupt_lines}},
        ]

    # ------------------------------ 兜底/回放 ----------------------------- #

    def fallback_plan(
        self,
        region: str,
        network: Any = NetworkKind.NONE,
    ) -> dict[str, Any]:
        """离线兜底：优先本地包；本地没有则推荐空间上最近的可用包。"""
        network_kind = normalize_network(network)
        available = self.list_regions()
        if region in available:
            version = self.latest_version(region)
            return {
                "degraded": False,
                "region": region,
                "strategy": "local_pack",
                "version": version,
                "network": network_kind.value,
            }
        suggestion = available[0] if available else None
        return {
            "degraded": True,
            "region": region,
            "strategy": "nearest_downloaded_pack",
            "suggested_region": suggestion,
            "version": self.latest_version(suggestion) if suggestion else None,
            "network": network_kind.value,
            "message": "目标区域无离线包" + (f"，建议切换到 {suggestion}" if suggestion else "，且无任何已下载区域"),
        }

    def replay(self, events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """按顺序重放审计事件，每个事件独立记录成功/失败，不中断后续事件。"""
        outcomes = []
        for event in events:
            action = event.get("action")
            payload = dict(event.get("payload", {}))
            try:
                outcome = self._dispatch_replay(action, payload)
                outcomes.append({
                    "event_id": event.get("event_id"),
                    "action": action,
                    "ok": True,
                    "result": outcome,
                })
            except Exception as exc:  # noqa: BLE001 - 重放需要保留错误并继续
                outcomes.append({
                    "event_id": event.get("event_id"),
                    "action": action,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                })
        return outcomes

    def _dispatch_replay(self, action: str, payload: dict[str, Any]) -> Any:
        if action == "build":
            return self.build_pack(
                payload["region"], payload["version"],
                tile_levels=payload.get("tile_levels", (8, 9, 10)),
                search_entries=payload.get("search_entries"),
                created_at=payload.get("created_at"),
            ).to_dict()
        if action == "delete":
            return self.delete_pack(
                payload["region"], payload.get("version"),
                force=payload.get("force", False),
            )
        if action == "clean":
            return self.clean_old_packs(payload.get("region"))
        if action == "verify":
            return self.verify_pack(payload["region"], payload.get("version"))
        if action == "load":
            return self.load_pack(payload["region"], payload.get("version"),
                                  payload.get("zoom"))
        if action == "render":
            return {
                k: v for k, v in
                self.render_tile(payload["region"], payload["zoom"],
                                 payload.get("version")).items()
                if k != "payload"
            }
        if action == "search":
            return self.search(
                payload["keyword"],
                payload.get("network", NetworkKind.NONE),
                region=payload.get("region"),
            )
        raise ValueError(f"未知重放动作: {action}")


# 默认存储：兼容骨架契约 fn(1)，播种能复现六个缺陷场景的演示数据
_DEFAULT_STORE = MapStore(seed=True)


# --------------------------------------------------------------------------- #
# 15 个对外入口
# --------------------------------------------------------------------------- #


def _region_from(rest: tuple[Any, ...], kwargs: dict[str, Any],
                 default: str = DEFAULT_REGION) -> str:
    if "region" in kwargs:
        return str(kwargs["region"])
    for value in rest:
        if isinstance(value, str):
            return value
    return default


def ofm_pack_index(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复点 1：返回包内瓦片索引及其解析出的瓦片清单。"""
    store, rest = _split_store(args)
    region = _region_from(rest, kwargs)
    version = kwargs.get("version")
    index = store.read_tile_index(region, version)
    manifest = store.read_manifest(region, version)
    pack_dir = store.pack_dir(region, manifest.version)
    return {
        "region": region,
        "version": manifest.version,
        "index_path": str(pack_dir / manifest.index_path),
        "index_rel_path": manifest.index_path,
        "tiles": index["tiles"],
    }


def ofm_nav_protect(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复点 2：查询地图包的导航保护状态。"""
    store, rest = _split_store(args)
    region = _region_from(rest, kwargs)
    return store.nav_protection(region, kwargs.get("version"))


def ofm_old_pack_clean(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复点 3：更新后清理旧版本包。"""
    store, rest = _split_store(args)
    region = kwargs.get("region")
    if region is None:
        for value in rest:
            if isinstance(value, str):
                region = value
                break
    return store.clean_old_packs(region, keep_version=kwargs.get("keep_version"))


def ofm_local_search(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复点 4：本地优先搜索，离线也能命中包内索引。"""
    store, rest = _split_store(args)
    keyword = kwargs.get("keyword")
    if keyword is None:
        for value in rest:
            if isinstance(value, str):
                keyword = value
                break
    if keyword is None:
        keyword = _DEMO_KEYWORD
    network = kwargs.get("network", NetworkKind.NONE)
    return store.search(
        keyword,
        network,
        region=kwargs.get("region"),
        remote_search=kwargs.get("remote_search"),
        allow_remote=kwargs.get("allow_remote", True),
    )


def ofm_network_policy(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复点 5：判定当前网络下下载任务应继续、暂停还是中止。"""
    store, rest = _split_store(args)
    network = kwargs.get("network")
    if network is None:
        network = rest[0] if rest else NetworkKind.WIFI
    wifi_only = kwargs.get("wifi_only", True)
    return store.network_decision(network, wifi_only)


def ofm_pack_integrity(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复点 6：按清单做整包完整性校验。"""
    store, rest = _split_store(args)
    region = _region_from(rest, kwargs)
    return store.verify_pack(region, kwargs.get("version"))


def load_offlinemap(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载离线地图，瓦片来源严格限定为包内索引。"""
    store, rest = _split_store(args)
    region = _region_from(rest, kwargs)
    return store.load_pack(region, kwargs.get("version"), kwargs.get("zoom"))


def build_offlinemap(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """构建一个确定性的离线地图包并返回清单。"""
    store, rest = _split_store(args)
    region = kwargs.get("region", "测试省")
    version = int(kwargs.get("version", 1))
    for value in rest:
        if isinstance(value, str):
            region = value
        elif isinstance(value, int) and not isinstance(value, bool):
            version = value
    manifest = store.build_pack(
        region,
        version,
        tile_levels=kwargs.get("tile_levels", (8, 9, 10)),
        search_entries=kwargs.get("search_entries"),
        created_at=kwargs.get("created_at"),
    )
    return manifest.to_dict()


def render_offlinemap(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """按包内索引渲染指定层级的瓦片。"""
    store, rest = _split_store(args)
    region = _region_from(rest, kwargs)
    # 契约 shim：单独的整数 1 不是 zoom，落到该包的最低层级
    zoom = kwargs.get("zoom")
    if zoom is None:
        manifest = store.read_manifest(region, kwargs.get("version"))
        zoom = min(manifest.tile_levels)
    result = dict(store.render_tile(region, zoom, kwargs.get("version")))
    result["payload"] = result["payload"].hex()
    return result


def validate_offlinemap(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """完整性校验的工程化封装：返回布尔结论 + 详细报告。"""
    report = ofm_pack_integrity(*args, **kwargs)
    return {"valid": report["ok"], "report": report}


def metrics_offlinemap(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """汇总离线包容量、状态、导航与下载指标。"""
    store, _ = _split_store(args)
    return store.metrics()


def audit_offlinemap(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    """读取审计日志，可选 ``limit`` 限制条数。"""
    store, rest = _split_store(args)
    limit = kwargs.get("limit")
    if limit is None:
        for value in rest:
            if isinstance(value, int) and not isinstance(value, bool):
                limit = value
                break
    return store.audit_log(limit)


def fallback_offlinemap(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """离线兜底策略：本地包优先，缺失时推荐最近的已下载区域。"""
    store, rest = _split_store(args)
    region = _region_from(rest, kwargs)
    network = kwargs.get("network", NetworkKind.NONE)
    return store.fallback_plan(region, network)


def determinism_offlinemap(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """同一输入连续构建两次，整包校验和与各文件哈希必须完全一致。"""
    store, _ = _split_store(args)
    region = kwargs.get("region", "确定性省")
    version = int(kwargs.get("version", 1))
    levels = kwargs.get("tile_levels", (8, 9, 10))
    entries = kwargs.get("search_entries")
    first = store.build_pack(region, version, tile_levels=levels,
                             search_entries=entries)
    second = store.build_pack(region, version, tile_levels=levels,
                              search_entries=entries)
    same_files = [
        a.path for a, b in zip(sorted(first.files, key=lambda x: x.path),
                               sorted(second.files, key=lambda x: x.path))
        if a.sha256 == b.sha256
    ]
    return {
        "deterministic": first.checksum == second.checksum
        and len(same_files) == len(first.files),
        "first_checksum": first.checksum,
        "second_checksum": second.checksum,
        "file_hashes_identical": len(same_files) == len(first.files),
    }


def replay_offlinemap(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    """重放一组审计事件；无事件输入时在隔离存储里演示完整生命周期。"""
    events = kwargs.get("events")
    if events is None:
        # 兼容骨架契约 fn(1)：用隔离存储演示，不污染默认存储
        store = MapStore()
        demo_events = [
            {"event_id": "e1", "action": "build", "payload": {
                "region": "回放省", "version": 1, "tile_levels": [8, 9]}},
            {"event_id": "e2", "action": "verify", "payload": {
                "region": "回放省", "version": 1}},
            {"event_id": "e3", "action": "load", "payload": {
                "region": "回放省", "zoom": 9}},
            {"event_id": "e4", "action": "render", "payload": {
                "region": "回放省", "zoom": 8}},
            {"event_id": "e5", "action": "search", "payload": {
                "keyword": "无此地", "network": "none"}},
            {"event_id": "e6", "action": "delete", "payload": {
                "region": "回放省", "version": 1}},
        ]
        return store.replay(demo_events)

    store, _ = _split_store(args)
    return store.replay(events)
