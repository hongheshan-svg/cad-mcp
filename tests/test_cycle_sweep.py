import math
from xml.etree import ElementTree

import pytest

from cadmcp.ir import AssemblySpec, DrawingSpec
from cadmcp.learn.gap_section import _frame
from cadmcp.translation_cycle import plan_translation_cycle
from test_cycle_solids import export
from test_translation_cycle import example


def fixture(tmp_path):
    q, s = example(tmp_path, dict(A=[0]*3, B=[1, 0, 0], C=[1.1, 0, 0], D=[0, 5, 0]),
                   dict(A=[-2, 0, 0], B=[0]*3, C=[0]*3, D=[-2, 0, 0]), gap=.5)
    q["groups"] = dict(Part=["A", "D"], Fixed=["B", "C"])
    q["stages"][0]["end_mm"] = dict(Part=[-2, 0, 0], Fixed=[0]*3)
    q["sweep"] = dict(stage="move", resolution_mm=.03125, distance_error_mm=.01,
                      trial=dict(prefix="Demo", revision="T1"))
    return q, s


def sweep(q, s, load=None):
    return plan_translation_cycle(q, s, load)["stages"]["move"]["sweep"]


def test_discovery_margin_and_stationary_start(tmp_path):
    q, s = fixture(tmp_path)
    s["part_bounds_mm"]["C"] = [[1.505, 0, 0, 2.505, 1, 1]]
    stage = plan_translation_cycle(q, s)["stages"]["move"]
    assert len(stage["issues"]) == 1
    r = stage["sweep"]
    assert r["status"] == "needs_exports" and r["common_tail"] is None
    assert r["candidate_pairs"] == [["A", "B"], ["A", "C"]]
    assert len(r["missing_exports"]) == 3 and "trial" not in r
    q["stages"][0]["end_mm"]["Fixed"] = [1, 0, 0]
    with pytest.raises(ValueError, match="exactly one"):
        sweep(q, s)


def test_all_instances_including_uncrowded_mover_and_limiting_pair(tmp_path):
    q, s = fixture(tmp_path)
    read = []

    def load(ref):
        read.append(ref.step)
        return (tmp_path/ref.step).read_bytes()

    q["sweep"]["exports"] = [export(tmp_path, k) for k in "AB"]
    assert sweep(q, s, load)["status"] == "needs_exports" and not read
    q["sweep"]["exports"].append(export(tmp_path, "C"))
    q["sweep"]["sections"] = True
    q["sweep"]["trial"]["revision"] = "<T1>&"
    r = sweep(q, s, load)
    assert len(read) == 3 and r["status"] == "below_clearance"
    tail = r["common_tail"]
    assert tail["limiting_pairs"] == [["A", "B"]] and tail["lower_mm"] >= .5
    assert -.545 < tail["moving_offset_mm"][0] <= -.51
    assert r["pairs"][0]["sections"]["Start"]["status"] == "no_positive_witness"
    cut = r["pairs"][0]["sections"]["End"]
    assert cut["status"] == "review" and math.dist(*cut["witness_uv_mm"]) == pytest.approx(2.)
    for p, uv in zip(r["pairs"][0]["samples"][-1]["nearest_points_mm"], cut["witness_uv_mm"]):
        assert [x+uv[0]*u+uv[1]*v for x, u, v in zip(cut["origin_mm"], cut["u"], cut["v"])] == pytest.approx(p)
    trial = r["trial"]
    sheet, = trial["section_sheets"]
    svg = ElementTree.fromstring(sheet["svg"])
    assert svg.attrib["width"] == "420mm" and sheet["designer"] == "AI"
    text = "".join(svg.itertext())
    assert "no_positive_witness" in text and "<T1>&" in text and "禁止投产" in text
    assert "Member1" in text and "Member3" in text and "设计    AI" in text
    assert set(trial["occurrences"].values()) == set("ABCD")
    for key, item in trial["poses"].items():
        assert DrawingSpec(**item["drawing"]).title_block["designer"] == "AI"
        for member in AssemblySpec(**item["assembly"]).components:
            path = trial["occurrences"][member.id]
            if path in "AD":
                assert member.place.offset[0] == -2*item["progress"]
            if key == "Tail" and path == "A":
                assert list(member.place.offset) == tail["moving_offset_mm"]
    q["sweep"]["sample_limit"] = 3
    assert sweep(q, s, load)["common_tail"] is None


def test_no_candidates_and_excess_exports(tmp_path):
    q, s = fixture(tmp_path)
    q["stages"].insert(0, dict(name="Before", end_mm=dict(Part=[-1, 0, 0], Fixed=[0]*3)))
    r = sweep(q, s)
    assert r["status"] == "no_box_candidates" and "trial" not in r
    q["sweep"]["exports"] = [export(tmp_path, "A")]
    with pytest.raises(ValueError, match="unexpected STEP"):
        sweep(q, s)


def test_repeated_definition_still_checks_both_placements(tmp_path):
    q, s = fixture(tmp_path)
    for nodes in (s["native"], s["locations"]):
        b, c = [node for node in nodes if node["path"] in (["B"], ["C"])]
        c["definition"] = b["definition"]
    s["native_sha256"].pop(str(tmp_path/"C.SLDPRT"))
    assert len(sweep(q, s)["missing_exports"]) == 2
    q["sweep"]["exports"] = [export(tmp_path, k) for k in "AB"]
    reads = []

    def load(ref):
        reads.append(ref.step)
        return (tmp_path/ref.step).read_bytes()

    r = sweep(q, s, load)
    assert len(reads) == 2
    assert [row["samples"][-1]["distance_mm"] for row in r["pairs"]] == pytest.approx([2., 2.1])
    assert len(r["trial"]["sources"]) == 3
    assert len(r["trial"]["poses"]["End"]["assembly"]["components"]) == 4


@pytest.mark.parametrize("vector", [[1., 2., -3.], [0., 1., 2.], [-3., 0., 0.]])
def test_section_contains_the_true_gap(vector):
    n, u, v = _frame([[0]*3, vector])
    assert [math.hypot(*a) for a in [n, u, v]] == pytest.approx([1.]*3)
    assert sum(x*y for x, y in zip(n, vector)) == pytest.approx(0)
    assert sum(x*y for x, y in zip(u, v)) == pytest.approx(0)
