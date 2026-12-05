import pytest
import web.celledit as mod

CASES = [
    ("ced_blur_save", (1,)),
    ("ced_validate_block", (1,)),
    ("ced_switch_commit", (1,)),
    ("ced_paste_split", (1,)),
    ("ced_undo_step", (1,)),
    ("ced_active_cell", (1,)),
    ("load_celledit", (1,)),
    ("build_celledit", (1,)),
    ("render_celledit", (1,)),
    ("validate_celledit", (1,)),
    ("metrics_celledit", (1,)),
    ("audit_celledit", (1,)),
    ("fallback_celledit", (1,)),
    ("determinism_celledit", (1,)),
    ("replay_celledit", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
