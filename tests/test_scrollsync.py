import pytest
import desktop.scrollsync as mod

CASES = [
    ("sws_paragraph_anchor", (1,)),
    ("sws_content_ratio", (1,)),
    ("sws_manual_yield", (1,)),
    ("sws_height_recalc", (1,)),
    ("sws_realign", (1,)),
    ("sws_frame_throttle", (1,)),
    ("load_scrollsync", (1,)),
    ("build_scrollsync", (1,)),
    ("render_scrollsync", (1,)),
    ("validate_scrollsync", (1,)),
    ("metrics_scrollsync", (1,)),
    ("audit_scrollsync", (1,)),
    ("fallback_scrollsync", (1,)),
    ("determinism_scrollsync", (1,)),
    ("replay_scrollsync", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
