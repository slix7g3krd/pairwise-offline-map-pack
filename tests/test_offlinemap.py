import pytest
import mobile.offlinemap as mod

CASES = [
    ("ofm_pack_index", (1,)),
    ("ofm_nav_protect", (1,)),
    ("ofm_old_pack_clean", (1,)),
    ("ofm_local_search", (1,)),
    ("ofm_network_policy", (1,)),
    ("ofm_pack_integrity", (1,)),
    ("load_offlinemap", (1,)),
    ("build_offlinemap", (1,)),
    ("render_offlinemap", (1,)),
    ("validate_offlinemap", (1,)),
    ("metrics_offlinemap", (1,)),
    ("audit_offlinemap", (1,)),
    ("fallback_offlinemap", (1,)),
    ("determinism_offlinemap", (1,)),
    ("replay_offlinemap", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
