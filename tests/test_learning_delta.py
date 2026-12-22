from pathlib import Path
import os

import pytest

from cadmcp.learn import offline
from cadmcp.learn.aggregate import build_draft
from cadmcp.learn.delta import StudyUnit, plan_delta
from cadmcp.learn.scan import load, scan


def unit(source, *, config="short", digest="a"*64, role="left", version="1"):
    def item(method, sha, uses=None, cfg="common"):
        return dict(method=method, configuration=cfg, sha256=sha, depends_on=uses or {})
    return StudyUnit(source=source, items={
        "actuator": item("stroke"+version, digest, cfg=config),
        "plate": item("plate", "b"*64),
        "pair": item("fit", "c"*64, {role: "actuator", "base": "plate"}),
        "safety": item("pinch", "d"*64, {"fit": "pair"})})


def test_delta_by_content_not_name():
    answer = plan_delta([unit("A")], [unit("B"), unit("C", config="long"), unit("D", config="long")])
    assert answer["counts"] == dict(study=3, reuse=6, await_result=3, verify_input=0)
    assert all(row["reuse_from"]["source"] == "C" for row in answer["items"] if row["action"] == "await_result")
    assert answer["design_checks_required"] and not answer["production_release"]
    renamed = unit("Y")
    renamed.items["new"] = renamed.items.pop("actuator")
    renamed.items["pair"].depends_on["left"] = "new"
    assert plan_delta([unit("X")], [renamed])["counts"]["reuse"] == 4
    assert plan_delta([unit("X")], [unit("X")])["counts"]["reuse"] == 4
    assert plan_delta([unit("X")], [unit("X", role="right")])["counts"]["study"] == 2


def test_batches_schedule_one_owner_before_different_dependents():
    first, second = unit("first", config="long"), unit("second", config="long", role="right")
    plan = plan_delta([unit("old")], [first, second, unit("third", config="long"), unit("unknown", digest=None)])
    motor, pairs, checks = plan["study_batches"]
    assert len(motor) == 1 and motor[0]["source"] == "first" and not motor[0]["requires"]
    assert {r["source"] for r in pairs} == {"first", "second"}
    assert all(r["requires"] == [motor[0]["fingerprint"]] for r in pairs)
    assert {r["requires"][0] for r in checks} == {r["fingerprint"] for r in pairs}
    assert len({r["fingerprint"] for batch in plan["study_batches"] for r in batch}) == plan["counts"]["study"] == 5
    assert plan_delta([first, second], [unit("copy", config="long")])["study_batches"] == []


@pytest.mark.parametrize("changes,expected", [({"digest": "e"*64}, 3), ({"role": "right"}, 2), ({"version": "2"}, 3)])
def test_delta_follows_affected_interfaces_only(changes, expected):
    answer = plan_delta([unit("before")], [unit("after", **changes)])
    assert answer["counts"]["study"] == expected
    assert next(r for r in answer["items"] if r["item"] == "plate")["action"] == "reuse"


def test_incomplete_or_invalid_units():
    assert plan_delta([unit("X")], [unit("Y", digest=None)])["counts"]["verify_input"] == 3
    for bad in ("safety", "absent"):
        u = unit("Y")
        u.items["plate"].depends_on["unknown"] = bad
        with pytest.raises(ValueError):
            plan_delta([], [u])
    with pytest.raises(ValueError):
        plan_delta([], [unit("X"), unit("X")])


def test_standalone_part_counts_once_without_losing_different_observations():
    row = dict(source="solidworks", status="ok", kind="part", file="one", name="one", abs="/one", properties={},
               readback_snapshot=dict(method="standalone_part", source_sha256="a"*64),
               configuration="default", material="steel")
    other = dict(row, file="two", abs="/two")
    assert build_draft([row, other])["records"] == 1
    for change in (dict(configuration="long"), dict(material="brass"), dict(readback_snapshot={}),
                   dict(errors=["missing"]), dict(model_dims=[dict(feature="Boss", value=5)])):
        assert build_draft([row, dict(other, **change)])["records"] == 2


def test_incremental_offline_scan(tmp_path, monkeypatch):
    base = tmp_path / "units"
    base.mkdir()
    corpus = tmp_path / "corpus"
    calls = []

    def reader(file: Path, rec):
        calls.append(file.name)
        rec["texts"] = [file.read_text(encoding="utf-8")]
        if rec["texts"] == ["BAD"]:
            raise ValueError("incomplete")
    monkeypatch.setitem(offline.READERS, "dxf", reader)
    for name in ("one", "two"):
        (base / (name+".dxf")).write_text("ABC", encoding="utf-8")
    assert scan([base], corpus)["reused"] == 1
    changed = base / "three.dxf"
    changed.write_text("ABC", encoding="utf-8")
    assert scan([base], corpus)["reused"] == 1
    rows = load(corpus)
    assert len(rows) == 3 and calls == ["one.dxf"]
    assert {r["name"] for r in rows} == {"one", "two", "three"}
    assert build_draft(rows)["records"] == 1
    stamp = changed.stat()
    changed.write_text("DEF", encoding="utf-8")
    os.utime(changed, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert scan([base], corpus, limit=1)["unchanged"] == 1
    assert calls[-1] == "three.dxf"
    assert build_draft(load(corpus))["records"] == 2
    changed.write_text("BAD", encoding="utf-8")
    assert scan([base], corpus)["error"] == 1
    assert len(load(corpus)) == 2
    assert scan([base], corpus)["error"] == 1
