import json
from types import SimpleNamespace

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.machine_work import create, detail
from cadmcp.policy import Policy


def save(file, value):
    file.write_text(json.dumps(value), "utf8")
    return dict(file=str(file), sha256=_sha256(file))


def ref(result):
    return dict(file=result["file"], sha256=result["sha256"])


@pytest.fixture
def project(tmp_path):
    base = tmp_path / "native"
    base.mkdir()
    svc = SimpleNamespace(policy=Policy(tmp_path / "work", tmp_path / "hold", read_allow=[base]))
    for file in ("main.SLDASM", "a.SLDPRT", "a.SLDDRW"):
        (base / file).write_bytes(file.encode())
    active = [dict(instance=name, suppression=2, suppressed=False, saved_path=str(base / "a.SLDPRT"),
                   loaded=str(base / "a.SLDPRT"), configuration=config)
              for name, config in (("A", "left"), ("B", "left"), ("C", "right"))]
    top = active + [dict(instance="D", suppression=0, suppressed=True)]
    machine = dict(top=top, occurrences=top, missing_active=[], outside_copies=[], configuration="main",
                   model=str(base / "main.SLDASM"), source_sha256=_sha256(base / "main.SLDASM"))
    doc = dict(file="a.SLDDRW", reported_dangling=1)
    fields = dict(purchase_rows=[], ecn_rows=[], reused_number=False, number="duplicate")
    catalog = dict(summary=dict(configuration="main", active_occurrences=3, suppressed_occurrences=1), models=[
        dict(model="main.SLDASM", count=0, configurations=["main"], branches=[], kind="assembly", drawings=[], **fields),
        dict(model="a.SLDPRT", count=3, configurations=["left", "right"], branches=["A", "B", "C"], kind="part",
             drawings=[doc], **fields)])
    flags = dict(source_drawings=[dict(drawing="a.SLDDRW", total=1, sha256=_sha256(base / "a.SLDDRW"),
                                       flags=[dict(visible=True, anchor_on_page=True)], visible_anchors_on_page=1)])
    history = dict(rows=[dict(model="a.SLDPRT", code="duplicate", configuration="left", kind="part",
                              model_hash=_sha256(base / "a.SLDPRT"), original=doc, drawing_hash=_sha256(base / "a.SLDDRW"),
                              volume_status="partial", volume_source_conflict=False, volume_conflicts=[], trials=[],
                              mounting_holds=[], mass_mismatch=False, replicas=[dict(version=i) for i in range(13)])])
    inputs = dict(snapshot=dict(machine=machine), catalog=catalog, flags=flags, history=history)

    def run(**extra):
        pairs = {k: save(base / (k + ".json"), v) for k, v in inputs.items()}
        return create(svc, **save(base / "req.json", dict(native_root=str(base), **pairs, **extra)))

    return svc, base, inputs, run


def test_compact_and_paged(project):
    svc, _, _, run = project
    summary = run()
    assert summary["wave_sizes"] == [2, 1]
    assert summary["active_instances"] == 3 and summary["suppressed"] == 1
    assert summary["sources"] == 2 and summary["issue_counts"]["number_conflict"] == 3
    assert summary["issue_counts"]["visible_dangling"] == 2
    assert not summary["production_release"] and "jobs" not in summary
    args = ref(summary)
    item, = detail(svc, **args, issue="volume_partial")["items"]
    assert item["instances"] == 2 and "split_configurations" in item["issues"]
    assert "historical_designer_review" in item["issues"]
    assert detail(svc, **args, job=item["id"])["items"][0]["history"]["versions"] == 13
    page = detail(svc, **args, job=item["id"], section="versions")
    assert len(page["items"]) == page["next_offset"] == 10
    assert detail(svc, **args, job=item["id"], section="versions", offset=10)["items"][-1]["version"] == 12
    with pytest.raises(CadError):
        detail(svc, args["file"], "0"*64)
    with pytest.raises(CadError):
        detail(svc, **args, section="changes")


def test_repeated_plan_and_changed_model(project):
    svc, base, inputs, run = project
    first = ref(run())
    assert run(previous=first)["changed_items"] == 0
    (base / "a.SLDPRT").write_bytes(b"new")
    with pytest.raises(CadError):
        run(previous=first)
    del inputs["history"]
    updated = run(previous=first)
    assert updated["changed_items"] == 2 and not updated["pose_verified"]
    assert updated["affected_branches"]["after"] == 3
    assert detail(svc, **ref(updated), section="changes")["items"][0]["reasons"] == ["sha256"]


@pytest.mark.parametrize("case", ["quantity", "branch", "alias", "escape", "flags", "root", "suppression",
                                  "duplicate", "missing", "stale", "scope", "unknown", "previous"])
