#!/usr/bin/env python3
"""生成比例与预览一致：六项修复的端到端行为自检（纯标准库，不依赖 pytest）。

逐条验证题目中的六个症状对应的修复机制，并检查九个生命周期入口。
运行：
    python3 verify_behaviors.py
    python3 -I verify_behaviors.py   # 隔离模式同样可跑
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import ai.aspectpreview as mod  # noqa: E402

failures: list[str] = []
passed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed
    if cond:
        passed += 1
        print(f"[PASS] {name} {detail}")
    else:
        failures.append(name)
        print(f"[FAIL] {name} {detail}")


ENTRIES = [
    "agp_true_composition", "agp_aspect_crop", "agp_original_on_zoom",
    "agp_result_owner", "agp_export_by_use", "agp_cache_version",
    "load_aspectpreview", "build_aspectpreview", "render_aspectpreview",
    "validate_aspectpreview", "metrics_aspectpreview", "audit_aspectpreview",
    "fallback_aspectpreview", "determinism_aspectpreview", "replay_aspectpreview",
]

# 0. 入口契约：f(1) 与脏输入都返回 ok-dict，且可 JSON 序列化。
for name in ENTRIES:
    fn = getattr(mod, name)
    result = fn(1)
    check(f"{name}(1) ok-dict", isinstance(result, dict) and result.get("ok") is True,
          str(result.get("error", ""))[:80])
    json.dumps(result)
    for payload in (None, "garbage", [1, None], {"x": object()}):
        result = fn(payload)
        good = isinstance(result, dict) and result.get("ok") is True
        check(f"{name} tolerates {type(payload).__name__}", good)
        json.dumps(result)

# 1. 预览按真实构图
r = mod.agp_true_composition(1)
check("composition fix verified", r["fix_verified"] is True)
check("composition preview iou == 1", r["fixed"]["composition_iou_vs_export"] == 1.0,
      str(r["fixed"]["composition_iou_vs_export"]))
check("composition preview crops nothing", r["fixed"]["cropped_fraction"] == 0.0)
check("composition naive square container crops 25%",
      r["naive"]["cropped_fraction"] == 0.25,
      str(r["naive"]["cropped_fraction"]))
check("composition stage aspect == source aspect",
      r["fixed"]["stage"]["aspect"] == r["source"]["aspect"])
r2 = mod.agp_true_composition({
    "source": {"width": 1080, "height": 1920},
    "preview": {"stage": {"width": 400, "height": 400}},
    "request": {"aspect": "9:16"},
})
check("composition custom 9:16 stage aspect", r2["fixed"]["stage"]["aspect"] == 0.5625)
check("composition custom matches", r2["fixed"]["composition_match"] is True)

# 2. 适配按等比裁切
c = mod.agp_aspect_crop(1)
check("crop cover scale equal", c["fixed"]["scale_equal"] is True
      and c["fixed"]["scale_x"] == c["fixed"]["scale_y"])
check("crop fill distorts", c["naive"]["distorts"] is True
      and c["naive"]["scale_equal"] is False)
check("crop fixed face aspect error 0", c["fixed"]["face_aspect_error"] == 0.0)
check("crop naive face squashed", c["naive"]["face_aspect_error"] > 0.1,
      str(c["naive"]["face_aspect_error"]))
check("crop trace fixed equal for every ratio",
      all(row["fixed_scale_equal"] for row in c["trace"]))
check("crop trace naive distorts on non-square ratios",
      any(not row["naive_scale_equal"] for row in c["trace"]))

# 3. 放大按原图加载
z = mod.agp_original_on_zoom(1)
check("zoom demand exceeds thumbnail", z["required_device_px"]["exceeds_thumbnail"] is True)
check("zoom fixed loads original", z["fixed"]["original_loaded"] is True
      and z["fixed"]["cache_choice"] == "original")
check("zoom fixed detail preserved", z["fixed"]["detail_preserved"] is True)
check("zoom naive keeps thumbnail", z["naive"]["cache_choice"] == "thumbnail")
check("zoom naive upsamples 2x", z["naive"]["upscale_ratio"] == 2.0)
check("zoom naive detail lost", z["naive"]["detail_preserved"] is False)
check("zoom low demand stays on thumbnail",
      mod.agp_original_on_zoom({"preview": {"zoom": 1.0, "dpr": 1.0}})
      ["fixed"]["cache_choice"] == "thumbnail")

# 4. 结果按请求归属
o = mod.agp_result_owner(1)
check("owner grid keeps submit order",
      o["fixed"]["grid"] == ["req-1", "req-2", "req-3", "req-4"], str(o["fixed"]["grid"]))
check("owner selected req-2 at index 1",
      o["fixed"]["selected"]["request_id"] == "req-2"
      and o["fixed"]["selected"]["mismatched"] is False)
check("owner naive append order mismatches",
      o["naive"]["selected"]["mismatched"] is True
      and o["naive"]["grid"] == ["req-4", "req-3", "req-1", "req-2", "req-2"],
      str(o["naive"]["grid"]))
check("owner stale retry dropped",
      {d["event"]: d["reason"] for d in o["fixed"]["dropped"]}
      == {"req-2@1": "stale_attempt"})

# 5. 导出按用途尺寸
e = mod.agp_export_by_use(1)
check("export fixed all readable", e["fixed"]["all_readable"] is True)
check("export fixed per-use sizes",
      all(entry["text_px"] >= entry["min_text_px"] for entry in e["fixed"]["uses"]))
check("export naive squashes text", e["naive"]["text_px"] == 15.36)
check("export naive unreadable for poster and print",
      set(e["naive"]["uses_below_min"]) == {"poster_text", "print"})

# 6. 缓存按版本区分
k = mod.agp_cache_version(1)
rows = {row["label"]: row for row in k["scenarios"]}
check("cache identical repeat hits", rows["identical_repeat"]["fixed_cache_hit"] is True)
for label in ("aspect_switch", "model_upgrade", "pipeline_upgrade",
              "composition_bump", "second_request"):
    check(f"cache {label} miss under versioned key",
          rows[label]["fixed_cache_hit"] is False)
    check(f"cache {label} stale hit under prompt key",
          rows[label]["naive_cache_hit"] is True)
check("cache fixed zero stale hits", k["fixed"]["stale_hits"] == 0)
check("cache naive 5 stale hits", k["naive"]["stale_hits"] == 5)

# 7. 流水线入口
b = mod.build_aspectpreview(1)
check("build all requirements met", b["all_requirements_met"] is True, str(b["checks"]))

rd = mod.render_aspectpreview(1)
check("render uses original", rd["uses_original"] is True)
check("render composition consistent", rd["composition_consistent"] is True)
check("render non distorting", rd["non_distorting"] is True)

v = mod.validate_aspectpreview(1)
check("validate 6/6 and bad config rejected",
      v["valid"] is True and v["passed_count"] == v["check_count"] == 6
      and v["bad_config_rejected"] is True, str(v["errors"]))

mt = mod.metrics_aspectpreview(1)
check("metrics all requirements met", mt["all_requirements_met"] is True, str(mt["checks"]))
check("metrics composition iou 1", mt["composition_iou"] == 1.0)
check("metrics aspect scale ratio 1", mt["aspect_scale_ratio"] == 1.0)

au = mod.audit_aspectpreview(1)
check("audit all checks passed", au["all_checks_passed"] is True)
check("audit event counts", au["event_type_counts"] == {
    "request": 1, "result": 1, "late_result": 1, "zoom": 1,
    "aspect_change": 2, "export": 1, "cache_invalidate": 1,
}, str(au["event_type_counts"]))
check("audit ignores one unknown event", au["ignored_events"] == 1)

fb = mod.fallback_aspectpreview(1)
check("fallback 9/9 safe", fb["all_safe"] is True
      and fb["passed_cases"] == fb["total_cases"] == 9)

d = mod.determinism_aspectpreview(1)
check("determinism build+metrics equal",
      d["deterministic"] is True and d["build_equal"] is True
      and d["metrics_equal"] is True)

rp = mod.replay_aspectpreview(1)
check("replay canonical matches golden",
      rp["canonical_input"] is True and rp["matches_built_snapshot"] is True
      and rp["mismatched_fields"] == [])
check("replay canonical 8 applied 1 ignored",
      rp["replayed_events"] == 8 and rp["ignored_events"] == 1)
rpc = mod.replay_aspectpreview([
    {"type": "aspect", "aspect": "9:16"},
    {"type": "weird_unknown"},
    {"type": "zoom", "zoom": 3},
])
check("replay custom 2 applied 1 ignored",
      rpc["replayed_events"] == 2 and rpc["ignored_events"] == 1)
check("replay custom aspect .9:16", rpc["snapshot"]["aspect"] == "9:16")

print()
print(f"{'=' * 60}")
print(f"verify_behaviors: {passed} passed, {len(failures)} failed")
sys.exit(0 if not failures else 1)
