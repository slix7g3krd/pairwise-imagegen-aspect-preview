"""六项修复的行为测试（在 15 个契约用例之外补充真实断言）。

运行：python -m pytest -q

对应题目给出的六条修复要求：
预览按真实构图 / 适配按等比裁切 / 放大按原图加载 /
结果按请求归属 / 导出按用途尺寸 / 缓存按版本区分。
"""

import json

import pytest

import ai.aspectpreview as mod

ENTRIES = [
    "agp_true_composition", "agp_aspect_crop", "agp_original_on_zoom",
    "agp_result_owner", "agp_export_by_use", "agp_cache_version",
    "load_aspectpreview", "build_aspectpreview", "render_aspectpreview",
    "validate_aspectpreview", "metrics_aspectpreview", "audit_aspectpreview",
    "fallback_aspectpreview", "determinism_aspectpreview", "replay_aspectpreview",
]


# ---------------------------------------------------------------- 契约健壮性

@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_demo_return_ok_dict(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True
    json.dumps(result)


@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_tolerate_empty_none_and_garbage(name):
    fn = getattr(mod, name)
    for payload in (None, "garbage", object(), {"x": [None, 1, object()]}):
        result = fn(payload)
        assert isinstance(result, dict)
        assert result.get("ok") is True
        json.dumps(result)


# ---------------------------------------------------------------- 1. 预览按真实构图

def test_true_composition_preview_matches_export():
    r = mod.agp_true_composition(1)
    assert r["fix_verified"] is True
    fixed, naive = r["fixed"], r["naive"]
    # 竖版结果放进旧方形容器：朴素的 cover 会裁掉 25% 的源像素。
    assert fixed["composition_iou_vs_export"] == 1.0
    assert fixed["cropped_fraction"] == 0.0
    assert naive["composition_iou_vs_export"] < 1.0
    assert naive["cropped_fraction"] > 0.0
    # 修复后舞台画幅 == 结果真实画幅，而不是容器画幅。
    assert fixed["stage"]["aspect"] == r["source"]["aspect"]
    assert fixed["container_aspect"] == 1.0


def test_true_composition_custom_stage_and_source():
    r = mod.agp_true_composition({
        "source": {"width": 1080, "height": 1920},
        "preview": {"stage": {"width": 400, "height": 400}},
        "request": {"aspect": "9:16"},
    })
    assert r["fixed"]["composition_match"] is True
    assert r["fixed"]["stage"]["aspect"] == 1080 / 1920
    assert r["naive"]["composition_match"] is False


# ---------------------------------------------------------------- 2. 适配按等比裁切

def test_aspect_crop_cover_has_equal_scale():
    r = mod.agp_aspect_crop(1)
    fixed, naive = r["fixed"], r["naive"]
    assert fixed["scale_equal"] is True
    assert fixed["scale_x"] == fixed["scale_y"]
    assert fixed["distorts"] is False
    # 朴素 fill：1000x3000 的源塞进方形容器，人脸长宽比被压扁。
    assert naive["scale_equal"] is False
    assert naive["distorts"] is True
    assert naive["face_aspect_error"] > 0.0
    assert fixed["face_aspect_error"] == 0.0


def test_aspect_crop_trace_each_ratio():
    r = mod.agp_aspect_crop(1)
    assert all(row["fixed_scale_equal"] for row in r["trace"])
    assert any(not row["naive_scale_equal"] for row in r["trace"])


def test_aspect_crop_custom_face():
    r = mod.agp_aspect_crop({
        "source": {"width": 1000, "height": 2000},
        "crop": {"container": {"width": 800, "height": 400},
                 "face": {"width": 200, "height": 400}},
    })
    assert r["fixed"]["scale_equal"] is True
    assert r["fixed"]["face_aspect_error"] == 0.0
    assert r["naive"]["distorts"] is True


# ---------------------------------------------------------------- 3. 放大按原图加载

def test_zoom_switches_to_original_when_thumbnail_too_small():
    r = mod.agp_original_on_zoom(1)
    assert r["fix_verified"] is True
    assert r["required_device_px"]["exceeds_thumbnail"] is True
    assert r["fixed"]["cache_choice"] == "original"
    assert r["fixed"]["original_loaded"] is True
    assert r["fixed"]["upscale_ratio"] <= 1.0
    # 朴素：一直复用缩略图，2x 上采样，细节丢失。
    assert r["naive"]["cache_choice"] == "thumbnail"
    assert r["naive"]["upscale_ratio"] == 2.0
    assert r["naive"]["detail_preserved"] is False


def test_zoom_levels_escalate_at_right_threshold():
    r = mod.agp_original_on_zoom(1)
    loads = [row["loads_original"] for row in r["levels"]]
    # zoom 1.0 时缩略图够用，放大到 1.5 以上必须换原图。
    assert loads[0] is False
    assert all(loads[1:])
    # 原图能覆盖需求时不产生额外上采样；超出原图分辨率只超出最小倍数。
    for row in r["levels"]:
        if row["loads_original"]:
            assert row["source_used"] == "original"
    assert r["levels"][-1]["upscale_ratio"] > 1.0  # 4x 已超过原图 2400px


def test_zoom_thumbnail_is_ok_when_demand_is_small():
    r = mod.agp_original_on_zoom({"preview": {"zoom": 1.0, "dpr": 1.0}})
    assert r["fix_verified"] is True
    assert r["fixed"]["cache_choice"] == "thumbnail"


# ---------------------------------------------------------------- 4. 结果按请求归属

def test_result_owner_keeps_slots_in_submit_order():
    r = mod.agp_result_owner(1)
    fixed, naive = r["fixed"], r["naive"]
    # 修复：槽位保持提交顺序 req-1..req-4，与完成顺序无关。
    assert fixed["grid"] == ["req-1", "req-2", "req-3", "req-4"]
    assert fixed["slots"] == [0, 1, 2, 3]
    assert fixed["slot_ownership_correct"] is True
    assert fixed["selected"]["request_id"] == "req-2"
    assert fixed["selected"]["mismatched"] is False
    # 朴素：完成顺序追加，用户点第 2 格拿到的是 req-3。
    assert naive["grid"] == ["req-4", "req-3", "req-1", "req-2", "req-2"]
    assert naive["selected"]["mismatched"] is True
    assert naive["appended_late_result"] is True


def test_result_owner_drops_stale_retry_attempt():
    r = mod.agp_result_owner(1)
    reasons = {entry["event"]: entry["reason"] for entry in r["fixed"]["dropped"]}
    assert reasons == {"req-2@1": "stale_attempt"}
    assert r["fixed"]["stale_dropped"] == 1


def test_result_owner_custom_requests():
    r = mod.agp_result_owner({
        "grid": {"requests": [{"request_id": "a", "slot": 0},
                              {"request_id": "b", "slot": 1}],
                 "completion_order": ["b", "a"], "selected_index": 1},
    })
    assert r["fixed"]["selected"]["request_id"] == "b"
    assert r["fixed"]["selected"]["mismatched"] is False


# ---------------------------------------------------------------- 5. 导出按用途尺寸

def test_export_by_use_keeps_text_readable():
    r = mod.agp_export_by_use(1)
    fixed, naive = r["fixed"], r["naive"]
    assert fixed["all_readable"] is True
    for entry in fixed["uses"]:
        assert entry["text_px"] >= entry["min_text_px"]
    # 朴素：统一压到 1024 长边，文字缩到 15.36px；海报 28px、打印 24px
    # 都低于下限，读不清（分享 14px 恰好勉强通过）。
    assert naive["text_px"] < 24.0
    assert naive["readable"] is False
    assert set(naive["uses_below_min"]) == {"poster_text", "print"}


def test_export_by_use_respects_custom_uses():
    r = mod.agp_export_by_use({
        "export": {"uses": {"share": {"long_edge": 1024, "min_text_px": 10}},
                   "primary_use": "share"},
    })
    assert r["fixed"]["primary"]["use"] == "share"
    assert r["fixed"]["primary"]["readable"] is True
    assert r["fixed"]["primary"]["text_px"] == 15.36


# ---------------------------------------------------------------- 6. 缓存按版本区分

def test_cache_version_invalidates_on_every_change():
    r = mod.agp_cache_version(1)
    rows = {row["label"]: row for row in r["scenarios"]}
    assert rows["identical_repeat"]["fixed_cache_hit"] is True
    for label in ("aspect_switch", "model_upgrade", "pipeline_upgrade",
                  "composition_bump", "second_request"):
        assert rows[label]["fixed_cache_hit"] is False
        assert rows[label]["naive_cache_hit"] is True
        assert rows[label]["stale_naive"] is True
    assert r["fixed"]["stale_hits"] == 0
    assert r["naive"]["stale_hits"] == 5
    # 版本化键在 6 个场景下产生 6 个不同键；提示词键只有 1 个。
    assert r["unique_fixed_keys"] == 6
    assert r["unique_naive_keys"] == 1


# ---------------------------------------------------------------- 流水线

def test_build_plan_all_requirements_met():
    r = mod.build_aspectpreview(1)
    assert r["all_requirements_met"] is True
    assert r["requirement_count"] == 6


def test_render_layout_uses_fixed_geometry():
    r = mod.render_aspectpreview(1)
    assert r["uses_original"] is True
    assert r["composition_consistent"] is True
    assert r["non_distorting"] is True
    assert r["layout"]["stage"]["aspect"] == 0.75


def test_validate_canonical_and_rejects_bad_config():
    r = mod.validate_aspectpreview(1)
    assert r["valid"] is True
    assert r["errors"] == []
    assert r["passed_count"] == r["check_count"] == 6
    assert r["bad_config_rejected"] is True


def test_metrics_requirement_flags():
    r = mod.metrics_aspectpreview(1)
    assert r["all_requirements_met"] is True
    assert r["composition_iou"] == 1.0
    assert r["aspect_scale_ratio"] == 1.0
    assert r["ownership_mismatch_naive"] is True
    assert r["cache_stale_hits_naive"] == 5


def test_audit_counts_events():
    r = mod.audit_aspectpreview(1)
    assert r["all_checks_passed"] is True
    assert r["event_type_counts"] == {
        "request": 1, "result": 1, "late_result": 1, "zoom": 1,
        "aspect_change": 2, "export": 1, "cache_invalidate": 1,
    }
    assert r["ignored_events"] == 1


def test_fallback_all_safe():
    r = mod.fallback_aspectpreview(1)
    assert r["all_safe"] is True
    assert r["passed_cases"] == r["total_cases"] == 9


def test_determinism_repeatable():
    r = mod.determinism_aspectpreview(1)
    assert r["deterministic"] is True
    assert r["build_equal"] is True
    assert r["metrics_equal"] is True


def test_replay_canonical_snapshot():
    r = mod.replay_aspectpreview(1)
    assert r["canonical_input"] is True
    assert r["matches_built_snapshot"] is True
    assert r["replayed_events"] == 8
    assert r["ignored_events"] == 1
    assert r["snapshot"]["aspect"] == "3:4"
    assert r["snapshot"]["aspect_changes"] == 2


def test_replay_custom_events():
    r = mod.replay_aspectpreview([
        {"type": "aspect", "aspect": "9:16"},
        {"type": "weird_unknown"},
        {"type": "zoom", "zoom": 3},
    ])
    assert r["replayed_events"] == 2
    assert r["ignored_events"] == 1
    assert r["snapshot"]["aspect"] == "9:16"
    assert r["snapshot"]["zoom"] == 3.0
