import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, PartSpec
from cadmcp.step_delivery import load_step_validator, record_step_artifacts, spec_step_reference, verify_step_deliverables
from scripts.win.accept_commercial import fixture, hollow_shaft_fixture


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def evidence(output):
    release = output.parent / "archive"
    sources = {"assembly": release / "tool.asm.2", "shaft": release / "bushing.prt.6"}
    results = {"target": {"cad": "creo"}, "deliverables": [], "native_edit": {"shaft_deliverables": []}}
    for role, file in sources.items():
        artifact = output / f"{role}.step"
        artifact.write_text(role, encoding="utf-8")
        results["deliverables"].append({"file": str(artifact), "source_file": str(file),
                                        "sha256": digest(artifact), "source_sha256": role})
    revised = output / "native-edit" / "shaft.step"
    revised.parent.mkdir()
    revised.write_text("revised shaft", encoding="utf-8")
    results["native_edit"]["shaft_deliverables"].append({"file": str(revised), "sha256": digest(revised),
                                                       "source_file": str(revised.with_name("bushing.prt.8")),
                                                       "source_sha256": "revised-native"})
    return results, sources


def test_serve_step_validator_option_overrides_policy_for_this_process(tmp_path, monkeypatch):
    from cadmcp.cli import main
    from cadmcp.gateway import server

    monkeypatch.delenv("CADMCP_NODE_CONFIG", raising=False)
    policy = tmp_path / "policy.yaml"
    settings = b"step_validator_config: previous.yaml\n"
    policy.write_bytes(settings)
    validator = tmp_path / "actual.yaml"
    transports = []

    def init(service):
        assert service.policy.step_validator_config == validator
        return SimpleNamespace(run=transports.append, _tool_manager=SimpleNamespace(call_tool=None))

    monkeypatch.setattr(server, "init", init)
    assert main(["serve", "--stdio", "--policy", str(policy), "--workspace", str(tmp_path / "workspace"),
                 "--step-validator-config", str(validator)]) == 0
    assert transports == ["stdio"] and policy.read_bytes() == settings


def test_step_manifest_binds_roles_across_creo_iterations_and_allows_replay(tmp_path):
    output = tmp_path / "evidence"
    output.mkdir()
    report, sources = evidence(output)
    record_step_artifacts(report, sources, output)
    assert report["step_inspection"] == {"status": "pending"}
    assert [(row["stage"], row["role"]) for row in report["step_artifacts"]] == [
        ("release", "assembly"), ("release", "shaft"), ("native-edit", "shaft")]

    class Validator:
        def info(self):
            return {"cad": "freecad"}

        def inspect_step(self, path, reference):
            if path.parent.name == "native-edit":
                shaft, = reference
                assert shaft["steps_mm"] == [[25, 25], [38, 34], [24, 20]] and shaft["bore_mm"] == 12
            if path.parent.name == "revision-b" and path.name == "assembly.step":
                assert reference[0]["holes_mm"] == [[-25, 0, 7], [25, 5, 7]]
            if path.parent.name == "revision-b" and path.name == "shaft.step":
                assert reference[0]["steps_mm"] == [[22, 25], [38, 36], [24, 20]] and reference[0]["bore_mm"] == 10
            return {"solid_count": len(reference)}

    moved = tmp_path / "copied-evidence"
    output.rename(moved)
    measured = verify_step_deliverables(report, moved, Validator())
    assert [item["solid_count"] for item in measured["artifacts"]] == [2, 1, 1]
    assert measured["artifacts"][-1]["file"] == "native-edit/shaft.step"
    assert measured["artifacts"][-1]["source_sha256"] == "revised-native"

    second = moved / "revision-b" / "assembly.step"
    second.parent.mkdir()
    second.write_text("second release", encoding="utf-8")
    native = tmp_path / "vault" / "B" / "tool.asm.4"
    report["reissue"] = {"verified": True, "assembly_source": str(native), "deliverables": [
        {"file": str(second), "source_file": str(native), "sha256": digest(second), "source_sha256": "archive-b"}]}
    for item in [*report["deliverables"], *report["native_edit"]["shaft_deliverables"]]:
        item["file"] = str(moved / Path(item["file"]).relative_to(output))
    record_step_artifacts(report, sources, moved)
    proof = verify_step_deliverables(report, moved, Validator())
    assert proof["artifacts"][-1]["file"] == "revision-b/assembly.step"

    step = moved / "revision-b" / "shaft.step"
    step.write_text("verified B shaft", encoding="utf-8")
    reissue = report["reissue"]
    reissue["shaft_source"] = str(native.with_name("bushing.prt.9"))
    sha = digest(step)
    reissue["deliverables"].append({"file": str(step), "source_file": reissue["shaft_source"], "sha256": sha,
                                    "source_sha256": "archive-b-shaft"})
    reissue["published_step_exports"] = {}
    for name, artifact in zip(("tool", "bushing"), reissue["deliverables"], strict=True):
        archived_step = str(native.parent / "step" / Path(artifact["file"]).name)
        artifact["archive_file"] = archived_step
        reissue["published_step_exports"][name] = {**artifact, "file": archived_step}
    record_step_artifacts(report, sources, moved)
    proof = verify_step_deliverables(report, moved, Validator())
    assert proof["artifacts"][-1]["file"] == "revision-b/shaft.step" and proof["artifacts"][-1]["archive_model"] == "bushing"
    b_shaft = report["step_artifacts"].pop()
    with pytest.raises(ValueError, match="revision-b.*shaft"):
        verify_step_deliverables(report, moved, Validator())
    report["step_artifacts"].append(b_shaft)
    step.write_text("replaced B shaft", encoding="utf-8")
    b_shaft["sha256"] = digest(step)
    with pytest.raises(ValueError, match="STEP evidence differs from the verified archive"):
        verify_step_deliverables(report, moved, Validator())
    step.write_text("verified B shaft", encoding="utf-8")
    b_shaft["sha256"] = sha

    (moved / "shaft.step").write_text("swapped file", encoding="utf-8")
    with pytest.raises(ValueError, match="STEP evidence file changed"):
        verify_step_deliverables(report, moved, Validator())


