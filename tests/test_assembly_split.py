import pytest

from cadmcp.assembly_split import SplitCheck, check_split
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate


def fixture():
    def row(path, name, pose):
        return dict(path=path, name=name, definition=name, matrix_mm=pose)

    def at(x):
        return translate(x, 0, 0)

    installed = matmul(at(100), rotate_xyz(0, 0, 90))
    master = [row([], "Master", at(0)), row(["first"], "Frame", installed),
              row(["single"], "Pad", at(200))]
    module = [row([], "Frame", at(5))]
    for key, x in [("a", 10), ("b", 20)]:
        master.extend([row(["first", key], "Door", matmul(installed, at(x))),
                       row(["first", key, "pin"], "Pin", matmul(installed, at(x+1)))])
        module.extend([row(["copy"+key], "Door", at(x+5)),
                       row(["copy"+key, "pin"], "Pin", at(x+6))])
    return dict(master=dict(sha256="a"*64, rows=master), modules=[dict(sha256="b"*64, rows=module)])


def test_transformed_module_and_direct_part():
    r = check_split(SplitCheck(**fixture()))
    assert r["passed"] and not r["production_release"] and not r["source_verified"]
    assert r["direct_leaves"][0]["name"] == "Pad"
    assert len(r["comparisons"][0]["poses"]["matches"]) == 4


@pytest.mark.parametrize("change", ["shift", "rotate", "reparent", "missing", "wrong_root", "duplicate"])
def test_bad_split(change):
    f = fixture()
    module = f["modules"][0]["rows"]
    if change == "shift":
        module[-1]["matrix_mm"][1][3] += .01
    if change == "rotate":
        module[-1]["matrix_mm"] = matmul(module[-1]["matrix_mm"], rotate_xyz(0, 0, 1))
    if change == "reparent":
        module[-1]["path"], module[2]["path"] = module[2]["path"], module[-1]["path"]
    if change == "missing":
        module.pop()
    if change == "wrong_root":
        module[0]["name"] = "Other"
    if change == "duplicate":
        master = f["master"]["rows"]
        master.extend([dict(r, path=["second", *r["path"][1:]]) for r in master if r["path"][:1] == ["first"]])
    report = check_split(SplitCheck(**f))
    assert not report["passed"]
    if change == "duplicate":
        assert report["top_coincidences"]
    if change == "reparent":
        result = report["comparisons"][0]
        assert result["same_structure"] and result["poses"]["passed"] and len(result["parent_mismatches"]) == 2


def test_independent_export_required():
    f = fixture()
    f["modules"][0]["sha256"] = f["master"]["sha256"]
    with pytest.raises(ValueError, match="independent"):
        check_split(SplitCheck(**f))


def breakdown(rows):
    from cadmcp.assembly_breakdown import plan_breakdown
    from cadmcp.assembly_split import LocatedTree
    return plan_breakdown(LocatedTree(sha256="a"*64, rows=rows))


def test_breakdown_orders_shared_inputs_and_retains_direct_parts():
    rows = fixture()["master"]["rows"]
    rows.append(dict(rows[-1], path=["direct"], matrix_mm=translate(-10, 0, 0)))
    result = breakdown(rows)
    assert breakdown(rows[::-1]) == result
    tasks = {r["name"]: r for r in result["tasks"]}
    assert tasks["Pin"]["instances"] == 3
    assert tasks["Master"]["per_parent"] == {"Frame": 1, "Pad": 1, "Pin": 1}
    assert tasks["Frame"]["per_parent"] == {"Door": 2}
    assert [r["level"] for r in result["tasks"]] == [0, 0, 1, 2, 3]
    assert not any(t["requires_pose_review"] for t in tasks.values())
    assert not result["production_release"]


def test_breakdown_refuses_different_structure():
    rows = fixture()["master"]["rows"][:-1]
    result = breakdown(rows)
    assert result["structure_conflicts"][0]["definition"] == "Door"
    assert result["tasks"] == []


@pytest.mark.parametrize("change", ["flex", "coincident", "rigid"])
def test_breakdown_checks_relative_and_global_locations(change):
    rows = fixture()["master"]["rows"]
    if change == "flex":
        rows[-1]["matrix_mm"][0][3] += .1
    elif change == "coincident":
        rows.append(dict(rows[-1], path=["direct"]))
    else:
        for row in rows[-2:]:
            row["matrix_mm"] = matmul(rotate_xyz(0, 0, 30), row["matrix_mm"])
    result = breakdown(rows)
    tasks = {r["name"]: r for r in result["tasks"]}
    assert bool(result["coincident"]) == (change == "coincident")
    assert bool(tasks["Door"]["pose_issues"]) == (change == "flex")
    assert tasks["Master"]["requires_pose_review"] == (change != "rigid")
    assert not tasks["Pad"]["requires_pose_review"]


