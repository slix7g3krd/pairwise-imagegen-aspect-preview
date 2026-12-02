import pytest
import ai.aspectpreview as mod

CASES = [
    ("agp_true_composition", (1,)),
    ("agp_aspect_crop", (1,)),
    ("agp_original_on_zoom", (1,)),
    ("agp_result_owner", (1,)),
    ("agp_export_by_use", (1,)),
    ("agp_cache_version", (1,)),
    ("load_aspectpreview", (1,)),
    ("build_aspectpreview", (1,)),
    ("render_aspectpreview", (1,)),
    ("validate_aspectpreview", (1,)),
    ("metrics_aspectpreview", (1,)),
    ("audit_aspectpreview", (1,)),
    ("fallback_aspectpreview", (1,)),
    ("determinism_aspectpreview", (1,)),
    ("replay_aspectpreview", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