def test_step_manifest_rejects_missing_edited_shaft_and_wrong_archive_source(tmp_path):
    report, sources = evidence(tmp_path)
    step = report["deliverables"][0]
    original = step["source_file"]
    step["source_file"] = str(sources["assembly"].with_name("tool.asm.1"))
    with pytest.raises(ValueError, match="Unexpected native source"):
        record_step_artifacts(report, sources, tmp_path)
    step["source_file"] = original
    report["native_edit"]["shaft_deliverables"].clear()
    with pytest.raises(ValueError, match="Wrong STEP deliverables.*native-edit"):
        record_step_artifacts(report, sources, tmp_path)


def test_native_step_reimport_checks_placement_and_geometry_through_replay_cli(tmp_path):
    config = os.environ.get("CADMCP_FREECAD_TEST_CONFIG")
    if not config:
        pytest.skip("set CADMCP_FREECAD_TEST_CONFIG to run against an installed FreeCAD")
    validator = load_step_validator(Path(config))
    output = tmp_path / "deliverables"
    output.mkdir()
    edited = output / "native-edit"
    edited.mkdir()
    revised = output / "revision-b"
    revised.mkdir()
    fixture_builder = r"""
import pathlib, sys
import FreeCAD as app
import Part

root = pathlib.Path(sys.argv[1])
V = app.Vector

def fixture(path, thickness, diameter, left, *, pad_offset=0, pads=2, right_y=0, extra=None):
    plate = Part.makeBox(80, 50, thickness, V(-40, -25, 0))
    for x, y in [(left, 0), (25, right_y)]:
        plate = plate.cut(Part.makeCylinder(diameter / 2, thickness, V(x, y, 0)))
    stack = [plate, Part.makeBox(20, 18, 6, V(-10 + pad_offset, -9, -6))]
    if pads == 2:
        stack.append(Part.makeBox(20, 18, 6, V(12, -9, -6)))
    if extra is not None:
        stack.append(Part.makeCompound([extra]))
    shape = Part.makeCompound(stack)
    shape.rotate(V(), V(1, 0, 0), 90)
    shape.translate(V(200, 100, 50))
    shape.exportStep(str(path))

def shaft(path, seat, bore, offset=0):
    bounds = [(0, 0), (12.5, 0), (12.5, seat), (18, seat), (18, seat + 38),
              (10, seat + 38), (10, seat + 62), (0, seat + 62), (0, 0)]
    profile = Part.Face(Part.makePolygon([V(r, 0, z) for r, z in bounds]))
    body = profile.revolve(V(), V(0, 0, 1), 360)
    body.cut(Part.makeCylinder(bore / 2, seat + 62, V(offset, 0, 0))).exportStep(str(path))

fixture(root / 'tool.step', 12, 7, -25)
fixture(root / 'native-edit' / 'tool.step', 16, 8, -20)
fixture(root / 'revision-b' / 'tool.step', 12, 7, -25, right_y=5)
fixture(root / 'wrong-hole.step', 12, 7, -23)
fixture(root / 'wrong-pad.step', 12, 7, -25, pad_offset=1)
fixture(root / 'missing-pad.step', 12, 7, -25, pads=1)
fixture(root / 'extra-surface.step', 12, 7, -25, extra=Part.makePlane(15, 7, V(-7, -10, 4)))
fixture(root / 'construction-edge.step', 12, 7, -25, extra=Part.makeLine(V(-7, -10, 4), V(8, -10, 4)))
original = Part.read(str(root / 'tool.step'))
assert len(Part.read(str(root / 'extra-surface.step')).Faces) == len(original.Faces) + 1
assert len(Part.read(str(root / 'construction-edge.step')).Edges) == len(original.Edges) + 1
shaft(root / 'shaft.step', 22, 10)
shaft(root / 'native-edit' / 'shaft.step', 25, 12)
shaft(root / 'wrong-bore.step', 22, 10, offset=1)
"""
    subprocess.run([validator.python, "-c", fixture_builder, str(output)], env=validator.env, cwd=tmp_path,
                   check=True, capture_output=True, timeout=45)
    entries = []
    for stage, subdir in (("release", output), ("native-edit", edited)):
        for role, filename in (("assembly", "tool.step"), ("shaft", "shaft.step")):
            path = subdir / filename
            entries.append({"file": path.relative_to(output).as_posix(), "stage": stage, "role": role,
                            "sha256": digest(path), "source_sha256": "original-cad-fixture"})
    latest = revised / "tool.step"
    entries.append({"file": "revision-b/tool.step", "stage": "revision-b", "role": "assembly",
                    "sha256": digest(latest), "source_sha256": "archive-b"})
    report = {"target": {"cad": "solidedge"}, "step_artifacts": entries, "reissue": {"verified": True}}
    (output / "acceptance.json").write_text(json.dumps(report), encoding="utf-8")
    command = [sys.executable, "-m", "cadmcp.step_delivery", "--evidence", str(output), "--config", config]
    process = subprocess.run(command, check=True, capture_output=True, text=True, timeout=45)
    proof = json.loads(process.stdout)
    assert proof["status"] == "verified" and proof["engine"]["cad"] == "freecad"
    assert [row["solid_count"] for row in proof["artifacts"]] == [3, 1, 3, 1, 3]
    assert proof["artifacts"][0]["bbox_mm"] == pytest.approx([80, 18, 50])
    reference = [{"role": "plate", "type": "box", "size_mm": [80, 50, 12], "origin_mm": [-40, -25, 0],
                  "holes_mm": [[-25, 0, 7], [25, 0, 7]]},
                 *({"role": f"pad#{i + 1}", "type": "box", "size_mm": [20, 18, 6], "origin_mm": [22 * i - 10, -9, -6]}
                   for i in range(2))]
    assert validator.inspect_step(output / "construction-edge.step", reference)["solid_count"] == 3
    for invalid, index, text in (("wrong-hole.step", 0, "geometry or component placements"),
                                 ("wrong-pad.step", 0, "geometry or component placements"),
                                 ("missing-pad.step", 0, "valid closed solid"),
                                 ("extra-surface.step", 0, "outside the expected solids"),
                                 ("wrong-bore.step", 1, "geometry or component placements"),
                                 ("tool.step", 4, "geometry or component placements")):
        destination = output / entries[index]["file"]
        known_good = destination.read_bytes()
        destination.write_bytes((output / invalid).read_bytes())
        corrupted = {**report, "step_artifacts": [dict(row) for row in entries]}
        corrupted["step_artifacts"][index]["sha256"] = digest(destination)
        with pytest.raises(ValueError, match=text):
            verify_step_deliverables(corrupted, output, validator)
        destination.write_bytes(known_good)
    assert all(digest(output / row["file"]) == row["sha256"] for row in entries)


