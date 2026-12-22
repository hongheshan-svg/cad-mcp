"""Synthetic selectable-text PDF pages, independent of installed CAD and CJK fonts."""
import hashlib
import json

import pytest

from cadmcp.lead_pin_native import compile_lead_pin
from cadmcp.lead_pin_print import verify_lead_pin_print
from cadmcp.pdf_delivery import MM_PER_POINT


@pytest.fixture(scope="module")
def native():
    return compile_lead_pin(length_mm=53, diameter_mm=12, shoulder_span_mm=42, groove_mm=1.1,
                            root_diameter_mm=11.5, lead_mm=2.1, tip_diameter_mm=9.8,
                            part_no="TEST-PIN-01", material="45", material_density_kg_m3=7850)


def _sheet(native, fault=None):
    # Map additional Helvetica slots to Unicode for the extraction checks.
    # The artwork is synthetic and does not represent a CJK font validation.
    codes = {}
    content = [f"{1/MM_PER_POINT} 0 0 {1/MM_PER_POINT} 0 0 cm",
               ".16 w 240 12 m 350 12 l 350 24 l 240 24 l 240 12 l S",
               "264 12 m 264 24 l S 280 12 m 280 24 l S"]

    def put(x, y, text, *, vertical=False, size=3.3, hidden=False):
        encoded = bytes(ord(c) if c.isascii() else codes.setdefault(c, 128+len(codes)) for c in text)
        matrix = "0 1 -1 0" if vertical else "1 0 0 1"
        content.append(f"BT /F {size} Tf {3 if hidden else 0} Tr {matrix} {x} {y} Tm <{encoded.hex()}> Tj ET")

    put(242, 17, "Check" if fault == "caption" else "Design")
    put(267, 17, "AB" if fault in ("designer", "only_drawn") else "AI")
    if fault in ("two_roles", "two_designers", "only_drawn"):
        content.append("240 24 m 240 36 l 280 36 l 280 24 l S 264 24 m 264 36 l S")
        put(242, 29, "Design" if fault == "two_designers" else "DrawnBy")
        put(267, 29, "AI")
    put(285, 17, "TEST-PIN-02" if fault == "number" else native["part"]["part_no"])
    put(30, 16, "TEST-PIN-01 AI")
    for i, line in enumerate(native["drawing_preflight"]["notes"]):
        if fault == "tip" and i == 5:
            line = line.replace("9.8", "9.6")
        if fault == "lead" and i == 6:
            line = line.replace("2.1", "2.4")
        put(235, 130-i*5.5, line, size=3.)
    for i, (x, y, text) in enumerate([(61, 162, "Φ12"), (46, 133.5, "4.4"), (65, 113, "Φ11.5"),
                                      (55, 133.5, "1.1"), (108, 162, "Φ12"), (104, 133.5, "(42)"),
                                      (151, 113, "Φ11.5"), (141.5, 133.5, "1.1"), (155, 162, "Φ12"),
                                      (153, 133.5, "4.4"), (104.5, 122.5, "53")]):
        if fault == "missing" and i == 7:
            put(350, 201, text)
            continue
        if fault == "diameter" and i == 2:
            text = "Φ11.6"
        if fault == "width" and i == 3:
            text = "1.0"
        if fault == "two_places":
            text = {"Φ11.5": "Φ11.50", "1.1": "1.10", "(42)": "(42.00)", "53": "53.00"}.get(text, text)
        if fault == "rounded" and i == 3:
            text = "1.101"
        if fault == "extra_decimal" and i == 3:
            text = "1.1.0"
        if fault == "lost_ref" and i == 5:
            text = "42.00"
        if fault == "duplicate" and i == 7:
            put(141.5, 129, text)
        if fault == "no_symbol" and i == 6:
            put(x, y, "11.5", vertical=True)
            continue
        put(x, y, text, vertical=text.startswith("Φ"), hidden=fault == "hidden" and i == 2)
    if fault == "covered":
        content.append("1 g 140 132 9 5 re f")
    if fault == "cover_caption":
        content.append("1 g 241 16 5 4 re f")
    cmap = ["begincmap", "1 begincodespacerange", "<00> <ff>", "endcodespacerange",
            f"{len(codes)} beginbfchar", *(f"<{n:02x}> <{ord(c):04x}>" for c, n in codes.items()),
            "endbfchar", "endcmap"]
    count = 2 if fault == "extra" else 1
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Count {count} /Kids [{'3 0 R '*count}] >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {420/MM_PER_POINT} {297/MM_PER_POINT}] "
        "/Resources << /Font << /F 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 6 0 R "
        f"/Encoding << /Type /Encoding /Differences [128 {'/A '*len(codes)}] >> >>",
        *(f"<< /Length {len(s)} >>\nstream\n{s}\nendstream" for s in ("\n".join(content), "\n".join(cmap))),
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
    return data.encode("ascii")


def test_registered_lead_pin_print(native):
    data = _sheet(native)
    proof = verify_lead_pin_print(data, json.loads(json.dumps(native)))
    assert proof["passed"] and len(proof["dimension_checks"]) == 11
    assert proof["part_no"] == "TEST-PIN-01" and proof["designer"] == "AI"
    assert proof["sha256"] == hashlib.sha256(data).hexdigest()
    assert not proof["production_release"] and not proof["native_executed"]
    json.dumps(proof, allow_nan=False)


@pytest.mark.parametrize("fault", ["number", "designer", "caption", "lead", "tip", "width",
                                    "diameter", "missing", "hidden", "covered", "extra", "duplicate",
                                    "cover_caption", "no_symbol", "two_designers", "only_drawn", "rounded",
                                    "lost_ref", "extra_decimal"])
def test_incomplete_or_wrong_print_never_passes(native, fault):
    with pytest.raises(ValueError):
        verify_lead_pin_print(_sheet(native, fault), native)


@pytest.mark.parametrize("layout", ["two_places", "two_roles"])
def test_native_formatting_preserves_design_role_and_value(native, layout):
    proof = verify_lead_pin_print(_sheet(native, layout), native)
    assert proof["designer"] == "AI" and proof["title"]["caption"]["label"] == "Design"
    if layout == "two_places":
        texts = {d["ref"]: d["text"] for d in proof["dimension_checks"]}
        assert texts["step1_dia"] == "Φ11.50" and texts["step2_len"] == "(42.00)"


def test_reject_empty_pdf_and_changed_recipe(native):
    with pytest.raises(ValueError):
        verify_lead_pin_print(b"", native)
    changed = json.loads(json.dumps(native))
    changed["drawing_preflight"]["dimension_text"]["step1_len"] = "1.0"
    with pytest.raises(ValueError, match="changed compilation"):
        verify_lead_pin_print(_sheet(changed), changed)