def supply(case):
    from cadmcp.assembly_supply import SupplyCheck, check_supply

    def line(row, key, *paths):
        return dict(document_sha256="f"*64, sheet="Parts", row=row, number=key, title="Item", revision="A",
                    unit="pc", quantity=len(paths), definition=key, paths=paths)

    master = fixture()["master"]
    lines = [line(3, "Frame", ["first"]), line(4, "Pad", ["single"])]
    if case == "root":
        lines = [line(5, "Master", [])]
    if case == "nested":
        lines.append(line(5, "Pin", ["first", "a", "pin"], ["first", "b", "pin"]))
    if case == "missing":
        lines.pop()
    if case == "wrong":
        lines[0]["paths"] = [["first", "b"]]
    if case == "quantity":
        lines[0]["quantity"] = 2
    if case == "duplicate":
        lines.append(dict(lines[0], row=6))
    if case == "code":
        lines[0]["number"] = "Pad"
    if case == "row":
        lines[1]["row"] = 3
    return check_supply(SupplyCheck(master=master, lines=lines))


def test_supply_preserves_drawing_tasks_and_detects_double_purchase():
    report = supply("clear")
    assert report["coverage_consistent"] and report["review_task_count"] == 5
    assert not report["production_release"] and not report["source_verified"]
    assert report["lines"][0]["included_descendants"] == 4
    assert not report["lines"][0]["exact_label"]
    assert supply("root")["lines"][0]["included_descendants"] == 6
    overlap = supply("nested")
    assert not overlap["coverage_consistent"] and len(overlap["overlapping_paths"]) == 2
    assert overlap["overlapping_paths"][0]["ancestor"] == ["first"]
    missing = supply("missing")
    assert not missing["coverage_consistent"] and missing["uncovered_leaves"] == [["single"]]
    mismatch = supply("quantity")
    assert not mismatch["coverage_consistent"] and mismatch["lines"][0]["quantity_delta"] == 1


@pytest.mark.parametrize("case", ["duplicate", "wrong", "code", "row"])
def test_invalid_supply_assignments(case):
    with pytest.raises(ValueError):
        supply(case)


def definition_report(rows):
    from cadmcp.assembly_breakdown import DefinitionTree, plan_definition_review
    return plan_definition_review(DefinitionTree(sha256="a"*64, rows=[
        {k: v for k, v in row.items() if k != "matrix_mm"} for row in rows]))


@pytest.mark.parametrize("label", ["Pin", "pin", " pin  "])
def test_definition_plan_keeps_ambiguous_parts_and_blocks_only_ancestors(label):
    rows = fixture()["master"]["rows"]
    rows.append(dict(rows[-1], definition="spare", name=label, path=["direct"]))
    report = definition_report(rows)
    assert report == definition_report(rows[::-1])
    assert report["name_collisions"] == [["Pin", "spare"]]
    assert not report["poses_checked"] and not report["identity_verified"]
    tasks = {t["definition"]: t for t in report["tasks"]}
    evidence, = report["collision_evidence"]
    assert evidence["status"] == "leaves_only"
    assert evidence["used_by"] == {"Pin": {"Door": 1}, "spare": {"Master": 1}}
    assert tasks["spare"]["name"] == label
    assert tasks["spare"]["paths"] == [["direct"]]
    assert tasks["Pin"]["instances"] == 2
    assert tasks["Door"]["blocked_by"] == ["Pin"]
    assert tasks["Master"]["blocked_by"] == ["Frame", "spare"]
    assert not tasks["Pad"]["requires_identity_review"]
    assert "coincident" not in report


@pytest.mark.parametrize("field,value", [("name", "  "), ("name", "Pin\n"), ("definition", "Pin "),
                                         ("path", [" padded"])])
def test_definition_review_only_allows_padding_in_nonempty_display_names(field, value):
    rows = fixture()["master"]["rows"]
    rows[-1][field] = value
    with pytest.raises(ValueError):
        definition_report(rows)


def test_definition_plan_distinguishes_repeated_and_recursive_definitions():
    rows = fixture()["master"]["rows"]
    rows[1]["name"] = "Master"
    result = definition_report(rows)
    assert result["name_collisions"] == [["Frame", "Master"]]
    rows[1]["definition"] = "Master"
    with pytest.raises(ValueError, match="recursive"):
        definition_report(rows)


def test_definition_plan_detects_hidden_child_identity_change():
    rows = fixture()["master"]["rows"]
    rows[-1]["definition"] = "Pin-2"
    result = definition_report(rows)
    assert result["tasks"] == [] and result["structure_conflicts"][0]["definition"] == "Door"
    rows[-1].update(definition="Pin", name="Post")
    with pytest.raises(ValueError, match="multiple labels"):
        definition_report(rows)


