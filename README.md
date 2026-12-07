# pairwise-offline-map-pack

## 领域

应用开发

## 主题

离线地图包管理

## 说明

加载按索引、删除按保护、搜索按本地。

## 六个缺陷与修复原则

| # | 线上现象 | 修复原则 | 实现入口 |
|---|----------|----------|----------|
| 1 | 进入已下载省份地图空白 | 瓦片清单只认包内 `tiles/index.json`，按索引定位文件 | `ofm_pack_index` / `load_offlinemap` |
| 2 | 删除离线包导致进行中的导航中断 | 活跃导航路线占用的包禁止删除（`PackInUseError`），导航结束才释放 | `ofm_nav_protect` / `MapStore.delete_pack` |
| 3 | 更新后旧包不清理，占用两倍空间 | 新版本就绪后回收同区域旧版本与残留目录；被导航占用的旧版本延后清理 | `ofm_old_pack_clean` |
| 4 | 离线搜索提示网络错误 | 本地索引优先：离线命中直接返回；离线未命中返回结构化失败而非网络错误；本地命中时不发起远程请求 | `ofm_local_search` |
| 5 | Wi‑Fi 下载中途切移动网络继续耗流量 | Wi‑Fi 偏好任务在蜂窝网络下自动暂停，拦截期间传输字节为 0，回 Wi‑Fi 后续传 | `ofm_network_policy` / `MapStore.continue_download` |
| 6 | 损坏/残缺包无法识别 | 按 `manifest.json` 逐文件核对 sha256，报告缺失、篡改、清单外多余文件及整包校验和 | `ofm_pack_integrity` / `validate_offlinemap` |

## 包目录结构

```
<root>/packs/<区域>/v<版本>/
├── manifest.json        # 清单：文件哈希、层级、索引路径、整包校验和
├── tiles/
│   ├── index.json       # 包内瓦片索引（加载的唯一依据）
│   └── z<zoom>.tile
└── search/
    └── index.json       # 本地搜索索引（名称/别名/坐标/瓦片）
<root>/journal.log       # 审计日志，所有变更追加记录，可重放
```

## 15 个入口

- 六个修复点：`ofm_pack_index`、`ofm_nav_protect`、`ofm_old_pack_clean`、
  `ofm_local_search`、`ofm_network_policy`、`ofm_pack_integrity`
- 生命周期：`load_offlinemap`、`build_offlinemap`、`render_offlinemap`、
  `validate_offlinemap`、`metrics_offlinemap`、`audit_offlinemap`、
  `fallback_offlinemap`、`determinism_offlinemap`、`replay_offlinemap`

所有入口兼容骨架契约 `fn(1)`（整数参数落到默认演示存储，返回非 None）；
真实使用时接受关键字参数或 `MapStore` 位置参数，例如：

```python
from mobile.offlinemap import MapStore, NetworkKind

store = MapStore("/data/ofm")                      # 隔离存储，默认不播种
store.build_pack("浙江省", 1, tile_levels=(8, 9, 10), search_entries=[...])
store.search("杭州", NetworkKind.NONE)             # 离线本地搜索
store.continue_download("广东省", NetworkKind.CELLULAR, 1 << 20)  # 自动暂停
```

## 目录

- `mobile/__init__.py`
- `mobile/offlinemap.py`：离线地图包管理实现（仅标准库，线程安全）
- `tests/test_offlinemap.py`：15 个参数化契约用例
- `tests/test_fixes.py`：六个修复点 + 生命周期的 27 个行为用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```
