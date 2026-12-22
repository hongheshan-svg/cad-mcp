import asyncio
import base64
import hashlib

import pytest
from pydantic import ValidationError

from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.gateway.step_change import balance_pair
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.step_pair import _bounds
from cadmcp.paired_span import PairedSpan
from test_guide_travel import box


@pytest.fixture
def pair(svc, monkeypatch):
    pytest.importorskip("OCP")
    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Pair")
    bodies = dict(Left=box(0, 0, 0, 10, 6, 1), Right=box(10, 0, 0, 10, 6, 1),
                  A=box(8, 3, 1, 1, 1, 1), B=box(11, 3, 1, 1, 1, 1),
                  Center=box(9, 3, -1, 2, 1, 1), Stop=box(13, 3, -2, 1, 1, 1.5))
    _, raw = _roundtrip(bodies)
    path = svc._session().work/"pair.step"
    path.write_bytes(raw)
    return PairedSpan(basis="fixture", scene=dict(file=str(path), sha256=hashlib.sha256(raw).hexdigest()),
                      bounds_mm={k: _bounds(v) for k, v in bodies.items()}, axis="X",
                      low=dict(body="Left", station_mm=5., guard_mm=1., following=["A"]),
                      high=dict(body="Right", station_mm=15., guard_mm=1., following=["B"]),
                      center_followers=["Center"], low_length_mm=12., separation_mm=1., export_trial=True)


def test_compare_original_single_and_joined(svc, pair):
    result = asyncio.run(server.mcp.call_tool("cad_balance_span_pair", dict(
        request=pair.model_dump(mode="json")))).structured_content
    assert result["ok"] and result["final_stage"] == "reopened"
    assert result["layout"]["trial_lengths_mm"] == pytest.approx([12, 7])
    assert result["layout"]["measured_gap_mm"]["reopened"] == pytest.approx(1)
    assert result["shifts_mm"] == pytest.approx(dict(A=2, B=3, Center=2.5))
    assert result["fixed"] == ["Stop"] and result["pair_count"] == 15
    rows = {tuple(row["pair"]): row["stages"] for row in result["pairs"]}
    panels = rows["Left", "Right"]
    assert panels["original"]["state"] == "contact"
    assert panels["single"]["volume_mm3"] == pytest.approx(12)
    assert panels["reopened"]["gap_mm"] == pytest.approx(1)
    assert rows["Center", "Stop"]["balanced"]["change"] == "new_overlap"
    assert result["remaining_overlaps"] == 1 and not result["production_release"]
    trial = result["trial"]
    assert hashlib.sha256(base64.b64decode(trial["step_base64"])).hexdigest() == trial["sha256"]


def test_cut_separate_from_resize(svc, pair):
    low = pair.low.model_dump()
    low["reliefs"] = [dict(name="Slot", operation="remove",
                           tool=dict(shape="box", lower_mm=[2, 1, -1], upper_mm=[4, 2, 3]))]
    req = PairedSpan(**{**pair.model_dump(), "low": low, "export_trial": False})
    out = balance_pair(svc.policy, req)
    assert out["final_stage"] == "relieved"
    assert out["replay"][-1]["volume_delta_mm3"] == pytest.approx(-2)
    assert out["changes"]["Left"]["volume_delta_mm3"] == pytest.approx(10)
    assert out["trial"] is None
    low["reliefs"][0]["operation"] = "add"
    with pytest.raises(ValidationError):
        PairedSpan(**{**pair.model_dump(), "low": low})


def test_reject_wrong_bindings_or_impossible_plan(svc, pair):
    with pytest.raises(ValidationError):
        PairedSpan(**{**pair.model_dump(), "center_followers": ["A"]})
    pair.low_length_mm = 19
    with pytest.raises(CadError, match="no space"):
        balance_pair(svc.policy, pair)
    pair.bounds_mm["Right"] = pair.bounds_mm["Left"]
    with pytest.raises(CadError, match="uniquely"):
        balance_pair(svc.policy, pair)
    pair.scene.sha256 = "0"*64
    with pytest.raises(CadError, match="digest"):
        balance_pair(svc.policy, pair)