@pytest.mark.parametrize("extra,status", [
    ([], "mixed_depth"), (["Pin"], "same_inputs"), (["Pin", "Pin"], "different_inputs"),
    (["Other"], "different_inputs"),
])
def test_same_name_assembly_compares_usage_per_parent(extra, status):
    rows = fixture()["master"]["rows"]
    rows.append(dict(path=["third"], definition="Door2", name="door "))
    rows.extend(dict(path=["third", str(i)], definition=k, name=k) for i, k in enumerate(extra))
    report = definition_report(rows)
    evidence, = report["collision_evidence"]
    assert evidence["status"] == status
    assert evidence["used_by"] == {"Door": {"Frame": 2}, "Door2": {"Master": 1}}
    assert evidence["definitions"] == ["Door", "Door2"]
    if status == "same_inputs":
        assert evidence["input_groups"] == [["Door", "Door2"]]
        assert not evidence["differing_inputs"]
    else:
        assert evidence["input_groups"] == [["Door"], ["Door2"]]
        expected = {"Pin": {"Door": 1}}
        for key in set(extra):
            expected.setdefault(key, {})["Door2"] = extra.count(key)
        assert evidence["differing_inputs"] == expected
    assert all(t["requires_identity_review"] for t in report["tasks"] if t["definition"].startswith("Door"))
    assert report == definition_report(rows[::-1])


def test_name_collision_in_inconsistent_tree_has_no_usage_evidence():
    rows = fixture()["master"]["rows"]
    rows[-1]["definition"] = "spare"
    report = definition_report(rows)
    assert report["structure_conflicts"] and report["name_collisions"]
    assert not report["collision_evidence"]


def geometry_request():
    rows = [dict(path=[], definition="#1", name="Root"),
            dict(path=["a"], definition="#2", name="P-01 Left"),
            dict(path=["b"], definition="#3", name="p-01 Right"),
            dict(path=["c"], definition="#2", name="P-01 Left")]
    solids = [dict(definition="#2", name="P-01 Left", local_size_mm=[1, 4, 5], body_volumes_mm3=[3, 1]),
              dict(definition="#3", name="p-01 Right", local_size_mm=[2, 4, 5], body_volumes_mm3=[2, 3])]
    return dict(sha256="b"*64, rows=rows, geometry=dict(sha256="b"*64, solids=solids,
                production_release=False, identity_verified=False))


def test_attach_geometry_tracks_repeated_installations_and_number_conflict():
    from cadmcp.assembly_breakdown import DefinitionTree, plan_definition_review
    request = geometry_request()
    report = plan_definition_review(DefinitionTree(**request))
    assert report["geometry_coverage"] == dict(measured=2, unresolved=0, missing=0, measured_bodies=4,
                                               measured_body_occurrences=6)
    assert not report["name_collisions"] and not report["source_verified"]
    candidate, = report["number_candidates"]
    assert candidate["candidate"] == "P-01"
    assert candidate["geometry_comparison"] == dict(status="measures_only",
              local_size_span_mm=[1, 0, 0], volume_span_mm3=[1, 0])
    assert report["tasks"][-1]["blocked_by"] == ["#2", "#3"]
    request["geometry"]["solids"][1]["body_volumes_mm3"] = [2]
    report = plan_definition_review(DefinitionTree(**request))
    assert report["number_candidates"][0]["geometry_comparison"]["status"] == "body_count_differs"
    request["geometry"]["solids"] = [dict(definition="#2", name="P-01 Left", unresolved="invalid")]
    report = plan_definition_review(DefinitionTree(**request))
    assert report["number_candidates"][0]["geometry_comparison"] == {"status": "incomplete"}
    assert report["geometry_coverage"]["missing"] == report["geometry_coverage"]["unresolved"] == 1


@pytest.mark.parametrize("change", ["digest", "duplicate", "assembly", "label", "nonfinite", "release"])
def test_reject_unbound_leaf_geometry(change):
    from cadmcp.assembly_breakdown import DefinitionTree, plan_definition_review
    request = geometry_request()
    geom = request["geometry"]
    part = geom["solids"][0]
    if change == "digest":
        geom["sha256"] = "f"*64
    elif change == "duplicate":
        geom["solids"].append(part)
    elif change == "assembly":
        part.update(definition="#1", name="Root")
    elif change == "label":
        part["name"] += " "
    elif change == "nonfinite":
        part["body_volumes_mm3"] = [float("inf")]
    elif change == "release":
        geom["production_release"] = True
    with pytest.raises(ValueError):
        plan_definition_review(DefinitionTree(**request))
