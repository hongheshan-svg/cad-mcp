import pytest

from cadmcp.assembly_support import AssemblySupport, check_assembly_support


def example():
    frame = dict(file="frame.SLDASM", configuration="feet")
    record = dict(file="machine.SLDASM", kind="assembly", status="ok", errors=[], mass_kg=12,
                  configuration="loaded", components=[dict(name="frame-1", suppressed=False, **frame),
                                                       dict(name="extra", suppressed=True)],
                  assembly_center=dict(status="observed", xyz_mm=[11, 21, 33],
                                       frame="active_document", configuration="loaded"),
                  unresolved_references=["extra"], readback_snapshot=dict(source_sha256="a"*64))
    setup = dict(basis="test", configuration="loaded", source_sha256="a"*64, active={"frame-1": frame},
                 contacts={k: dict(owner="frame-1", document_xyz_mm=xyz)
                           for k, xyz in zip("abc", [[10, 20, 30], [14, 20, 30], [10, 24, 30]])},
                 document_to_floor_mm=[[0, -1, 0, 20], [1, 0, 0, -10], [0, 0, 1, -30], [0, 0, 0, 1]],
                 gravity_m_s2=10)
    return dict(record=record, configuration="loaded", required_supports=["frame-1"], installation=setup)


def run(data):
    return check_assembly_support(AssemblySupport.model_validate(data))


def test_rotated_floor_and_self_weight():
    result = run(example())
    assert not result["blockers"] and not result["production_release"]
    assert result["references"]["suppressed_unresolved"] == ["extra"]
    assert result["center_floor_mm"] == [-1, 1, 3]
    case, = result["calculation"]["cases"]
    assert case["downward_n"] == 120
    assert case["reaction_bounds_n"] == dict(a=[60, 60], b=[30, 30], c=[30, 30])


@pytest.mark.parametrize("path,value,reason", [
    ("record.assembly_center", None, "center_unavailable"),
    ("record.assembly_center.frame", "other", "center_scope_mismatch"),
    ("record.assembly_center.configuration", "other", "center_scope_mismatch"),
    ("record.assembly_center.xyz_mm", [0, 0, 30], "center_not_above_floor"),
    ("record.configuration", "other", "configuration_mismatch"),
    ("record.readback_snapshot", None, "missing_source_hash"),
    ("record.unresolved_references", ["frame-1"], "references_incomplete"),
    ("record.unresolved_references", ["unknown"], "references_incomplete"),
    ("record.unresolved_references", None, "references_incomplete"),
    ("record.errors", ["partial"], "readback_incomplete"),
    ("record.mass_kg", 0, "missing_positive_mass"),
    ("installation", None, "installation_required"),
    ("installation.configuration", "other", "installation_configuration_mismatch"),
    ("installation.source_sha256", "b"*64, "installation_hash_mismatch"),
    ("installation.active.frame-1.file", "other", "active_manifest_mismatch"),
    ("installation.contacts.a.document_xyz_mm", [10, 20, 30.1], "contact_off_floor"),
    ("installation.contacts.b.owner", "other", "contact_owners_mismatch"),
])
def test_blocks_mismatched_evidence(path, value, reason):
    data = example()
    target = data
    *keys, last = path.split(".")
    for key in keys:
        target = target[key]
    target[last] = value
    result = run(data)
    assert reason in result["blockers"] and result["calculation"] is None


def test_inactive_or_ambiguous_frame():
    data = example()
    rows = data["record"]["components"]
    rows[0]["suppressed"] = True
    assert "support_not_active" in run(data)["blockers"]
    rows.append(dict(rows[0], suppressed=False))
    assert "ambiguous_components" in run(data)["blockers"]


def test_reject_reflected_floor():
    data = example()
    data["installation"]["document_to_floor_mm"][0][1] = 1
    with pytest.raises(ValueError, match="rigid"):
        run(data)
