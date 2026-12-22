"""No archival data: synthetic positions for stacked THRU and DP callouts."""
from copy import deepcopy

import pytest

from cadmcp.learn.plate_pdf import _aligned_dp, bind_review, compare_text
from cadmcp.learn.step_plate import draft_plate
from test_plate_pdf import sheet
from test_step_shoulders import sample


class Page:
    def __init__(self, bottom="9.75x6.2 DP", *, top="1- Φ5.5 THRU", x=5, y=88, remote=False):
        self.text = sheet(top+"\r\n"+bottom)
        self.positions = {}
        start = len(top)+2
        for i in range(len(top)):
            self.positions[i] = (i*5, 100, i*5+4, 106)
        for j in range(len(bottom)):
            base = y-50 if remote and j > bottom.index("P") else y
            self.positions[start+j] = (x+j*5, base, x+j*5+4, base+6)

    def count_chars(self):
        return len(self.text)

    def get_text_range(self, index, count):
        return self.text[index:index+count]

    def get_charbox(self, index):
        return self.positions[index]


@pytest.fixture
def draft(tmp_path):
    path = tmp_path/"Plate.stp"
    path.write_bytes(sample(plate=True))
    return draft_plate(path, name="Review", material="Q235")


def test_conflicting_diameter_and_depth_reach_part_and_drawing(draft):
    page = Page()
    result = compare_text(draft, "plate", page.text, aligned_seats=_aligned_dp(page))
    assert set(result["issues"]) == {"seat_mm_conflict", "depth_mm_conflict"}
    group, = result["step_seats"]
    assert group["step_minus_pdf_seat_mm"] == .25 and group["step_minus_pdf_depth_mm"] == -.5
    result["pdf_sha256"] = "0"*64
    draft["drawing"]["notes"].extend(["其他技术要求"]*8)
    original = deepcopy(draft["part"]["features"])
    bind_review(draft, result)
    assert draft["part"]["features"] == original
    props = draft["part"]["properties"]
    assert draft["status"] == props["CADMCP_REVIEW"] == "hold"
    for message in ("沉孔直径冲突", "沉孔深度冲突"):
        assert any(message in n and n in props.values() for n in draft["drawing"]["notes"])


@pytest.mark.parametrize("options", [dict(x=110), dict(y=120), dict(y=40), dict(bottom="9.75x6.2 DP 23"),
                                     dict(bottom="9.75x6.2"), dict(top="M5 THRU"), dict(bottom="4x3 DP")])
def test_unrelated_or_ambiguous_dimensions_are_excluded(options):
    assert _aligned_dp(Page(**options)) == []


def test_off_baseline_dimension_not_consumed(draft):
    page = Page("10×5.7 DP 23", top="5.5 THRU", remote=True)
    seats = _aligned_dp(page)
    assert seats[0]["text"] == ["5.5 THRU", "10×5.7 DP"]
    review = compare_text(draft, "plate", page.text, aligned_seats=seats)
    assert review["status"] == "review_only"
    assert compare_text(draft, "plate", page.text)["status"] == "hold"


def test_no_fallback_for_multiple_groups_or_wrong_count(draft):
    page = Page()
    seat, = _aligned_dp(page)
    for seats in ([seat, seat], [dict(seat, count=2)], [dict(seat, bore_mm=6)]):
        result = compare_text(draft, "plate", page.text, aligned_seats=seats)
        assert "ambiguous_or_missing_seat" in result["issues"]
        assert "step_minus_pdf_seat_mm" not in result["step_seats"][0]


@pytest.mark.parametrize("hold", ["part", "draft"])
def test_valid_pdf_cannot_release_prior_hold(draft, hold):
    if hold == "part":
        draft["part"]["properties"]["CADMCP_REVIEW"] = "hold"
    else:
        draft["status"] = "hold"
    review = compare_text(draft, "plate", sheet("1- 10 5.7\n5.5 THRU"))
    assert review["status"] == "review_only"
    bind_review(draft, dict(review, pdf_sha256="a"*64))
    assert draft["status"] == draft["part"]["properties"]["CADMCP_REVIEW"] == "hold"
    assert draft["source_review"]["status"] == "review_only"


def test_explicitly_empty_treatment_holds_and_missing_code_rejected(draft):
    text = sheet("1- 10 5.7\n5.5 THRU").replace(" 镀硬铬", "")
    review = compare_text(draft, "plate", text)
    assert review["issues"] == ["treatment_unspecified"] and review["status"] == "hold"
    with pytest.raises(ValueError):
        compare_text(draft, "plate", text.replace("图 号 PLATE", "图 号"))
    with pytest.raises(ValueError):
        compare_text(draft, "plate", text+"\n表面处理 镀镍")


def title_page():
    page = Page()
    page.text = "AB-12\n技术要求\n图 号 \n模型名称 AB-12"
    page.positions = {i: (0, 20, 5, 26) for i in range(len(page.text))}
    page.positions[page.text.index("号")] = (10, 40, 16, 48)
    for i, ch in enumerate("AB-12"):
        low, high = (43.5, 44) if ch == "-" else (41, 47)
        page.positions[i] = (45+5*i, low, 49+5*i, high)
    return page


def test_detached_code_requires_the_matching_title_row():
    from cadmcp.learn.plate_pdf import _title_row_code

    page = title_page()
    assert _title_row_code(page, page.text, "ab-12") == "AB-12"
    assert _title_row_code(page, page.text, "ab-13") is None
    for i, box in [(0, (45, 50, 49, 56)), (2, (55, 35, 59, 36)), (4, (130, 41, 134, 47))]:
        page = title_page()
        page.positions[i] = box
        assert _title_row_code(page, page.text, "AB-12") is None
    page = title_page()
    page.positions[page.text.index("模型")] = (32, 41, 36, 47)
    assert _title_row_code(page, page.text, "AB-12") is None
