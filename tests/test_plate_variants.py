"""Alternate STEP/PDF copies must remain bound through readback and project review."""
from hashlib import sha256
from pathlib import Path

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.ir import PartSpec
from cadmcp.learn import plate_pdf
from test_plate_pdf import sheet
from test_plate_readback import _reading
from test_step_shoulders import sample


@pytest.fixture
def pairs(svc, tmp_path, monkeypatch):
    def extract(draft, code, data):
        return dict(plate_pdf.compare_text(draft, code, data.decode()), pdf_sha256=sha256(data).hexdigest())

    monkeypatch.setattr(plate_pdf, "compare_pdf", extract)
    monkeypatch.setattr("cadmcp.gateway.drawing_pool._available", lambda: {"available_commit_mb": 10000})
    svc.policy.read_allow.append(tmp_path)
    basis = sheet("1- 10 5.7\n5.5 THRU")
    pairs = []
    for folder, text in [
        ("primary", basis),
        ("copy", basis),
        ("variant", basis.replace("版本号", "2.未注尺寸按三维数模加工\n版本号")),
        ("new", basis.replace("版本号 B", "版本号 C").replace("Q235", "Q235A").replace("镀硬铬", "发黑")),
    ]:
        path = tmp_path / folder
        path.mkdir()
        stp, pdf = path / "Plate.stp", path / "Plate.pdf"
        stp.write_bytes(sample(plate=True, side=True))
        pdf.write_text(text, "utf8")
        pairs.append(dict(file=str(stp), pdf=str(pdf), expected_pdf_sha256=_sha256(pdf)))
    return dict(pairs[0], expected_sha256=_sha256(Path(pairs[0]["file"]))), *pairs[1:]


def _source_review(svc, **kwargs):
    return svc.draft_step_plate(name="SourceReview", **kwargs)["source_review"]


def test_duplicate_is_not_revision_and_order_never_selects_authority(svc, pairs):
    args, copy, variant, new = pairs
    base = _source_review(svc, **args, material="Q235", additional_pairs=[copy])
    assert "variants" not in base and base["status"] == "review_only"
    first = _source_review(svc, **args, material="Q235", additional_pairs=[new, copy, variant, new])
    assert first == _source_review(svc, **args, material="Q235", additional_pairs=[variant, new])
    assert first["reference_authority"] == "unresolved" and first["status"] == "hold"
    assert first["title"]["material"] == "Q235" and not first["production_release"]
    by_rev = {item["revision"]: item for item in first["variants"]}
    assert by_rev["B"]["same_revision"] and not by_rev["C"]["same_revision"]
    assert by_rev["B"]["differences"]["technical_text"]["alternate_only"] == ["2.未注尺寸按三维数模加工"]
    assert set(by_rev["C"]["differences"]) == {"revision", "material", "treatment"}


def test_reject_mixed_files_and_invalid_evidence(svc, pairs):
    args, copy, variant, new = pairs
    for bad in ([dict(copy, pdf=variant["pdf"])], [dict(copy, expected_pdf_sha256="f"*64)],
                [dict(copy, file="Plate.stp")], [{}], [copy]*9):
        with pytest.raises(CadError):
            svc.draft_step_plate(**args, material="Q235", name="Test", additional_pairs=bad)
    Path(new["file"]).write_bytes(sample(plate=True))
    with pytest.raises(CadError, match="digest"):
        _source_review(svc, **args, material="Q235", additional_pairs=[new])
    with pytest.raises(CadError, match="companion PDF"):
        svc.draft_step_plate(file=args["file"], name="Test", material="Q235", additional_pairs=[copy])


@pytest.mark.parametrize("changed", ["file", "pdf"])
def test_bound_variants_preserved_and_rechecked(svc, pairs, monkeypatch, changed):
    args, copy, variant, new = pairs
    result = svc.draft_step_plate(**args, name="Review", material="Q235", additional_pairs=[variant, copy])
    assert result["status"] == "hold" and "技术要求" in result["drawing"]["notes"][2]
    svc.change_begin("Variants", target="mock-sw2024")
    svc.build(PartSpec.model_validate(result["part"]))
    model = svc._models()["Review"]
    model.spec_basis_sha256 = _sha256(model.file)
    report = svc.prepare_review(assemblies=[])
    item, = report["source_review"]["parts"]
    assert item["alternate_pdf_sha256"] == [variant["expected_pdf_sha256"]]
    html = Path(report["report"]).read_text("utf8")
    assert item["pdf_sha256"][:12] in html and item["alternate_pdf_sha256"][0][:12] in html
    calls = []

    def measure(path):
        calls.append(path)
        if len(calls) == 2:
            Path(variant[changed]).write_bytes(b"edited while reading native faces")
        return dict(_reading(), sha256=_sha256(path))

    monkeypatch.setattr(svc._target().adapter, "read_saved_plate", measure, raising=False)
    verify = dict(file=args["file"], expected_sha256=args["expected_sha256"], pdf=args["pdf"], name="Review")
    for missing in ([], [copy], [new]):
        with pytest.raises(CadError, match="registered additional"):
            svc.check_step_plate(**verify, additional_pairs=missing)
    assert not calls
    check = svc.check_step_plate(**verify, additional_pairs=[variant])
    assert check["geometry_status"] == "review_only" and check["status"] == "hold"
    assert check["source_review"] == result["source_review"]
    with pytest.raises(CadError, match="digest"):
        svc.check_step_plate(**verify, additional_pairs=[variant])
    assert len(calls) == 2