def test_registered_step_reimport_checks_nested_occurrences_and_hole_geometry(tmp_path):
    config = os.environ.get("CADMCP_FREECAD_TEST_CONFIG")
    if not config:
        pytest.skip("set CADMCP_FREECAD_TEST_CONFIG to run against an installed FreeCAD")
    validator = load_step_validator(Path(config))
    plate, pad, assembly = fixture("registered_step")
    plate["parameters"]["Thickness"] = 12
    nested = {"name": "pad_pair", "part_no": "PAIR-01", "title": "Pad pair",
              "components": [{"id": "pad", "source": f"part:{pad['name']}", "array": {"count": 2, "step": [22, 0, 0]}}]}
    assembly["components"][1] = {"id": "support", "source": f"asm:{nested['name']}",
                                 "place": {"to": "base.CS_Origin", "offset": [2, -3, -6], "rotate": [0, 0, 90]}}
    service = CadService.from_config(None, None, str(tmp_path / "workspace"))
    service.change_begin("STEP")
    shaft = hollow_shaft_fixture("registered_step")
    for spec in (plate, pad, shaft):
        service.build(PartSpec.model_validate(spec))
    for spec in (nested, assembly):
        service.build(AssemblySpec.model_validate(spec))
    models = {name: model.resolved for name, model in service._models().items()}
    reference, names = spec_step_reference(assembly["name"], models)
    assert names == {spec["name"] for spec in (plate, pad, nested, assembly)}
    roles = [instance["role"] for instance in reference["instances"]]
    shaft_reference, _ = spec_step_reference(shaft["name"], models)

    fixture_builder = r"""
from pathlib import Path
import sys
import FreeCAD as app
import Part

root, V = Path(sys.argv[1]), app.Vector

def fixture(name, hole=-25, pad_shift=0):
    plate = Part.makeBox(80, 50, 12, V(-40, -25, 0))
    for x in (hole, 25):
        plate = plate.cut(Part.makeCylinder(3.5, 12, V(x, 0, 0)))
    pads = [Part.makeBox(20, 18, 6, V(x, -9, 0)) for x in (-10, 12 + pad_shift)]
    for pad in pads:
        pad.rotate(V(), V(0, 0, 1), 90)
        pad.translate(V(2, -3, -6))
    shape = Part.makeCompound([plate, *pads])
    shape.rotate(V(), V(1, 0, 0), 90)
    shape.translate(V(200, 100, 50))
    shape.exportStep(str(root / name))

fixture('registered.step')
fixture('changed-hole.step', hole=-23)
fixture('moved-pad.step', pad_shift=1)
profile = [(0, 0), (12.5, 0), (12.5, 20), (18, 20), (18, 58), (10, 58), (10, 82), (0, 82), (0, 0)]
shaft = Part.Face(Part.makePolygon([V(r, 0, z) for r, z in profile])).revolve(V(), V(0, 0, 1), 360)
shaft.cut(Part.makeCylinder(5, 82)).exportStep(str(root / 'shaft.step'))
"""
    subprocess.run([validator.python, "-c", fixture_builder, str(tmp_path)], env=validator.env, cwd=tmp_path,
                   check=True, capture_output=True, timeout=45)
    geometry = validator.inspect_step(tmp_path / "registered.step", reference)
    assert geometry["solid_count"] == 3
    assert [solid["role"] for solid in geometry["solids"]] == roles
    assert roles[1:] == [f"{assembly['name']}/support/pad#{index}" for index in (1, 2)]
    assert validator.inspect_step(tmp_path / "shaft.step", shaft_reference)["solid_count"] == 1
    for filename in ("changed-hole.step", "moved-pad.step"):
        with pytest.raises(CadError, match="geometry or component placements differ from the registered design"):
            validator.inspect_step(tmp_path / filename, reference)


