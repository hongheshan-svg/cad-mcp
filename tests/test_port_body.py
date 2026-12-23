
import pytest


def test_midplane_cut_does_not_retry_a_failed_feature():
    from types import SimpleNamespace
    from cadmcp.adapters.solidworks.executor import SwExecutor, OpFailed

    calls = []
    ex = object.__new__(SwExecutor)
    ex.model = SimpleNamespace(FeatureManager=SimpleNamespace(FeatureCut4=lambda *args: calls.append(args)))
    ex._select_sketch = lambda _: None
    ex.c = SimpleNamespace(swEndCondMidPlane=6, swEndCondBlind=0)
    with pytest.raises(OpFailed):
        ex.op_extrude_cut("flat", "sk", "mid_plane", 12)
    args, = calls
    assert args[3] == 6 and args[5] == pytest.approx(.012)


def test_port_body_readback_before_save():
    from types import SimpleNamespace
    from cadmcp.adapters.solidworks.executor import SwExecutor, OpFailed

    ex = object.__new__(SwExecutor)
    props = [.001, 0., -.002, 2e-6]
    bodies = [SimpleNamespace(GetMassProperties=lambda density: props)]
    ex.model = SimpleNamespace(GetBodies2=lambda *args: bodies)
    ex._qi = lambda obj, _: obj
    ex._k = lambda _, default: default
    ex.readback = {}
    assert ex.op_verify_port_body(2000, [1, 0, -2])["center_mm"] == [1, 0, -2]
    for vol, center in [(2001, -2), (2000, 2), (float("nan"), -2)]:
        with pytest.raises(OpFailed):
            ex.op_verify_port_body(vol, [1, 0, center])
    bodies.append(bodies[0])
    with pytest.raises(OpFailed, match="one port body"):
        ex.op_verify_port_body(2000, [1, 0, -2])
