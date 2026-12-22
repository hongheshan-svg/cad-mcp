from types import SimpleNamespace

import pytest
from test_plate_pdf import plate

from cadmcp.learn.plate_pdf import compare_text
from cadmcp.learn.production_titles import MM_PER_POINT, SAMPLE_A4 as A4
from cadmcp.learn.purchase_plate import purchase_callouts, purchase_title, reference_checks


class Sheet:
    def __init__(self):
        values = dict(code="P01", revision="A", material="Q235", mass_text="g 120", name="座", model="")
        self.cells = {}
        for key, cell in A4:
            self.cells.update({cell.label_box: cell.label, cell.value_box: values.get(key, "")})

    def get_size(self):
        return 297/MM_PER_POINT, 210/MM_PER_POINT

    def get_text_bounded(self, *box):
        return self.cells[tuple(round(x*MM_PER_POINT, 2) for x in box)]


def test_blank_model_stays_on_hold(plate):
    pdf = Sheet()
    title = purchase_title(pdf, pdf, "P01 座")
    assert title["model"] == "" and title["mass_text"] == "g 120"
    review = compare_text(plate, "P01", "技术要求：\n模型名称 无关", cell_title=title)
    assert review["status"] == "hold" and not review["production_release"]
    assert {"missing_model_name", "cell_title_requires_review"} <= set(review["issues"])
    with pytest.raises(ValueError):
        compare_text(plate, "OTHER", "技术要求", cell_title=title)
    with pytest.raises(ValueError):
        purchase_title(pdf, pdf, "P01 轴")
    pdf.cells[A4.model.value_box] = "OTHER"
    with pytest.raises(ValueError):
        purchase_title(pdf, pdf, "P01")
    pdf.cells[A4.name.label_box] = "其他"
    with pytest.raises(ValueError, match="cell"):
        purchase_title(pdf, pdf, "P01")
    pdf.cells[A4.code.label_box] = ""
    assert purchase_title(pdf, pdf, "P01") is None


class Text:
    def __init__(self, seat_x=10, suffix="", marker=""):
        self.raw = ""
        self.boxes = []
        for row, x, y in (("4 x 6.6 完全贯穿\r\n", 0, 100), (marker+"11 6.8"+suffix+" ", seat_x, 90),
                          ("4 x M6 - 6H 完全贯穿 ", 120, 90), ("5 完全贯穿", 140, 80)):
            self.raw += row
            self.boxes.extend((i, y, i+4, y+6) for i in range(x, x+5*len(row), 5))

    def count_chars(self):
        return len(self.raw)

    def get_text_range(self, start, count):
        return self.raw[start:start+count]

    def get_charbox(self, i):
        return self.boxes[i]


def test_merged_rows_and_missing_taps():
    seats, taps = purchase_callouts(Text())
    assert len(seats) == len(taps) == 1
    assert seats[0]["depth_mm"] == 6.8 and seats[0]["seat_mm"] == 11
    assert taps[0]["grade"] == "6H" and not taps[0]["thread_confirmed"]
    review = dict(pdf_threads=taps, title=dict(code="P01"))
    group = SimpleNamespace(type="tapped", nominal=6, drill=5, instances=range(4))
    ref = SimpleNamespace(part_no="P01", holes=[group])
    check = reference_checks(ref, review)
    assert not check["issues"] and not check["placement_verified"] and not check["production_release"]
    group.type = "simple"
    assert reference_checks(ref, review)["issues"] == ["reference_thread_count_or_diameter_mismatch"]
    ref.part_no = "OTHER"
    assert "reference_code_mismatch" in reference_checks(ref, review)["issues"]


@pytest.mark.parametrize("text", [Text(75), Text(suffix=" 99")])
def test_reject_remote_or_incomplete_seat(text):
    assert not purchase_callouts(text)[0]


def test_keep_reverse_marker_and_require_independent_entry_face(plate):
    text = Text(-5, marker="反面 ")
    start = text.raw.index("11")
    for j in range(start, start+6):
        x, y, u, v = text.boxes[j]
        text.boxes[j] = x+20, y, u+20, v
    anchors = []
    seats, _ = purchase_callouts(text, anchors=anchors)
    seat, = seats
    assert seat["face_mark"] == "反面" and not seat["face_verified"]
    assert anchors[0][1][0] == pytest.approx(-5*MM_PER_POINT)
    review = compare_text(plate, "P01", "技术要求", aligned_seats=seats,
                          cell_title=purchase_title(Sheet(), Sheet(), "P01"))
    assert "seat_face_requires_review" in review["issues"] and review["status"] == "hold"
    assert not purchase_callouts(Text(70, marker="反面 "))[0]
