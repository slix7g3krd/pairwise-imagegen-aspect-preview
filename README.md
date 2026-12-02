# pairwise-imagegen-aspect-preview

## 领域

应用开发

## 主题

生成比例与预览一致

## 说明

预览按真实构图、适配按等比裁切、结果按请求归属。

## 目录

- `ai/__init__.py`
- `ai/aspectpreview.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_aspectpreview.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
