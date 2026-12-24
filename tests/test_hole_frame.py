"""Exercise actual PDFium glyph bounds without depending on installed CJK fonts."""

from types import SimpleNamespace

import pytest

from cadmcp.hole_frame import check_hole_frame
from cadmcp.pdf_delivery import MM_PER_POINT


def _plan(*positions, diameter=11, count=2):
    return SimpleNamespace(dims=[
        SimpleNamespace(ref=f"Holes{i}", extra={"through_diameter": {"mm": diameter, "count": count},
                                               "label": {"text_at": at}})
        for i, at in enumerate(positions)
    ])


def _sheet(tmp_path, *labels, frame=True, lines=()):
    # Map three Helvetica slots to the actual Unicode annotation via ToUnicode.
    # Sheet 300x200 mm, inner frame (25, 5, 295, 195). Positions in mm.
    cmap = ("begincmap\n1 begincodespacerange\n<00> <ff>\nendcodespacerange\n"
            "3 beginbfchar\n<58> <00D7>\n<44> <03A6>\n<54> <901A>\nendbfchar\nendcmap")
    content = f"{1/MM_PER_POINT} 0 0 {1/MM_PER_POINT} 0 0 cm\n"
    if frame:
        content += "25 5 m 295 5 l 295 195 l 25 195 l 25 5 l S\n"
    for x0, y0, x1, y1 in lines:
        content += f"{x0} {y0} m {x1} {y1} l S\n"
    for x, y, label, *options in labels:
        matrix = ".707107 -.707107 .707107 .707107" if "angled" in options else "1 0 0 1"
        mode = 3 if "hidden" in options else 0
        content += f"BT /F 4 Tf {mode} Tr {matrix} {x} {y} Tm ({label}) Tj ET\n"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {300/MM_PER_POINT} {200/MM_PER_POINT}] "
        "/Resources << /Font << /F 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 6 0 R >>",
        *(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream" for stream in (content, cmap)),
    ]
    data = "%PDF-1.4\n"
    offsets = []
    for n, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{n} 0 obj\n{obj}\nendobj\n"
    start = len(data)
    data += f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n"
    data += "".join(f"{offset:010} 00000 n \n" for offset in offsets)
    data += f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n"
    path = tmp_path / "sheet.pdf"
    path.write_bytes(data.encode("ascii"))
    return path


def test_grouped_shoulder_avoids_silhouette_without_changing_the_plate():
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.hole_frame import hole_frame_targets
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part

    part = PartSpec(name="Panel", part_no="Test", title="Plate", material="AL6061",
                    base=dict(type="extrude", profile=dict(shape="rect", width=116, height=64), thickness=7),
                    features=[dict(feature="hole", name="Group", face="top", type="simple",
                                   size=5.5, depth="through", positions=[[-13, 14], [13, 14], [-39, -14],
                                                                        [-13, -14], [13, -14], [39, -14]])])
    drawing = DrawingSpec(model=part.name, sheet="A3", scale=1, orientation="landscape", sections="none",
                          views=[dict(type=v) for v in ("front", "top", "right", "iso")])
    before = part.model_dump()
    plan = plan_part_drawing(drawing, resolve_part(part), frame_left_mm=10)
    target, = hole_frame_targets(plan)
    assert target["through_diameter"]["count"] == 6
    left, bottom, right, top = target["view_box_mm"]
    assert (right - left, top - bottom) == pytest.approx((116, 64))
    assert target["label"]["text_at"][1] >= top + 4
    assert part.model_dump() == before


@pytest.mark.parametrize("x,status", [(19, "outside_frame"), (47, "clear")])
def test_split_inclined_label_includes_count_and_through_without_phi(tmp_path, x, status):
    path = _sheet(tmp_path, (x, 92, "3X", "angled"), (x + 6, 86, "9 T", "angled"))
    result, = check_hole_frame(path, _plan((x + 5, 86), diameter=9, count=3))
    assert result["ref"] == "Holes0" and result["status"] == status
    left, bottom, right, top = result["bounds_mm"]
    assert x <= left < x + 1 and right > x + 11 and bottom < 83 and top > 92
    assert result["frame_gap_mm"] == pytest.approx(left - 25, abs=.002)


def test_separate_occurrences_and_all_edges(tmp_path):
    origins = [(50, 100), (288, 100), (60, 193), (50, 3)]
    path = _sheet(tmp_path, *((x, y, "2XD11 T") for x, y in origins))
    checks = check_hole_frame(path, _plan(*origins))
    assert [check["status"] for check in checks] == ["clear"] + ["outside_frame"] * 3
    assert all(check["frame_gap_mm"] < 0 for check in checks[1:])


@pytest.mark.parametrize("labels", [
    [(50, 100, "3X11 T")], [(50, 100, "12X11 T")], [(50, 100, "2X11.2 T")],
    [(50, 100, "2X11")], [(50, 100, "2X11 T", "hidden")], [(110, 100, "2X11 T")],
    [(50, 100, "2X"), (65, 100, "11 T")], [(50, 100, "2X11 T"), (50, 105, "2X11 T")],
])
def test_incomplete_wrong_remote_or_ambiguous(tmp_path, labels):
    result, = check_hole_frame(_sheet(tmp_path, *labels), _plan((50, 100)))
    assert result == dict(ref="Holes0", status="unmeasured", bounds_mm=None, frame_gap_mm=None)


def test_single_hole_decimal_and_no_reuse(tmp_path):
    path = _sheet(tmp_path, (50, 100, "D5.50 T"))
    check, = check_hole_frame(path, _plan((50, 100), count=1, diameter=5.5))
    assert check["status"] == "clear"
    checks = check_hole_frame(path, _plan((50, 100), (50, 100), count=1, diameter=5.5))
    assert [c["status"] for c in checks] == ["unmeasured", "unmeasured"]


def test_missing_frame_or_label_or_bad_document(tmp_path):
    plan = _plan((50, 100))
    path = _sheet(tmp_path, (50, 100, "2X11 T"), frame=False)
    assert check_hole_frame(path, plan)[0]["status"] == "unmeasured"
    path = _sheet(tmp_path, (50, 100, "2X11 T"))
    del plan.dims[0].extra["label"]
    assert check_hole_frame(path, plan)[0]["status"] == "unmeasured"
    path.write_bytes(b"not a pdf")
    assert check_hole_frame(path, _plan((50, 100)))[0]["status"] == "unmeasured"
    assert check_hole_frame(path, _plan()) == []
