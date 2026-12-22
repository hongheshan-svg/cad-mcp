from copy import deepcopy
from hashlib import sha256

import pytest
from test_step_shoulders import sample

from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService
from cadmcp.learn.plate_pdf import compare_text
from cadmcp.learn.step_plate import draft_plate


@pytest.fixture
def plate(tmp_path):
    source = tmp_path / "Plate.stp"
    source.write_bytes(sample(plate=True))
    return draft_plate(source, name="Review", material="Q235")


def sheet(body):
    return f"""{body}
技术要求
1.未标注倒角C1
版本号 B
材 质 Q235
表面处理 镀硬铬
图 号 PLATE
模型名称 PLATE"""


def test_different_pilot_and_title_preserved(plate):
    original = deepcopy(plate)
    text = sheet("1- Φ10 5.7\nΦ5.3 THRU").replace("Q235", "Q235A").replace("镀硬铬", "镀镀铬")
    result = compare_text(plate, "plate", text)
    assert result["status"] == "hold" and not result["production_release"]
    assert result["title"]["material"] == "Q235A" and result["title"]["revision"] == "B"
    assert result["title"]["treatment"] == "镀镀铬"
    assert result["technical_text"] == ["1.未标注倒角C1"]
    assert result["step_seats"][0]["step_minus_pdf_bore_mm"] == 0.2
    assert set(result["issues"]) == {"bore_mm_conflict", "trial_material_differs", "check_repeated_treatment_text"}
    assert plate == original


def test_thread_marker_does_not_infer_effective_depth(plate):
    plate["coaxial_surfaces"] = [dict(surface_diameter_mm=2, span_mm=5, face="top") for _ in range(3)]
    result = compare_text(plate, "plate", sheet("1- 10 5.7\n5.5 THRU\n3-M2 THRU"))
    assert result["issues"] == ["through_thread_partial_surface"]
    assert result["pdf_threads"][0]["surface_count"] == 3
    result = compare_text(plate, "plate", sheet("1- 10\n1- 5.5\n3-M2"))
    assert result["issues"] == ["seat_depth_not_in_callout"]
    assert not result["pdf_threads"][0]["thru_marked"]


def test_ambiguous_callouts_never_assign_first(plate):
    text = sheet("1- 10 5.7\n5.5 THRU")
    result = compare_text(plate, "plate", text)
    assert result["visual_review_required"] and result["status"] == "review_only"
    assert result["production_release"] is False
    plate["part"]["features"] *= 2
    assert "ambiguous_or_missing_seat" in compare_text(plate, "plate", text)["issues"]
    with pytest.raises(ValueError, match="code"):
        compare_text(plate, "plate", text.replace("模型名称 PLATE", "模型名称 OTHER"))
    with pytest.raises(ValueError, match="ambiguous"):
        compare_text(plate, "plate", text + "\n版本号 C")


def test_pdf_policy_and_hashes(tmp_path, plate):
    svc = CadService.from_config(None, workspace_root=str(tmp_path / "ws"))
    src = tmp_path / "Plate.stp"
    pdf = tmp_path / "PLATE.pdf"
    pdf.write_bytes(b"not a PDF")
    args = dict(file=str(src), pdf=str(pdf), material="Q235", expected_sha256=plate["step_sha256"])
    for code, change in [
        ("POLICY_DENIED", {}),
        ("SPEC_INVALID", {"pdf": str(tmp_path / "wrong.pdf")}),
        ("SPEC_INVALID", {"pdf": str(tmp_path / "another" / pdf.name)}),
        ("CHECKS_NOT_PASSED", {"expected_sha256": "0"*64}),
        ("CHECKS_NOT_PASSED", {"expected_pdf_sha256": "0"*64}),
        ("SPEC_INVALID", {"expected_pdf_sha256": sha256(pdf.read_bytes()).hexdigest()}),
    ]:
        with pytest.raises(CadError) as exc:
            svc.compare_step_plate_pdf(**{**args, **change})
        assert exc.value.code == code
        svc.policy.read_allow = [tmp_path]
    assert not svc.sessions


def test_conflicting_tolerance_notes_hold_without_guessing(plate):
    text = sheet("1- 10 5.7\n5.5 THRU").replace(
        "技术要求", "技术要求\n尺寸公差 GB/T 1804-m\n未注公差 GB/T 1804-f")
    result = compare_text(plate, "plate", text)
    assert result["status"] == "hold" and "tolerance_declaration_unresolved" in result["issues"]
    assert result["tolerance_evidence"]["general_tolerance"] == {"status": "conflicting", "grade": None}
