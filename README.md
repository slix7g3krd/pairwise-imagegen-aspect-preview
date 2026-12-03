# pairwise-imagegen-aspect-preview

## 领域

应用开发

## 主题

生成比例与预览一致

## 说明

预览按真实构图、适配按等比裁切、结果按请求归属、放大按原图加载、
导出按用途尺寸、缓存按版本区分。

## 六个故障与修复落点

| 用户看到的故障 | 修复方针 | 入口 | 关键证据（`fn(1)`） |
| --- | --- | --- | --- |
| 选了竖版比例，预览区按方形容器展示，导出构图对不上 | 预览按真实构图 | `agp_true_composition` | 预览舞台画幅随结果画幅推导（800×1066.67），可见源区域 IoU=1；朴素 cover 裁掉 25% |
| 切换比例时预览拉伸适配，人脸被压扁 | 适配按等比裁切 | `agp_aspect_crop` | `scale_x == scale_y`，人脸长宽比误差 0；朴素 fill 误差 0.25，`distorts=True` |
| 结果分辨率高于预览，放大仍按预览缓存显示，细节糊 | 放大按原图加载 | `agp_original_on_zoom` | 需求 1600 设备像素 > 缩略图 800，改载 2400 原图、上采样 0.67；朴素仍用缩略图，上采样 2× |
| 连续生成四张按完成顺序追加，用户选中的是错位那张 | 结果按请求归属 | `agp_result_owner` | 槽位按提交顺序预占，索引 1 恒为 `req-2`；迟到重试 `req-2@1` 被丢弃。朴素追加顺序导致选中 `req-3` |
| 导出按最大边长压缩，文字被压到不可读 | 导出按用途尺寸 | `agp_export_by_use` | 分享/海报/打印各自长边与最小字号，全部可读；朴素统一 1024 长边，文字 15.36px，海报(28)与打印(24)不达标 |
| 缓存只按提示词做键，换比例/升级模型仍返回旧图 | 缓存按版本区分 | `agp_cache_version` | 键含请求标识、比例、模型/管线/构图版本、种子；6 个场景 6 个键，0 陈旧命中。朴素提示词键 5 次陈旧命中 |

后面九个流水线入口（`load` / `build` / `render` / `validate` / `metrics` /
`audit` / `fallback` / `determinism` / `replay`）把六项修复组装成确定性闭环：

```
load（任意输入 → 规范视图）
  → build（六项修复 + plan 摘要）
  → render（舞台 / 适配图片 / 放大图层布局树）
  → validate / metrics / audit（几何、属性、事件计数）
  → fallback（垃圾输入全部安全降级）
  → determinism / replay（同输入摘要一致；规范事件逐字段对齐黄金快照）
```

## 目录

- `ai/aspectpreview.py`：15 个对外入口（六个 `agp_*` 修复入口 + 九个流水线
  入口），纯标准库、确定性、所有输入均返回可 JSON 序列化的 ok-dict。
- `tests/test_aspectpreview.py`：仓库自带 15 个参数化契约用例（未改动）。
- `tests/test_aspectpreview_behavior.py`：六项修复的行为级用例（53 项）。
- `verify_behaviors.py`：不依赖 pytest 的端到端自检（`python3 -I verify_behaviors.py`）。
- `conftest.py`：把仓库根目录加入 `sys.path`。

## 运行

```bash
python -m pytest -q                       # 68 passed（15 契约 + 53 行为）
python3 -I verify_behaviors.py            # 133 passed
```

初始状态：15 个用例全部失败。
修复后：`python -m pytest -q` 为 68 passed，`verify_behaviors.py` 输出
`133 passed, 0 failed`。

## 约定

- 冒烟参数 `1`（或 `None` / 缺省）使用内置确定性夹具；也接受 dict、JSON
  字符串、`key=value` 字符串与事件列表。
- 每个领域入口同时给出 `fixed`（修复后）与 `naive`（修复前）的可量化对照证据。
- 任何输入都不会抛出异常：异常收敛为 `{"ok": False, "error": ...}`。
