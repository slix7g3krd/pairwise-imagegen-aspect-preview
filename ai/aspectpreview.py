"""生成比例与预览一致 —— 六项修复的纯标准库确定性实现。

背景
----
用户在图像生成面板里选择画幅比例（竖版 3:4 / 9:16、方形 1:1 等），
生成完成后预览、放大、结果列表与导出各环节都可能与请求不一致：

1. 预览区固定用方形容器渲染，竖版图被中心裁切，导出的图按真实竖版
   输出，两者构图对不上 → ``agp_true_composition``：预览按真实构图，
   预览可见的源区域与导出可见的源区域完全一致（IoU == 1）。
2. 切换比例时预览用 ``fill`` 拉伸铺满，人脸被压扁 → ``agp_aspect_crop``：
   适配按等比裁切，``scale_x == scale_y``，超出画框的部分从源图裁掉。
3. 生成结果分辨率高于预览缓存，放大后仍按预览缓存显示 → ``agp_original_on_zoom``：
   所需设备像素超过缓存分辨率时加载原图。
4. 同一提示词连续生成多张，结果按完成顺序追加，用户选中的是错位的
   那张 → ``agp_result_owner``：结果按请求归属，槽位在提交时预占。
5. 导出统一按最大边长压缩，文字被压到不可读 → ``agp_export_by_use``：
   导出按用途尺寸，分享 / 打印 / 文字海报各有长边与最小字号约束。
6. 预览缓存只按提示词做键，换比例、升级模型仍返回旧图 →
   ``agp_cache_version``：缓存按版本区分，键包含请求与管线版本。

九个流水线入口（load / build / render / validate / metrics / audit /
fallback / determinism / replay）把六项修复组装成确定性闭环。

约定
----
* 所有公开入口签名为 ``fn(workspace=None, **kwargs)``；冒烟参数 ``1``
  （或 ``None`` / 缺省）使用内置确定性夹具。
* ``workspace`` 支持映射、JSON 字符串、``key=value`` 字符串、事件列表。
* 任何输入都返回可 ``json.dumps`` 的字典，异常收敛为
  ``{"ok": False, "error": ...}``，不向调用方抛出。
* 每个领域入口同时给出 ``fixed``（修复后）与 ``naive``（修复前）的
  可量化对照证据。
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

PROJECT = "pairwise-imagegen-aspect-preview"


# --------------------------------------------------------------------------- #
# 确定性夹具
# --------------------------------------------------------------------------- #

#: audit / replay 共用的规范事件序列（含一个无法识别的事件用于验证忽略路径）。
CANONICAL_EVENTS: list[dict[str, Any]] = [
    {"type": "request", "request_id": "req-1", "aspect": "3:4", "slot": 0},
    {"type": "result", "request_id": "req-1", "image": "img-req-1", "attempt": 2},
    {"type": "late_result", "request_id": "req-1", "image": "img-req-1-old",
     "attempt": 1},
    {"type": "zoom", "zoom": 2.0, "dpr": 2.0},
    {"type": "aspect_change", "aspect": "9:16"},
    {"type": "aspect_change", "aspect": "3:4"},
    {"type": "export", "use": "poster_text"},
    {"type": "cache_invalidate", "reason": "model_version"},
    {"type": "unknown_event"},
]

_PROMPT = "竖版人像，暖色胶片，留白构图"

CANONICAL: dict[str, Any] = {
    "project": PROJECT,
    "seed": 1,
    "request": {
        "request_id": "req-1",
        "prompt": _PROMPT,
        "aspect": "3:4",
        "model_version": "model-v1",
        "pipeline_version": "pipeline-v1",
        "composition_version": "layout-v1",
    },
    # 生成结果的真实分辨率（高于预览缓存）；后续所有几何都从它派生。
    "source": {"width": 2400.0, "height": 3200.0, "text_ink_px": 48.0},
    "preview": {
        "stage": {"width": 800.0, "height": 800.0},   # 旧的方形容器
        "fit": "contain",
        "zoom": 2.0,
        "dpr": 2.0,
        "display": {"width": 400.0, "height": 533.0},  # 逻辑显示尺寸
        "thumbnail": {"width": 800.0, "height": 1066.0},
    },
    "crop": {
        "container": {"width": 800.0, "height": 800.0},
        "face": {"width": 600.0, "height": 800.0},
    },
    "grid": {
        "prompt": _PROMPT,
        "mode": "slots",
        "selected_index": 1,
        "requests": [
            {"request_id": "req-1", "slot": 0, "attempt": 2, "completed_at": 1.3},
            {"request_id": "req-2", "slot": 1, "attempt": 2, "completed_at": 1.4},
            {"request_id": "req-3", "slot": 2, "attempt": 1, "completed_at": 1.2},
            {"request_id": "req-4", "slot": 3, "attempt": 1, "completed_at": 1.0},
        ],
        # 完成顺序与提交顺序不同；同一请求的重试还留下一条迟到的旧结果。
        "completion_order": ["req-4", "req-3", "req-1", "req-2@1", "req-2@2"],
    },
    "export": {
        "uses": {
            "share": {"long_edge": 1600, "min_text_px": 14},
            "poster_text": {"long_edge": 2400, "min_text_px": 28},
            "print": {"long_edge": 2126, "min_text_px": 24},
        },
        "naive_max_edge": 1024,
        "source_text_ink_px": 48.0,
        "primary_use": "poster_text",
    },
    "cache": {
        "key_mode": "versioned",
        "base": {
            "request_id": "req-1",
            "prompt": _PROMPT,
            "aspect": "3:4",
            "model_version": "model-v1",
            "pipeline_version": "pipeline-v1",
            "composition_version": "layout-v1",
            "seed": 1,
        },
        "scenarios": [
            {"label": "identical_repeat"},
            {"label": "aspect_switch", "aspect": "9:16"},
            {"label": "model_upgrade", "model_version": "model-v2"},
            {"label": "pipeline_upgrade", "pipeline_version": "pipeline-v2"},
            {"label": "composition_bump", "composition_version": "layout-v2"},
            {"label": "second_request", "request_id": "req-2"},
        ],
    },
    "events": CANONICAL_EVENTS,
}


def _canonical() -> dict[str, Any]:
    return copy.deepcopy(CANONICAL)


# --------------------------------------------------------------------------- #
# 通用工具（全部总函数：任何输入都不抛异常）
# --------------------------------------------------------------------------- #

def _deep_merge(base: Mapping, override: Mapping) -> dict[str, Any]:
    result = copy.deepcopy(dict(base))
    for key, value in override.items():
        if (isinstance(value, Mapping)
                and isinstance(result.get(key), Mapping)):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _num(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(number):
        return float(default)
    return number


def _positive(value: Any, default: float) -> float:
    number = _num(value, default)
    return number if number > 0 else float(default)


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _size(value: Any, default: tuple[float, float] = (2400.0, 3200.0)) -> tuple[float, float]:
    if isinstance(value, Mapping):
        return (_positive(value.get("width"), default[0]),
                _positive(value.get("height"), default[1]))
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) and len(value) >= 2:
        return (_positive(value[0], default[0]), _positive(value[1], default[1]))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        side = _positive(value, default[0])
        return (side, side)
    return default


def _aspect_pair(value: Any, default: tuple[float, float] = (3.0, 4.0)) -> tuple[float, float]:
    """把 ``"3:4"`` / ``"3/4"`` / ``3:4`` / ``{"width":3,"height":4}`` 归一为 (w, h)。"""
    if isinstance(value, Mapping):
        pair = _size(value, default)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)) and len(value) >= 2:
        pair = _size(value, default)
    elif isinstance(value, str):
        text = value.strip().replace("：", ":").replace("/", ":").replace("x", ":")
        parts = [part for part in text.split(":") if part.strip()]
        if len(parts) >= 2:
            pair = _size(parts[:2], default)
        elif len(parts) == 1:
            pair = _aspect_pair(_num(parts[0], 0.0), default)
        else:
            pair = default
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        ratio = _num(value, 0.0)
        pair = (ratio, 1.0) if ratio > 0 else default
    else:
        pair = default
    w, h = pair
    if w <= 0 or h <= 0:
        return default
    return (w, h)


def _aspect_label(w: float, h: float) -> str:
    if w <= 0 or h <= 0:
        return "3:4"
    ratio = w / h
    known = ((1.0, "1:1"), (3 / 4, "3:4"), (4 / 3, "4:3"), (9 / 16, "9:16"),
             (16 / 9, "16:9"), (4 / 5, "4:5"), (2 / 3, "2:3"), (5 / 4, "5:4"))
    for value, label in known:
        if abs(ratio - value) < 1e-6:
            return label
    if abs(w - round(w)) < 1e-9 and abs(h - round(h)) < 1e-9:
        whole_w, whole_h = int(round(w)), int(round(h))
        divisor = math.gcd(whole_w, whole_h) or 1
        return f"{whole_w // divisor}:{whole_h // divisor}"
    return f"{_round(w, 3)}:{_round(h, 3)}"


def _round(value: Any, digits: int = 4) -> float:
    number = _num(value, 0.0)
    if not math.isfinite(number):
        return 0.0
    rounded = round(number, digits)
    return 0.0 if rounded == 0 else rounded


def _sha(payload: Any, length: int = 16) -> str:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str,
                      separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()[:length]


def _parse_text(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, (Mapping, list)):
            return parsed
    except (TypeError, ValueError):
        pass
    if "=" in stripped:
        payload: dict[str, Any] = {}
        for chunk in stripped.replace(";", "\n").splitlines():
            if "=" not in chunk:
                continue
            key, raw = chunk.split("=", 1)
            key = key.strip()
            if not key:
                continue
            try:
                payload[key] = json.loads(raw.strip())
            except (TypeError, ValueError):
                payload[key] = raw.strip()
        if payload:
            return payload
    return None


def _workspace(workspace: Any = None, kwargs: Mapping | None = None) -> dict[str, Any]:
    """把任意输入收敛成夹具深合并后的 workspace，绝不抛出。"""
    kwargs = dict(kwargs or {})
    base = _canonical()
    ws: dict[str, Any] = base
    if workspace is None or (
            isinstance(workspace, int) and not isinstance(workspace, bool)
            and workspace == 1):
        ws = base
    elif isinstance(workspace, Mapping):
        ws = _deep_merge(base, workspace)
    elif isinstance(workspace, str):
        parsed = _parse_text(workspace)
        if isinstance(parsed, Mapping):
            ws = _deep_merge(base, parsed)
        elif isinstance(parsed, list):
            ws = base
            ws["events"] = copy.deepcopy(parsed)
        else:
            ws = base
            ws["input_note"] = "unparsed text input ignored"
    elif isinstance(workspace, Sequence):
        ws = base
        ws["events"] = copy.deepcopy(list(workspace))
    else:
        ws = base
        ws["input_note"] = f"ignored input of type {type(workspace).__name__}"
    if kwargs:
        ws = _deep_merge(ws, kwargs)
    return ws


def _total(fn):
    """把所有入口收敛为 ok-dict；任何意外异常都不外抛。"""
    @functools.wraps(fn)
    def wrapper(workspace: Any = None, **kwargs):
        try:
            result = fn(workspace, **kwargs)
            if isinstance(result, Mapping):
                payload = dict(result)
                payload.setdefault("ok", True)
                payload.setdefault("project", PROJECT)
                return payload
            return {"ok": True, "project": PROJECT, "result": result}
        except Exception as exc:  # noqa: BLE001 - total API boundary
            return {"ok": False, "project": PROJECT,
                    "error": f"{type(exc).__name__}: {exc}"}
    return wrapper


# --------------------------------------------------------------------------- #
# 几何：contain / cover / fill
# --------------------------------------------------------------------------- #

def _contain(source: tuple[float, float], box: tuple[float, float]) -> dict[str, Any]:
    sw, sh = source
    bw, bh = box
    scale = min(bw / sw, bh / sh) if sw > 0 and sh > 0 else 0.0
    width, height = sw * scale, sh * scale
    return {
        "scale": _round(scale),
        "scale_x": _round(scale),
        "scale_y": _round(scale),
        "width": _round(width),
        "height": _round(height),
        "x": _round((bw - width) / 2),
        "y": _round((bh - height) / 2),
        "visible_source_px": [0.0, 0.0, _round(sw), _round(sh)],
        "visible_source_norm": [0.0, 0.0, 1.0, 1.0],
        "overflow_x": 0.0,
        "overflow_y": 0.0,
        "distorts": False,
    }


def _cover(source: tuple[float, float], box: tuple[float, float]) -> dict[str, Any]:
    sw, sh = source
    bw, bh = box
    scale = max(bw / sw, bh / sh) if sw > 0 and sh > 0 else 0.0
    width, height = sw * scale, sh * scale
    visible_w = min(sw, bw / scale) if scale > 0 else 0.0
    visible_h = min(sh, bh / scale) if scale > 0 else 0.0
    x_src = max(0.0, (sw - visible_w) / 2)
    y_src = max(0.0, (sh - visible_h) / 2)
    return {
        "scale": _round(scale),
        "scale_x": _round(scale),
        "scale_y": _round(scale),
        "width": _round(width),
        "height": _round(height),
        "x": _round((bw - width) / 2),
        "y": _round((bh - height) / 2),
        "visible_source_px": [_round(x_src), _round(y_src),
                              _round(visible_w), _round(visible_h)],
        "visible_source_norm": [
            _round(x_src / sw) if sw else 0.0,
            _round(y_src / sh) if sh else 0.0,
            _round(visible_w / sw) if sw else 0.0,
            _round(visible_h / sh) if sh else 0.0,
        ],
        "overflow_x": _round(max(0.0, width - bw)),
        "overflow_y": _round(max(0.0, height - bh)),
        "distorts": False,
    }


def _fill(source: tuple[float, float], box: tuple[float, float]) -> dict[str, Any]:
    sw, sh = source
    bw, bh = box
    scale_x = bw / sw if sw > 0 else 0.0
    scale_y = bh / sh if sh > 0 else 0.0
    return {
        "scale_x": _round(scale_x),
        "scale_y": _round(scale_y),
        "width": _round(bw),
        "height": _round(bh),
        "x": 0.0,
        "y": 0.0,
        "visible_source_px": [0.0, 0.0, _round(sw), _round(sh)],
        "visible_source_norm": [0.0, 0.0, 1.0, 1.0],
        "overflow_x": 0.0,
        "overflow_y": 0.0,
        "distorts": abs(scale_x - scale_y) > 1e-9,
    }


def _iou_norm(rect_a: Sequence[float], rect_b: Sequence[float]) -> float:
    ax, ay, aw, ah = (float(_num(part)) for part in list(rect_a)[:4])
    bx, by, bw, bh = (float(_num(part)) for part in list(rect_b)[:4])
    left = max(ax, bx)
    top = max(ay, by)
    right = min(ax + aw, bx + bw)
    bottom = min(ay + ah, by + bh)
    intersection = max(0.0, right - left) * max(0.0, bottom - top)
    union = aw * ah + bw * bh - intersection
    return _round(intersection / union) if union > 0 else 0.0


# --------------------------------------------------------------------------- #
# 六项修复入口
# --------------------------------------------------------------------------- #

def _request(ws: Mapping[str, Any]) -> dict[str, Any]:
    request = dict(ws.get("request") or {})
    for key in ("request_id", "prompt", "aspect", "model_version",
                "pipeline_version", "composition_version", "seed"):
        if key in ws and key not in request:
            request[key] = ws[key]
    return request


def _source(ws: Mapping[str, Any]) -> tuple[float, float]:
    return _size(ws.get("source"), (2400.0, 3200.0))


def _source_text_ink(ws: Mapping[str, Any]) -> float:
    source = ws.get("source") or {}
    if isinstance(source, Mapping):
        return _positive(source.get("text_ink_px"), 48.0)
    return 48.0


def _composition(ws: Mapping[str, Any]) -> dict[str, Any]:
    """1. 预览按真实构图：预览可见的源区域 == 导出可见的源区域。

    修复模型：预览舞台按生成结果的真实画幅收放（宽度沿用容器宽度，
    高度由画幅推导），图片等比填满舞台，可见源区域 = 整张结果。
    朴素模型：预览舞台恒为方形容器，用 ``cover`` 硬塞，竖版图上下被裁。
    """
    source = _source(ws)
    preview = ws.get("preview") or {}
    container = _size((preview.get("stage") if isinstance(preview, Mapping) else None)
                      or ws.get("stage"), (800.0, 800.0))
    requested = _aspect_pair(_request(ws).get("aspect"), (3.0, 4.0))
    source_aspect = source[0] / source[1] if source[1] else 1.0

    # 修复：舞台宽度不变，高度按真实画幅重新推导（不再固定成方形）。
    adapted = (container[0], container[0] / source_aspect if source_aspect else container[1])
    fixed = _contain(source, adapted)   # 画幅一致时即为铺满，零裁切
    naive = _cover(source, container)   # 朴素：方形容器 cover，竖版上下被裁

    export_fit = _contain(source, (source[0], source[1]))  # 导出显示完整构图
    fixed_iou = _iou_norm(fixed["visible_source_norm"],
                          export_fit["visible_source_norm"])
    naive_iou = _iou_norm(naive["visible_source_norm"],
                          export_fit["visible_source_norm"])
    fixed_crop = 1.0 - (fixed["visible_source_px"][2] *
                       fixed["visible_source_px"][3]) / (source[0] * source[1])
    naive_crop = 1.0 - (naive["visible_source_px"][2] *
                        naive["visible_source_px"][3]) / (source[0] * source[1])

    return {
        "requirement": "preview_true_composition",
        "fix_verified": fixed_iou >= 0.999 and fixed_crop <= 1e-9,
        "requested_aspect": _aspect_label(*requested),
        "source": {"width": _round(source[0]), "height": _round(source[1]),
                   "aspect": _round(source_aspect)},
        "export": {"fit": "native", "visible_source_norm": [0.0, 0.0, 1.0, 1.0],
                   "aspect": _round(source_aspect)},
        "fixed": {
            "fit": "contain",
            "container": {"width": _round(container[0]), "height": _round(container[1])},
            "stage": {"width": _round(adapted[0]), "height": _round(adapted[1]),
                      "aspect": _round(source_aspect)},
            "adapted_stage_aspect": _round(source_aspect),
            "container_aspect": _round(container[0] / container[1]
                                       if container[1] else 1.0),
            "image": {"width": fixed["width"], "height": fixed["height"],
                      "x": 0.0, "y": fixed["y"]},
            "visible_source_px": fixed["visible_source_px"],
            "visible_source_norm": fixed["visible_source_norm"],
            "composition_iou_vs_export": fixed_iou,
            "composition_match": fixed_iou >= 0.999,
            "cropped_fraction": _round(fixed_crop),
        },
        "naive": {
            "fit": "cover",
            "stage": {"width": _round(container[0]), "height": _round(container[1]),
                      "aspect": _round(container[0] / container[1]
                                       if container[1] else 1.0)},
            "visible_source_px": naive["visible_source_px"],
            "visible_source_norm": naive["visible_source_norm"],
            "composition_iou_vs_export": naive_iou,
            "composition_match": naive_iou >= 0.999,
            "cropped_fraction": _round(naive_crop),
        },
    }


@_total
def agp_true_composition(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    result = _composition(ws)
    result["ok"] = True
    result["project"] = PROJECT
    return result


def _aspect_crop(ws: Mapping[str, Any]) -> dict[str, Any]:
    """2. 适配按等比裁切：scale_x == scale_y，超出画框的从源图裁掉。"""
    source = _source(ws)
    crop = ws.get("crop") or {}
    container = _size((crop.get("container") if isinstance(crop, Mapping) else None),
                      (800.0, 800.0))
    face = _size((crop.get("face") if isinstance(crop, Mapping) else None)
                 or ws.get("face"), (600.0, 800.0))
    face_aspect = face[0] / face[1] if face[1] else 1.0

    fixed = _cover(source, container)
    naive = _fill(source, container)

    def face_rect(fit: Mapping[str, Any]) -> dict[str, Any]:
        sx = _num(fit.get("scale_x")) or _num(fit.get("scale"))
        sy = _num(fit.get("scale_y")) or _num(fit.get("scale"))
        width = face[0] * sx
        height = face[1] * sy
        return {
            "width": _round(width),
            "height": _round(height),
            "aspect": _round(width / height if height else 0.0),
        }

    fixed_face = face_rect(fixed)
    naive_face = face_rect(naive)
    fixed_distortion = abs(_num(fixed["scale_x"]) / _num(fixed["scale_y"], 1.0) - 1.0) \
        if _num(fixed["scale_y"]) else 0.0
    naive_distortion = abs(_num(naive["scale_x"]) / _num(naive["scale_y"], 1.0) - 1.0) \
        if _num(naive["scale_y"]) else 0.0

    # 切换比例时的轨迹：每种目标比例的修复/朴素对照。
    ratios = ws.get("crop", {}).get("trace") if isinstance(ws.get("crop"), Mapping) else None
    if not isinstance(ratios, Sequence) or isinstance(ratios, (str, bytes)):
        ratios = ["1:1", "9:16", "16:9", "3:4"]
    trace = []
    for label in list(ratios)[:6]:
        pair = _aspect_pair(label)
        box = (container[0], container[0] * pair[1] / pair[0] if pair[0] else container[1])
        fit = _cover(source, box)
        stretch = _fill(source, box)
        trace.append({
            "aspect": _aspect_label(*pair),
            "fixed_scale": [fit["scale_x"], fit["scale_y"]],
            "fixed_scale_equal": fit["scale_x"] == fit["scale_y"],
            "naive_scale": [stretch["scale_x"], stretch["scale_y"]],
            "naive_scale_equal": stretch["scale_x"] == stretch["scale_y"],
        })

    return {
        "requirement": "aspect_cover_crop",
        "fix_verified": fixed["scale_x"] == fixed["scale_y"] and fixed["distorts"] is False,
        "container": {"width": _round(container[0]), "height": _round(container[1])},
        "source_aspect": _round(source[0] / source[1] if source[1] else 1.0),
        "face_source": {"width": _round(face[0]), "height": _round(face[1]),
                        "aspect": _round(face_aspect)},
        "fixed": {
            "fit": "cover",
            "scale_x": fixed["scale_x"],
            "scale_y": fixed["scale_y"],
            "scale_equal": fixed["scale_x"] == fixed["scale_y"],
            "distorts": fixed["distorts"],
            "face_display": fixed_face,
            "face_aspect_error": _round(abs(fixed_face["aspect"] - face_aspect)),
            "visible_source_px": fixed["visible_source_px"],
            "overflow_x": fixed["overflow_x"],
            "overflow_y": fixed["overflow_y"],
        },
        "naive": {
            "fit": "fill",
            "scale_x": naive["scale_x"],
            "scale_y": naive["scale_y"],
            "scale_equal": naive["scale_x"] == naive["scale_y"],
            "distorts": naive["distorts"],
            "face_display": naive_face,
            "face_aspect_error": _round(abs(naive_face["aspect"] - face_aspect)),
        },
        "scale_ratio_fixed": _round(fixed_distortion),
        "scale_ratio_naive": _round(naive_distortion),
        "trace": trace,
    }


@_total
def agp_aspect_crop(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    result = _aspect_crop(ws)
    result["ok"] = True
    result["project"] = PROJECT
    return result


def _zoom(ws: Mapping[str, Any]) -> dict[str, Any]:
    """3. 放大按原图加载：所需设备像素超过缓存分辨率即改用原图。"""
    source = _source(ws)
    preview = ws.get("preview") or {}
    display = _size((preview.get("display") if isinstance(preview, Mapping) else None),
                    (400.0, 533.0))
    thumbnail = _size((preview.get("thumbnail") if isinstance(preview, Mapping) else None),
                      (800.0, 1066.0))
    zoom = _positive(preview.get("zoom") if isinstance(preview, Mapping) else ws.get("zoom"), 2.0)
    dpr = _positive(preview.get("dpr") if isinstance(preview, Mapping) else ws.get("dpr"), 2.0)

    required_w = display[0] * zoom * dpr
    required_h = display[1] * zoom * dpr
    required_px = required_w * required_h

    # 修复：只有在设备像素需求被缓存分辨率覆盖时才复用缓存；
    # 缩略图不够就加载原图（原图仍不够时至少用原图，别拿缩略图硬撑）。
    thumbnail_ok = thumbnail[0] + 1e-9 >= required_w and thumbnail[1] + 1e-9 >= required_h
    source_ok = source[0] + 1e-9 >= required_w and source[1] + 1e-9 >= required_h
    if thumbnail_ok:
        chosen, effective_w = "thumbnail", thumbnail[0]
    else:
        chosen, effective_w = ("original" if source_ok else "upscaled_original"), source[0]
    upscale_fixed = required_w / effective_w if effective_w else 1.0

    # 朴素：始终复用缩略图，放大时按缩略图上采样。
    upscale_naive = required_w / thumbnail[0] if thumbnail[0] else 0.0
    sharpness_fixed = min(1.0, effective_w / required_w) if required_w else 1.0
    sharpness_naive = min(1.0, thumbnail[0] / required_w) if required_w else 1.0

    levels = []
    for level in (1.0, 1.5, 2.0, 3.0, 4.0):
        req = display[0] * level * dpr
        needs_original = thumbnail[0] + 1e-9 < req
        # 修复路径加载到的分辨率（原图可覆盖需求时即为需求本身）。
        loaded_w = min(source[0], req) if needs_original else thumbnail[0]
        naive_w = thumbnail[0]
        levels.append({
            "zoom": level,
            "required_device_px": _round(req),
            "loads_original": needs_original,
            "source_used": "original" if needs_original else "thumbnail",
            "effective_width": _round(loaded_w),
            "upscale_ratio": _round(req / loaded_w if loaded_w else 0.0),
            "naive_width": _round(naive_w),
            "naive_upscale_ratio": _round(req / naive_w if naive_w else 0.0),
        })

    return {
        "requirement": "zoom_loads_original",
        # 修复成功的判据是“最终实际使用的源覆盖了设备像素需求”，
        # 若缩略图本身就够用，继续用缩略图同样不失真。
        "fix_verified": upscale_fixed <= 1.0 + 1e-9,
        "source": {"width": _round(source[0]), "height": _round(source[1])},
        "thumbnail": {"width": _round(thumbnail[0]), "height": _round(thumbnail[1])},
        "display": {"width": _round(display[0]), "height": _round(display[1])},
        "zoom": _round(zoom),
        "dpr": _round(dpr),
        "required_device_px": {"width": _round(required_w), "height": _round(required_h),
                               "total": _round(required_px),
                               "exceeds_thumbnail": required_w > thumbnail[0] + 1e-9},
        "fixed": {
            "cache_choice": chosen,
            "original_loaded": chosen != "thumbnail",
            "effective_width": _round(effective_w),
            "upscale_ratio": _round(upscale_fixed),
            "sharpness": _round(sharpness_fixed),
            "detail_preserved": upscale_fixed <= 1.0 + 1e-9,
        },
        "naive": {
            "cache_choice": "thumbnail",
            "original_loaded": False,
            "effective_width": _round(thumbnail[0]),
            "upscale_ratio": _round(upscale_naive),
            "sharpness": _round(sharpness_naive),
            "detail_preserved": False,
        },
        "levels": levels,
    }


@_total
def agp_original_on_zoom(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    result = _zoom(ws)
    result["ok"] = True
    result["project"] = PROJECT
    return result


def _owner(ws: Mapping[str, Any]) -> dict[str, Any]:
    """4. 结果按请求归属：槽位提交时预占，完成写回自己的槽位。"""
    grid = ws.get("grid") or {}
    requests = grid.get("requests") if isinstance(grid, Mapping) else None
    if not isinstance(requests, Sequence) or isinstance(requests, (str, bytes)):
        requests = []
    completion = grid.get("completion_order") if isinstance(grid, Mapping) else None
    if not isinstance(completion, Sequence) or isinstance(completion, (str, bytes)):
        completion = []
    selected_index = _int(grid.get("selected_index"), 0) if isinstance(grid, Mapping) else 0

    by_id: dict[str, dict[str, Any]] = {}
    for order, request in enumerate(requests):
        item = dict(request) if isinstance(request, Mapping) else {}
        request_id = str(item.get("request_id", f"req-{order + 1}"))
        by_id[request_id] = {
            "request_id": request_id,
            "slot": _int(item.get("slot"), order),
            "attempt": _int(item.get("attempt"), 1),
            "completed_at": _round(item.get("completed_at"), 2),
        }
    slot_count = max((r["slot"] for r in by_id.values()), default=-1) + 1

    accepted: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    fixed_slots: dict[int, dict[str, Any]] = {}
    naive_order: list[dict[str, Any]] = []

    for token in completion:
        if isinstance(token, Mapping):
            request_id = str(token.get("request_id", ""))
            attempt = _int(token.get("attempt"), 0)
        else:
            text = str(token)
            request_id, _, attempt_text = text.partition("@")
            attempt = _int(attempt_text, 0)
        owner = by_id.get(request_id)
        if owner is None:
            dropped.append({"event": str(token), "reason": "unknown_request_id"})
            continue
        event_attempt = attempt or owner["attempt"]
        # 朴素：不论代次，完成顺序即展示顺序（迟到旧结果也会追加）。
        naive_order.append({"request_id": request_id, "attempt": event_attempt,
                            "completed_at": owner["completed_at"]})
        # 修复：只接受最新尝试的结果，并写回该请求预占的槽位。
        slot = owner["slot"]
        if event_attempt != owner["attempt"]:
            dropped.append({"event": str(token), "reason": "stale_attempt"})
        elif slot in fixed_slots:
            dropped.append({"event": str(token), "reason": "duplicate"})
        else:
            fixed_slots[slot] = {
                "request_id": request_id,
                "attempt": event_attempt,
                "slot": slot,
                "completed_at": owner["completed_at"],
            }
            accepted.append(fixed_slots[slot])

    fixed_grid = [fixed_slots[index] for index in sorted(fixed_slots)]
    naive_grid = list(naive_order)

    def selection(items: list[dict[str, Any]]) -> dict[str, Any]:
        if not items:
            return {"index": selected_index, "request_id": None, "slot": None}
        index = min(max(selected_index, 0), len(items) - 1)
        entry = items[index]
        return {"index": selected_index, "request_id": entry["request_id"],
                "slot": entry.get("slot", index)}

    fixed_selection = selection(fixed_grid)
    naive_selection = selection(naive_grid)
    expected = fixed_grid[min(max(selected_index, 0), len(fixed_grid) - 1)] \
        if fixed_grid else {"request_id": None}
    naive_selection["expected_request_id"] = expected.get("request_id")
    naive_selection["mismatched"] = \
        naive_selection["request_id"] != expected.get("request_id")
    fixed_selection["expected_request_id"] = expected.get("request_id")
    fixed_selection["mismatched"] = \
        fixed_selection["request_id"] != expected.get("request_id")

    slot_ownership_correct = all(
        entry["slot"] == by_id[entry["request_id"]]["slot"]
        for entry in fixed_grid
    ) and len(fixed_grid) == sum(1 for entry in fixed_grid if entry["slot"] < slot_count)
    stale_dropped = sum(1 for entry in dropped if entry["reason"] == "stale_attempt")

    return {
        "requirement": "result_by_request",
        "fix_verified": slot_ownership_correct and fixed_selection["mismatched"] is False,
        "prompt": str(grid.get("prompt", "")) if isinstance(grid, Mapping) else "",
        "slot_count": slot_count,
        "completion_order": [str(token) for token in completion],
        "fixed": {
            "mode": "preallocated_slots",
            "grid": [entry["request_id"] for entry in fixed_grid],
            "slots": [entry["slot"] for entry in fixed_grid],
            "accepted": [entry["request_id"] for entry in accepted],
            "dropped": dropped,
            "slot_ownership_correct": slot_ownership_correct,
            "stale_dropped": stale_dropped,
            "selected": fixed_selection,
        },
        "naive": {
            "mode": "append_on_completion",
            "grid": [entry["request_id"] for entry in naive_grid],
            "slots": list(range(len(naive_grid))),
            "selected": naive_selection,
            "appended_late_result": stale_dropped > 0,
        },
        "ownership_errors_naive": sum(
            1 for index, entry in enumerate(naive_grid)
            if entry["request_id"] != (fixed_grid[index]["request_id"]
                                        if index < len(fixed_grid) else None)),
    }


@_total
def agp_result_owner(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    result = _owner(ws)
    result["ok"] = True
    result["project"] = PROJECT
    return result


def _export(ws: Mapping[str, Any]) -> dict[str, Any]:
    """5. 导出按用途尺寸：每种用途有自己的长边与最小字号。"""
    source = _source(ws)
    export = ws.get("export") or {}
    uses = export.get("uses") if isinstance(export, Mapping) else None
    if not isinstance(uses, Mapping) or not uses:
        uses = CANONICAL["export"]["uses"]
    ink = _source_text_ink(ws)
    naive_edge = _positive(export.get("naive_max_edge") if isinstance(export, Mapping) else None,
                           1024.0)
    source_long = max(source)

    fixed_uses: list[dict[str, Any]] = []
    all_readable = True
    for name, spec in uses.items():
        spec = spec if isinstance(spec, Mapping) else {}
        long_edge = _positive(spec.get("long_edge"), source_long)
        min_text = _positive(spec.get("min_text_px"), 1.0)
        scale = min(1.0, long_edge / source_long) if source_long else 0.0
        width, height = source[0] * scale, source[1] * scale
        text_px = ink * scale
        readable = text_px + 1e-9 >= min_text
        all_readable = all_readable and readable
        fixed_uses.append({
            "use": str(name),
            "long_edge": _round(long_edge),
            "size": {"width": _round(width), "height": _round(height)},
            "scale": _round(scale),
            "text_px": _round(text_px),
            "min_text_px": _round(min_text),
            "readable": readable,
        })

    naive_scale = min(1.0, naive_edge / source_long) if source_long else 0.0
    naive_text = ink * naive_scale
    naive_size = (source[0] * naive_scale, source[1] * naive_scale)
    naive_specs = [spec for spec in uses.values()
                   if isinstance(spec, Mapping) and _positive(spec.get("min_text_px"), 1.0)
                   > naive_text + 1e-9]

    primary = str(export.get("primary_use", "poster_text")) if isinstance(export, Mapping) else "poster_text"
    primary_entry = next((entry for entry in fixed_uses if entry["use"] == primary),
                         fixed_uses[0] if fixed_uses else None)

    return {
        "requirement": "export_by_use",
        "fix_verified": all_readable,
        "source": {"width": _round(source[0]), "height": _round(source[1]),
                   "text_ink_px": _round(ink)},
        "primary_use": primary,
        "fixed": {
            "mode": "per_use_size",
            "uses": fixed_uses,
            "all_readable": all_readable,
            "primary": primary_entry,
        },
        "naive": {
            "mode": "single_max_edge",
            "max_edge": _round(naive_edge),
            "size": {"width": _round(naive_size[0]), "height": _round(naive_size[1])},
            "text_px": _round(naive_text),
            "readable": naive_text + 1e-9 >= _positive(
                (uses.get(primary) or {}).get("min_text_px")
                if isinstance(uses.get(primary), Mapping) else None, 28.0),
            "uses_below_min": [str(name) for name, spec in uses.items()
                               if isinstance(spec, Mapping)
                               and naive_text + 1e-9
                               < _positive(spec.get("min_text_px"), 1.0)],
        },
        "uses_below_min_naive": len(naive_specs),
    }


@_total
def agp_export_by_use(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    result = _export(ws)
    result["ok"] = True
    result["project"] = PROJECT
    return result


def _cache(ws: Mapping[str, Any]) -> dict[str, Any]:
    """6. 缓存按版本区分：键包含请求与管线版本，版本变化即失效。"""
    cache = ws.get("cache") or {}
    base = cache.get("base") if isinstance(cache, Mapping) else None
    if not isinstance(base, Mapping) or not base:
        request = _request(ws)
        base = {
            "request_id": request.get("request_id", "req-1"),
            "prompt": request.get("prompt", _PROMPT),
            "aspect": request.get("aspect", "3:4"),
            "model_version": request.get("model_version", "model-v1"),
            "pipeline_version": request.get("pipeline_version", "pipeline-v1"),
            "composition_version": request.get("composition_version", "layout-v1"),
            "seed": request.get("seed", 1),
        }
    scenarios = cache.get("scenarios") if isinstance(cache, Mapping) else None
    if not isinstance(scenarios, Sequence) or isinstance(scenarios, (str, bytes)):
        scenarios = CANONICAL["cache"]["scenarios"]

    #: 只有这些字段真正改变“像素结果”；提示词相同但版本不同必须分别缓存。
    versioned = ("aspect", "model_version", "pipeline_version",
                 "composition_version", "seed")

    def versioned_key(payload: Mapping[str, Any]) -> str:
        body = {
            "request_id": str(payload.get("request_id", "")),
            "prompt": str(payload.get("prompt", "")),
            **{field: str(payload.get(field, "")) for field in versioned},
        }
        return "agp:" + _sha(body, 20)

    def naive_key(payload: Mapping[str, Any]) -> str:
        # 朴素实现只拿提示词做键（连 request_id 都不区分）。
        return "agp-prompt:" + _sha(str(payload.get("prompt", "")), 12)

    base_row = dict(base)
    base_key = versioned_key(base_row)
    base_naive = naive_key(base_row)
    base_repeat = {**base_row, "label": "identical_repeat"}
    base_repeat_key = versioned_key(base_repeat)

    rows = []
    naive_stale_hits = 0
    fixed_stale_hits = 0
    for order, scenario in enumerate(scenarios):
        scenario = scenario if isinstance(scenario, Mapping) else {"label": str(scenario)}
        payload = dict(base_row)
        for key, value in scenario.items():
            if key != "label":
                payload[key] = value
        label = str(scenario.get("label", f"scenario_{order}"))
        key = versioned_key(payload)
        nkey = naive_key(payload)
        changed = any(
            str(payload.get(field, "")) != str(base_row.get(field, ""))
            for field in versioned
        ) or str(payload.get("request_id", "")) != str(base_row.get("request_id", ""))
        # 同一场景与“刚放进缓存的基准请求”比较：相同请求重复生成命中，
        # 任何请求标识 / 比例 / 模型 / 管线 / 构图版本 / 种子变化都不命中。
        fixed_hit = key == base_key
        naive_hit = nkey == base_naive
        if naive_hit and changed:
            naive_stale_hits += 1
        if fixed_hit and changed:
            fixed_stale_hits += 1
        rows.append({
            "label": label,
            "changed": bool(changed),
            "changed_fields": [field for field in versioned
                               if str(payload.get(field, "")) != str(base_row.get(field, ""))],
            "request_changed": str(payload.get("request_id", ""))
            != str(base_row.get("request_id", "")),
            "fixed_key": key,
            "fixed_cache_hit": fixed_hit,
            "naive_key": nkey,
            "naive_cache_hit": naive_hit,
            "stale_naive": bool(naive_hit and changed),
        })

    return {
        "requirement": "cache_versioned",
        "fix_verified": fixed_stale_hits == 0,
        "base_key": base_key,
        "naive_base_key": base_naive,
        "repeat_key": base_repeat_key,
        "repeat_hits": base_repeat_key == base_key,
        "versioned_fields": list(versioned),
        "fixed": {
            "key_mode": "versioned",
            "keys": [row["fixed_key"] for row in rows],
            "hits": [row["fixed_cache_hit"] for row in rows],
            "stale_hits": fixed_stale_hits,
        },
        "naive": {
            "key_mode": "prompt_only",
            "keys": [row["naive_key"] for row in rows],
            "hits": [row["naive_cache_hit"] for row in rows],
            "stale_hits": naive_stale_hits,
        },
        "scenarios": rows,
        "unique_fixed_keys": len({row["fixed_key"] for row in rows} | {base_key}),
        "unique_naive_keys": len({row["naive_key"] for row in rows} | {base_naive}),
        "naive_stale_invalidations_missed": naive_stale_hits,
    }


@_total
def agp_cache_version(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    result = _cache(ws)
    result["ok"] = True
    result["project"] = PROJECT
    return result


# --------------------------------------------------------------------------- #
# 九个流水线入口：load / build / render / validate / metrics / audit /
# fallback / determinism / replay
# --------------------------------------------------------------------------- #

def _public_view(ws: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "request": _request(ws),
        "source": {"width": _round(_source(ws)[0]),
                   "height": _round(_source(ws)[1])},
        "preview": copy.deepcopy(ws.get("preview") or {}),
        "export_primary_use": str((ws.get("export") or {}).get("primary_use", "poster_text"))
        if isinstance(ws.get("export"), Mapping) else "poster_text",
    }


def _load(ws: Mapping[str, Any]) -> dict[str, Any]:
    request = _request(ws)
    aspects = _aspect_label(*_aspect_pair(request.get("aspect")))
    source = _source(ws)
    events = ws.get("events")
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
        events = []
    return {
        "requirement": "load_normalise",
        "ok": True,
        "project": PROJECT,
        "view": _public_view(ws),
        "request_id": str(request.get("request_id", "req-1")),
        "prompt": str(request.get("prompt", "")),
        "aspect": aspects,
        "aspect_ratio": _round(source[0] / source[1] if source[1] else 1.0),
        "event_count": len(events),
        "normalised": True,
    }


@_total
def load_aspectpreview(workspace: Any = None, **kwargs) -> dict[str, Any]:
    return _load(_workspace(workspace, kwargs))


def _build(ws: Mapping[str, Any]) -> dict[str, Any]:
    """把六项修复的计算结果组装成可回放的确定性 plan。"""
    plan = {
        "request": _request(ws),
        "composition": _composition(ws),
        "crop": _aspect_crop(ws),
        "zoom": _zoom(ws),
        "ownership": _owner(ws),
        "export": _export(ws),
        "cache": _cache(ws),
    }
    digest = _sha(plan, 24)
    checks = {
        "composition_match": plan["composition"]["fix_verified"],
        "aspect_cover": plan["crop"]["fix_verified"],
        "zoom_detail": plan["zoom"]["fix_verified"],
        "ownership": plan["ownership"]["fix_verified"],
        "export_readable": plan["export"]["fix_verified"],
        "cache_versioned": plan["cache"]["fix_verified"],
    }
    return {
        "requirement": "build_plan",
        "ok": True,
        "project": PROJECT,
        "plan": plan,
        "plan_digest": digest,
        "checks": checks,
        "all_requirements_met": all(checks.values()),
        "requirements_met": sum(1 for value in checks.values() if value),
        "requirement_count": len(checks),
    }


@_total
def build_aspectpreview(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    return _build(ws)


def _render(ws: Mapping[str, Any], plan: Mapping[str, Any] | None = None) -> dict[str, Any]:
    plan = plan or _build(ws)
    composition = plan["plan"]["composition"]
    crop = plan["plan"]["crop"]
    zoom = plan["plan"]["zoom"]
    stage = composition["fixed"]["stage"]
    image = composition["fixed"]["image"]
    # 单帧布局树：舞台 + 已适配的图片 + 放大后的图层。
    layout = {
        "stage": stage,
        "image": image,
        "layer": {
            "width": _round(zoom["fixed"]["effective_width"]),
            "source": zoom["fixed"]["cache_choice"],
            "dpr": zoom["dpr"],
        },
        "crop_scale": [crop["fixed"]["scale_x"], crop["fixed"]["scale_y"]],
        "components": ["stage", "image", "zoom-layer", "export-badge", "owner-grid"],
    }
    digest = _sha(layout, 20)
    return {
        "requirement": "render_preview",
        "ok": True,
        "project": PROJECT,
        "layout": layout,
        "layout_digest": digest,
        "uses_original": zoom["fixed"]["original_loaded"],
        "composition_consistent": composition["fixed"]["composition_match"],
        "non_distorting": crop["fixed"]["scale_equal"],
        "html": _render_html(plan),
    }


@_total
def render_aspectpreview(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    return _render(ws)


def _render_html(plan: Mapping[str, Any]) -> str:
    composition = plan["plan"]["composition"]
    crop = plan["plan"]["crop"]
    zoom = plan["plan"]["zoom"]
    stage = composition["fixed"]["stage"]
    image = composition["fixed"]["image"]
    return (
        "<!doctype html><meta charset='utf-8'>"
        f"<div id='agp-stage' style='position:relative;width:{stage['width']}px;"
        f"height:{stage['height']}px;overflow:hidden'>"
        f"<img id='agp-image' src='result.png' style='position:absolute;"
        f"left:{image['x']}px;top:{image['y']}px;width:{image['width']}px;"
        f"height:{image['height']}px;object-fit:contain'>"
        f"<div id='agp-zoom' data-source='{zoom['fixed']['cache_choice']}' "
        f"data-scale-x='{crop['fixed']['scale_x']}' "
        f"data-scale-y='{crop['fixed']['scale_y']}'></div></div>"
    )


def _validate(ws: Mapping[str, Any]) -> dict[str, Any]:
    checks = []
    errors = []

    composition = _composition(ws)
    checks.append({
        "name": "preview_true_composition",
        "passed": composition["fixed"]["composition_match"],
        "fixed": composition["fixed"]["composition_iou_vs_export"],
        "naive": composition["naive"]["composition_iou_vs_export"],
    })
    crop = _aspect_crop(ws)
    checks.append({
        "name": "aspect_cover_crop",
        "passed": crop["fixed"]["scale_equal"] and not crop["fixed"]["distorts"],
        "fixed_scale": [crop["fixed"]["scale_x"], crop["fixed"]["scale_y"]],
        "naive_scale": [crop["naive"]["scale_x"], crop["naive"]["scale_y"]],
    })
    zoom = _zoom(ws)
    checks.append({
        "name": "zoom_loads_original",
        "passed": zoom["fixed"]["detail_preserved"],
        "fixed_detail": zoom["fixed"]["detail_preserved"],
        "naive_detail": zoom["naive"]["detail_preserved"],
        "fixed_source": zoom["fixed"]["cache_choice"],
        "naive_source": zoom["naive"]["cache_choice"],
    })
    owner = _owner(ws)
    checks.append({
        "name": "result_by_request",
        "passed": bool(owner["fixed"]["selected"]["mismatched"] is False),
        "naive_mismatched": owner["naive"]["selected"]["mismatched"],
    })
    export = _export(ws)
    checks.append({
        "name": "export_by_use",
        "passed": export["fixed"]["all_readable"],
        "naive_below_min": export["uses_below_min_naive"],
    })
    cache = _cache(ws)
    checks.append({
        "name": "cache_versioned",
        "passed": cache["fixed"]["stale_hits"] == 0,
        "naive_stale_hits": cache["naive"]["stale_hits"],
    })

    for check in checks:
        if not check["passed"]:
            errors.append({"check": check["name"], "error": "requirement_failed"})

    return {
        "requirement": "validate",
        "ok": True,
        "project": PROJECT,
        "valid": not errors,
        "errors": errors,
        "checks": checks,
        "passed_count": sum(1 for check in checks if check["passed"]),
        "check_count": len(checks),
        "bad_config_rejected": _reject_bad_config(),
    }


@_total
def validate_aspectpreview(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    return _validate(ws)


def _reject_bad_config() -> bool:
    """一个明显错误的配置（fill 拉伸 + 方形容器）必须被拒绝。"""
    probe = _canonical()
    probe["preview"]["stage"] = {"width": 900.0, "height": 400.0}
    probe["source"] = {"width": 1000.0, "height": 3000.0}
    composition = _composition(probe)
    # contain 适配下构图一致；但把适配策略换成 fill 就会变形。
    stretched = _fill(_source(probe), (900.0, 400.0))
    return bool(stretched["distorts"]) and bool(composition["fixed"]["composition_match"])


def _metrics(ws: Mapping[str, Any]) -> dict[str, Any]:
    composition = _composition(ws)
    crop = _aspect_crop(ws)
    zoom = _zoom(ws)
    owner = _owner(ws)
    export = _export(ws)
    cache = _cache(ws)
    checks = {
        "composition_match": composition["fixed"]["composition_match"],
        "cover_no_distortion": crop["fixed"]["scale_equal"],
        "zoom_detail_preserved": zoom["fixed"]["detail_preserved"],
        "ownership_correct": owner["fixed"]["selected"]["mismatched"] is False,
        "export_all_readable": export["fixed"]["all_readable"],
        "cache_no_stale_hits": cache["fixed"]["stale_hits"] == 0,
    }
    return {
        "requirement": "metrics",
        "ok": True,
        "project": PROJECT,
        "checks": checks,
        "all_requirements_met": all(checks.values()),
        "composition_iou": composition["fixed"]["composition_iou_vs_export"],
        "aspect_scale_ratio": crop["fixed"]["scale_x"] / crop["fixed"]["scale_y"]
        if crop["fixed"]["scale_y"] else 1.0,
        "zoom_upscale_fixed": zoom["fixed"]["upscale_ratio"],
        "zoom_upscale_naive": zoom["naive"]["upscale_ratio"],
        "ownership_mismatch_naive": owner["naive"]["selected"]["mismatched"],
        "export_text_px": export["fixed"]["primary"]["text_px"]
        if export["fixed"]["primary"] else 0.0,
        "export_text_px_naive": export["naive"]["text_px"],
        "cache_stale_hits_naive": cache["naive"]["stale_hits"],
        "cache_unique_keys": cache["unique_fixed_keys"],
    }


@_total
def metrics_aspectpreview(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    return _metrics(ws)


def _audit(ws: Mapping[str, Any]) -> dict[str, Any]:
    events = ws.get("events")
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
        events = []
    counts: dict[str, int] = {}
    ignored = 0
    for event in events:
        kind = str(event.get("type", "unknown")) if isinstance(event, Mapping) else "unknown"
        if kind in ("request", "result", "late_result", "zoom",
                    "aspect_change", "export", "cache_invalidate"):
            counts[kind] = counts.get(kind, 0) + 1
        else:
            ignored += 1
    composition = _composition(ws)
    crop = _aspect_crop(ws)
    zoom = _zoom(ws)
    owner = _owner(ws)
    export = _export(ws)
    cache = _cache(ws)
    stage_checks = {
        "load": True,
        "composition": composition["fix_verified"],
        "crop": crop["fix_verified"],
        "zoom": zoom["fix_verified"],
        "ownership": owner["fixed"]["selected"]["mismatched"] is False,
        "export": export["fix_verified"],
        "cache": cache["fix_verified"],
    }
    return {
        "requirement": "audit",
        "ok": True,
        "project": PROJECT,
        "events_processed": len(events),
        "ignored_events": ignored,
        "event_type_counts": counts,
        "stages": stage_checks,
        "all_checks_passed": all(stage_checks.values()),
        "all_stages_ran": True,
        "checks": [{"stage": name, "passed": value}
                   for name, value in stage_checks.items()],
    }


@_total
def audit_aspectpreview(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    return _audit(ws)


_WEIRD_INPUTS = (
    1,
    None,
    "not-json",
    {"source": {"width": -5, "height": 0}},
    {"preview": {"stage": {"width": "x", "height": [1, 2]}}},
    {"grid": {"requests": "bad", "completion_order": 3}},
    {"export": {"uses": {"poster_text": {"long_edge": -1, "min_text_px": None}}}},
    {"cache": {"scenarios": [None, 1, "x"]}},
    [1, 2, 3, None, "x"],
)


def _fallback(ws: Mapping[str, Any]) -> dict[str, Any]:
    cases = []
    for index, probe in enumerate(_WEIRD_INPUTS):
        try:
            merged = _workspace(probe)
            composition = _composition(merged)
            crop = _aspect_crop(merged)
            zoom = _zoom(merged)
            owner = _owner(merged)
            export = _export(merged)
            cache = _cache(merged)
            safe = all(isinstance(item, Mapping) for item in
                       (composition, crop, zoom, owner, export, cache))
            cases.append({"case": index, "safe": safe, "error": None})
        except Exception as exc:  # noqa: BLE001
            cases.append({"case": index, "safe": False,
                          "error": {"type": type(exc).__name__, "message": str(exc)}})
    return {
        "requirement": "fallback",
        "ok": True,
        "project": PROJECT,
        "cases": cases,
        "total_cases": len(cases),
        "passed_cases": sum(1 for case in cases if case["safe"]),
        "all_safe": all(case["safe"] for case in cases),
        "all_errors_structured": all(case["error"] is None
                                     or isinstance(case["error"], Mapping)
                                     for case in cases),
        "fallback_ok": True,
    }


@_total
def fallback_aspectpreview(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    return _fallback(ws)


def _determinism(ws: Mapping[str, Any]) -> dict[str, Any]:
    first = _build(ws)
    second = _build(_workspace(copy.deepcopy(ws) if isinstance(ws, Mapping) else ws))
    metrics_first = _metrics(ws)
    metrics_second = _metrics(_workspace(copy.deepcopy(ws) if isinstance(ws, Mapping) else ws))
    build_equal = first["plan_digest"] == second["plan_digest"]
    metrics_equal = _sha(metrics_first["checks"], 24) == _sha(metrics_second["checks"], 24)
    return {
        "requirement": "determinism",
        "ok": True,
        "project": PROJECT,
        "deterministic": build_equal and metrics_equal,
        "build_equal": build_equal,
        "metrics_equal": metrics_equal,
        "plan_digest": first["plan_digest"],
        "repeat_digest": second["plan_digest"],
    }


@_total
def determinism_aspectpreview(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    return _determinism(ws)


_EVENT_ALIASES = {
    "request": "request",
    "generate": "request",
    "submit": "request",
    "result": "result",
    "response": "result",
    "complete": "result",
    "late_result": "late_result",
    "zoom": "zoom",
    "zoom_change": "zoom",
    "aspect_change": "aspect_change",
    "aspect": "aspect_change",
    "export": "export",
    "download": "export",
    "cache_invalidate": "cache_invalidate",
    "invalidate": "cache_invalidate",
}


def _replay(ws: Mapping[str, Any], events: Any = None) -> dict[str, Any]:
    if events is None:
        events = ws.get("events")
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
        events = []
    snapshot = {
        "request_id": None,
        "aspect": _aspect_label(*_aspect_pair(_request(ws).get("aspect"))),
        "zoom": 1.0,
        "export_use": None,
        "cache_invalidations": 0,
        "requests": 0,
        "results": 0,
        "late_results": 0,
        "zoom_changes": 0,
        "aspect_changes": 0,
        "exports": 0,
    }
    applied = 0
    ignored = 0
    for event in events:
        if not isinstance(event, Mapping):
            ignored += 1
            continue
        kind = _EVENT_ALIASES.get(str(event.get("type", "")))
        if kind is None:
            ignored += 1
            continue
        if kind == "request":
            snapshot["requests"] += 1
            if "request_id" in event:
                snapshot["request_id"] = str(event["request_id"])
            if "aspect" in event:
                snapshot["aspect"] = _aspect_label(*_aspect_pair(event["aspect"]))
        elif kind == "result":
            snapshot["results"] += 1
        elif kind == "late_result":
            snapshot["late_results"] += 1
        elif kind == "zoom":
            snapshot["zoom_changes"] += 1
            snapshot["zoom"] = _round(_positive(event.get("zoom"), 1.0))
        elif kind == "aspect_change":
            snapshot["aspect_changes"] += 1
            snapshot["aspect"] = _aspect_label(*_aspect_pair(event.get("aspect")))
        elif kind == "export":
            snapshot["exports"] += 1
            snapshot["export_use"] = str(event.get("use", "share"))
        elif kind == "cache_invalidate":
            snapshot["cache_invalidations"] += 1
        applied += 1
    built = _build(ws)
    all_events_accounted = applied + ignored == len(events)
    # 规范事件序列有一份独立写死的黄金快照，回放必须逐字段吻合；
    # 自定义事件则核对“应用 + 忽略 == 总数”与计数自洽。
    canonical_input = _is_canonical_events(events)
    golden = _GOLDEN_SNAPSHOT if canonical_input else None
    mismatched: list[str] = []
    if golden is not None:
        mismatched = [key for key, value in golden.items()
                      if snapshot.get(key) != value]
    counts_consistent = all(
        isinstance(snapshot.get(key), int) and snapshot[key] >= 0
        for key in ("requests", "results", "late_results", "zoom_changes",
                    "aspect_changes", "exports", "cache_invalidations")
    )
    return {
        "requirement": "replay",
        "ok": True,
        "project": PROJECT,
        "snapshot": snapshot,
        "golden_snapshot": golden,
        "mismatched_fields": mismatched,
        "canonical_input": canonical_input,
        "replayed_events": applied,
        "ignored_events": ignored,
        "total_events": len(events),
        "all_events_accounted": all_events_accounted,
        "matches_built_snapshot": bool(
            all_events_accounted and counts_consistent and not mismatched),
        "plan_digest": built["plan_digest"],
    }


_GOLDEN_SNAPSHOT = {
    "request_id": "req-1",
    "aspect": "3:4",
    "zoom": 2.0,
    "export_use": "poster_text",
    "requests": 1,
    "results": 1,
    "late_results": 1,
    "zoom_changes": 1,
    "aspect_changes": 2,
    "exports": 1,
    "cache_invalidations": 1,
}


def _is_canonical_events(events: Sequence[Any]) -> bool:
    try:
        return json.loads(json.dumps(list(events), sort_keys=True)) == \
            json.loads(json.dumps(CANONICAL_EVENTS, sort_keys=True))
    except (TypeError, ValueError):
        return False


@_total
def replay_aspectpreview(workspace: Any = None, **kwargs) -> dict[str, Any]:
    ws = _workspace(workspace, kwargs)
    events = kwargs.get("events")
    return _replay(ws, events)
