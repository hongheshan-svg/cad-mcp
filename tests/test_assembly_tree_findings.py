from cadmcp.ir import AssemblySpec, PartSpec
from cadmcp import rules


def part(name, number):
    return PartSpec(name=name, part_no=number, title="支座", material="Q235",
                    base={"type": "extrude", "profile": {"shape": "rect", "width": 52,
                          "height": 36}, "thickness": 5})


def group(name, *sources):
    return AssemblySpec(name=name, part_no="TEST-" + name, title="试装",
                        components=[dict(id=f"Pos{i}", source=source, place={"offset": [100*i, 0, 0]})
                                    for i, source in enumerate(sources)])


def test_repeated_subassembly_and_shared_part_are_not_collisions(svc):
    svc.change_begin("Shared")
    svc.build(part("Block", "X001"))
    svc.build(group("Lower", "part:Block"))
    top = svc.build(group("Top", "asm:Lower", "asm:Lower", "part:Block"))
    assert top["rules"]["passed"]
    assert [r["qty"] for r in top["bom"]] == [2, 1]


def test_same_placement_nested_and_direct_is_reviewed_without_deleting(svc):
    svc.change_begin("Placed")
    svc.build(part("Block", "X001"))
    lower = group("Lower", "part:Block")
    lower.components[0].place.offset = (100., 0., 0.)
    svc.build(lower)
    top = svc.build(group("Top", "asm:Lower", "part:Block"))
    finding, = [r for r in top["rules"]["findings"] if r["rule"] == "A012"]
    assert finding["severity"] == "warning" and finding["pair_count"] == 1
    assert finding["examples"][0]["paths"] == [["Pos0", "Pos0"], ["Pos1"]]
    assert len(top["bom"]) == 2


def test_structure_reader_verifies_work_files_before_and_after(svc, monkeypatch):
    import pytest
    from cadmcp.errors import CadError

    svc.change_begin("Readback")
    svc.build(part("Block", "X001"))
    svc.build(group("Top", "part:Block"))
    adapter = svc._target(svc._session().target_id).adapter
    root = svc._get("Top").file
    with pytest.raises(CadError):
        svc.read_assembly_structure(str(root))
    monkeypatch.setattr(adapter, "read_assembly_structure", lambda path, allowed: {"native": []}, raising=False)
    report = svc.read_assembly_structure(str(root))
    assert str(root) in report["native_sha256"] and not report["production_release"]

    def changed(path, allowed):
        path.write_bytes(b"changed between checks")
        return {}

    monkeypatch.setattr(adapter, "read_assembly_structure", changed)
    with pytest.raises(CadError, match="changed"):
        svc.read_assembly_structure(str(root))


def test_duplicate_numbers_block_build_with_nested_occurrences(svc):
    import pytest
    from cadmcp.errors import CadError, SPEC_INVALID

    svc.change_begin("Merged")
    for name, number in [("Small", "VALVE"), ("Large", "valve")]:
        svc.build(part(name, number))
        svc.build(group(name + "Unit", "part:" + name))
    svc.build(group("Mid", "asm:SmallUnit"))
    with pytest.raises(CadError, match="part number.*shared") as error:
        svc.build(group("Top", "asm:Mid", "asm:LargeUnit"))
    assert error.value.code == SPEC_INVALID
    assert error.value.details["members"] == [
        {"source": "part:Small", "occurrence": "Top/Pos0/Pos0/Pos0"},
        {"source": "part:Large", "occurrence": "Top/Pos1/Pos0"},
    ]
    assert "Top" not in svc._models()


def test_conflicting_configurations_survive_multilevel_grouping(svc):
    svc.change_begin("VariantsNested")
    svc.build(part("Valve", "VALVE"))
    for name in ("Small", "Large"):
        svc.build(group(name + "Unit", "part:Valve"))
        svc._get(name + "Unit").resolved.instances[0].source.native_configuration = name
    svc.build(group("Mid", "asm:SmallUnit"))
    top = svc.build(group("Top", "asm:Mid", "asm:LargeUnit"))
    assert not top["rules"]["passed"]
    finding, = [r for r in top["rules"]["findings"] if r["rule"] == "A011"]
    assert finding["target"] == "valve"
    assert {r["occurrence"] for r in finding["members"]} == {"Top/Pos0/Pos0/Pos0", "Top/Pos1/Pos0"}
    assert not svc.validate()["gates"]["rules_no_error"]


def test_bad_child_blocks_parent_even_when_parent_has_no_sites(svc):
    svc.change_begin("Sites")
    svc.build(part("Block", "X001"))
    svc.build(group("Head", "part:Block"))
    svc._get("Head").findings.append(dict(rule="A008", severity="error", target="Seat", message="孔壁"))
    mid = svc.build(group("Mid", "asm:Head", "asm:Head"))
    finding, = [r for r in mid["rules"]["findings"] if r["rule"] == "A010"]
    assert finding["target"] == "Head" and "A008" in finding["message"]
    assert not svc.build(group("Top", "asm:Mid"))["rules"]["passed"]
    assert svc.build(group("Other", "part:Block"))["rules"]["passed"]


def test_configurations_distinguish_variants_of_one_file(svc):
    svc.change_begin("Variants")
    svc.build(part("Block", "X001"))
    for name in ("Left", "Right"):
        svc.build(group(name, "part:Block"))
    svc.build(group("Top", "asm:Left", "asm:Right"))
    children = {k: svc._get(k).resolved for k in ("Left", "Right")}
    for name, child in children.items():
        child.instances[0].source.native_configuration = name
    finding, = rules.assembly_tree_findings(svc._get("Top").resolved, children, {})
    assert {m["configuration"] for m in finding["members"]} == {"Left", "Right"}
