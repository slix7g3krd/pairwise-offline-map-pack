# pairwise-offline-map-pack

## 领域

应用开发

## 主题

离线地图包管理

## 说明

加载按索引、删除按保护、搜索按本地。

## 目录

- `mobile/__init__.py`
- `mobile/offlinemap.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_offlinemap.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
