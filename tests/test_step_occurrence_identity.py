"""Usage ID, pose and solid references must survive a repeated product definition."""
from cadmcp.learn.step_review import review_step
from test_step_placement import assembly


def _scene():
    raw = assembly()
    for n, label in ((100, "left"), (110, "right"), (120, "pin")):
        raw = raw.replace(f"#{n}=NEXT_ASSEMBLY_USAGE_OCCURRENCE('','',$".encode(),
                          f"#{n}=NEXT_ASSEMBLY_USAGE_OCCURRENCE('{label}','joint''s #123',$".encode())
    # Placement and entity tracing only. No geometry validation is claimed.
    raw = raw.replace(b"'pin',(#75)", b"'pin',(#75,#200)")
    return raw.replace(b"DATA;", b"""DATA;
#200=MANIFOLD_SOLID_BREP('literal #201',#201);
#201=CLOSED_SHELL('',(#202));
#202=CARTESIAN_POINT('',(1.,2.,3.));""")


def _review(tmp_path, raw):
    path = tmp_path/"scene.step"
    path.write_bytes(raw)
    return review_step(path, poses=True)


def test_reused_leaf_keeps_parent_identifiers_and_exposes_swapped_labels(tmp_path):
    raw = _scene()
    swapped = raw.replace(b"'left'", b"'tmp'").replace(b"'right'", b"'left'").replace(b"'tmp'", b"'right'")
    a, b = (_review(tmp_path, data) for data in (raw, swapped))
    assert a["locations"] == b["locations"] and a["exchange"] == b["exchange"]
    info = a["occurrence_identity"]
    assert info["status"] == "bound" and not info["native_verified"] and not info["geometry_verified"]
    left, right = info["leaves"]
    assert left["identifiers"] == ["left", "pin"] and right["identifiers"] == ["right", "pin"]
    assert left["usage_name"] == "joint's #123" and left["reference_designator"] is None
    assert left["brep_sha256"] == right["brep_sha256"]
    assert left["matrix_mm"] != right["matrix_mm"]
    assert b["occurrence_identity"]["leaves"][0]["identifiers"] == right["identifiers"]


def test_file_local_numbering_is_not_solid_identity(tmp_path):
    raw = _scene()
    numbered = raw.replace(b"#202", b"#320").replace(b"#200", b"#310")
    changed = raw.replace(b"(1.,2.,3.)", b"(2.,1.,3.)")
    rows = [_review(tmp_path, data)["occurrence_identity"]["leaves"][0] for data in (raw, numbered, changed)]
    assert len({r["name"] for r in rows}) == len({r["definition"] for r in rows}) == 1
    assert rows[0]["brep_sha256"] == rows[1]["brep_sha256"] != rows[2]["brep_sha256"]


def test_unproven_identity_keeps_placement_results(tmp_path):
    data = _scene()
    for raw in (assembly(), data.replace(b"'right'", b"'left'"), data.replace(b"#202=", b"#210="),
                data.replace(b"'pin',(#75,#200)", b"'pin',(#75)")):
        report = _review(tmp_path, raw)
        assert len(report["locations"]) == 4
        assert report["occurrence_identity"]["status"] == "unresolved"
        assert "leaves" not in report["occurrence_identity"]