def test_invalid_inputs(project, case):
    _, base, inputs, run = project
    machine = inputs["snapshot"]["machine"]
    item = inputs["catalog"]["models"][1]
    row = machine["top"][0]
    extra = {}
    if case == "quantity":
        item["count"] += 1
    if case == "branch":
        item["branches"].pop()
    if case == "alias":
        row["loaded"] = machine["model"]
    if case == "escape":
        item["model"] = "../native/a.SLDPRT"
    if case == "flags":
        inputs["flags"]["source_drawings"][0]["flags"][0]["visible"] = False
    if case == "root":
        machine["source_sha256"] = "0"*64
    if case == "suppression":
        row["suppression"] = 1
    if case == "duplicate":
        row["instance"] = "D"
    if case == "missing":
        machine["missing_active"].append("A")
    if case == "stale":
        (base / "a.SLDDRW").write_bytes(b"x")
    if case == "scope":
        machine["top"] = machine["top"][1:]
    if case == "unknown":
        inputs["history"]["rows"][0]["configuration"] = "other"
    if case == "previous":
        extra["previous"] = save(base / "work.json", dict(rows=[]))
    with pytest.raises(CadError):
        run(**extra)


def test_stable_evidence_skips_repeat_review_but_keeps_urgent_groups(project):
    svc, _, _, run = project
    first = run()
    assert first["recheck_jobs"] == 3 and not first["evidence_unchanged"]
    unchanged = run(previous=ref(first))
    assert unchanged["evidence_unchanged"] and unchanged["unchanged_jobs"] == 3
    assert detail(svc, **ref(unchanged), section="delta")["total"] == 0
    groups = detail(svc, **ref(unchanged), section="urgent")["items"]
    numbers = [g for g in groups if g["issue"] == "number_conflict"]
    assert len(numbers) == 1 and len(set(numbers[0]["jobs"])) == 3
    assert sum(g["issue"] == "visible_dangling" for g in groups) == 2
    assert not unchanged["production_release"] and not unchanged["pose_verified"]


def test_audit_only_change_rechecks_one_configuration_and_parent(project):
    svc, _, inputs, run = project
    before = ref(run())
    inputs["history"]["rows"][0]["replicas"][0]["version"] = 99
    result = run(previous=before)
    assert result["changed_items"] == 0 and result["recheck_jobs"] == 2
    assert not result["evidence_unchanged"] and result["unchanged_jobs"] == 1
    changed = detail(svc, **ref(result), section="delta")["items"]
    assert [i["reasons"] for i in changed] == [["history"], ["dependency"]]
    assert [i["wave"] for i in changed] == [0, 1]
    assert run(previous=ref(result))["evidence_unchanged"]


def test_standard_bom_conflicts_and_incremental_recheck(project):
    svc, base, _, run = project
    rows = [[1, ["产品名称", "规格型号", "品牌", "单位", "需求数量", "零件类型"]],
            [2, ["Part", "a", "Maker", "pcs", 3, "标准件"]]]

    def register():
        source = [dict(file="stock", sheets=[dict(name="list", rows=rows)])]
        return dict(**save(base / "buy.json", source), book="stock", sheet="list", header_row=1)

    first = run(standard_bom=register())
    row, = detail(svc, **ref(first), section="standard_parts")["items"]
    assert row["issues"] == ["ambiguous_model"] and row["active_count"] is None
    assert first["standard_parts"]["linked_instances"] == 3
    assert run(previous=ref(first), standard_bom=register())["evidence_unchanged"]
    stale = register()
    rows[1][1][2] = "Changed"
    result = run(previous=ref(first), standard_bom=register())
    changed = detail(svc, **ref(result), section="delta")["items"]
    assert [r["reasons"] for r in changed] == [["standard_evidence"]]*2 + [["dependency"]]
    with pytest.raises(CadError):
        run(standard_bom=stale)
    assert run(previous=ref(result))["recheck_jobs"] == 3


def test_suppressed_change_and_withdrawn_review_do_not_disappear(project):
    svc, _, inputs, run = project
    before = ref(run())
    inputs["snapshot"]["machine"]["top"][-1]["instance"] = "E"
    result = run(previous=before)
    changed = detail(svc, **ref(result), section="delta")["items"]
    assert [r["reasons"] for r in changed] == [["suppression"]]
    del inputs["history"]
    revised = run(previous=ref(result))
    assert revised["recheck_jobs"] == 2
    assert not revised["evidence_unchanged"] and not revised["production_release"]


def test_report_only_change_is_not_a_stable_replay(project):
    svc, _, inputs, run = project
    first = run()
    inputs["catalog"]["summary"]["revision"] = "updated"
    result = run(previous=ref(first))
    assert not result["evidence_unchanged"] and result["recheck_jobs"] == 1
    assert detail(svc, **ref(result), section="delta")["items"][0]["reasons"] == ["source_report"]


def test_job_shows_only_compact_corner_diagnostics(project):
    svc, _, inputs, run = project
    row = inputs["history"]["rows"][0]
    row["volume_conflicts"] = [dict(model_hash="b"*64, reason="volume mismatch",
                                    corner_review=dict(expected=4, matched=1, missing=["private details"],
                                                       consistent_with_square_corners=True))]
    args = ref(run())
    job, = detail(svc, **args, issue="volume_conflict")["items"]
    result, = detail(svc, **args, job=job["id"])["items"]
    sample, = result["history"]["samples"]
    assert sample["corner_review"] == dict(expected=4, matched=1, consistent_with_square_corners=True)
    assert not result["production_release"]