def test_native_step_matches_overlapping_tolerances_one_to_one(tmp_path):
    config = os.environ.get("CADMCP_FREECAD_TEST_CONFIG")
    if not config:
        pytest.skip("set CADMCP_FREECAD_TEST_CONFIG to run against an installed FreeCAD")
    validator = load_step_validator(Path(config))
    script = """
from pathlib import Path
import sys
import FreeCAD as app
import Part

root, V = Path(sys.argv[1]), app.Vector
anchor = Part.makeBox(4, 3, 1, V(-10, -8, -6))
shared = Part.makeBox(2, 2, 2, V(.003, 0, 0))
for name, x in [('match.step', -.02), ('reordered.step', -.02), ('no-match.step', -.035)]:
    alternate = Part.makeBox(2, 2, 2, V(x, 0, 0))
    pads = [alternate, shared] if name == 'reordered.step' else [shared, alternate]
    Part.makeCompound([anchor, *pads]).exportStep(str(root / name))
"""
    subprocess.run([validator.python, "-c", script, str(tmp_path)], env=validator.env, cwd=tmp_path,
                   check=True, capture_output=True, timeout=45)
    reference = [dict(role="anchor", type="box", size_mm=[4, 3, 1], origin_mm=[-10, -8, -6]),
                 dict(role="pad#1", type="box", size_mm=[2, 2, 2], origin_mm=[0, 0, 0]),
                 dict(role="pad#2", type="box", size_mm=[2, 2, 2], origin_mm=[.02, 0, 0])]
    for name in ("match.step", "reordered.step"):
        result = validator.inspect_step(tmp_path / name, reference)
        assert [row["role"] for row in result["solids"]] == ["anchor", "pad#1", "pad#2"]
        assert [row["bounds_mm"][0][0] for row in result["solids"]] == pytest.approx([-10, -.02, .003])
    with pytest.raises(CadError, match="geometry or component placements differ"):
        validator.inspect_step(tmp_path / "no-match.step", reference)
