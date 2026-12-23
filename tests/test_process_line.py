import asyncio
import json

import pytest
from pydantic import ValidationError

from cadmcp.changeset import _sha256
from cadmcp.gateway import server
from cadmcp.line_plan import ProcessLine, plan_process_line
from test_station_input import _diagram_call, _fork, setup, slides
import retired_entries as retired


def call(request):
    return asyncio.run(retired.mcp.call_tool("cad_plan_process_line", {"request": request})).structured_content


def example(tmp_path, monkeypatch):
    _, _, args, _, _, flow, _ = setup(tmp_path, monkeypatch)
    flow.write_bytes(slides(actions=["检测", "要求节拍时间不超过4.5秒", "上料储料时间≥1min", "3组检测模块"]))
    req = args["request"]
    for key in ("station", "snapshot_sha256", "product_sha256"):
        del req[key]
    case = dict(name="normal", basis="trial", unload_ms=500, load_ms=1000, return_ms=3000, autonomous_ms=12000)
    req.update(process=str(flow), process_sha256=_sha256(flow),
               service=dict(operation_anchor="1/9/1", cycle_anchor="1/9/2", basis="trial only",
                            module_name="检测模块", count_anchor="1/9/4", cases=[case]))
    return req


def test_round_robin_and_digest(tmp_path, monkeypatch):
    request = example(tmp_path, monkeypatch)
    result = call(request)
    assert result["ok"] and result["status"] == "hold" and not result["production_release"]
    assert result["feed_window"]["minimum_cycles_at_limit"] == 14
    assert result["handoffs"] == [dict(before="1/9/1", after="2/9/1", routes=["OK"])]
    study = result["service"]
    assert study["min_active_for_bounds"] == 3 and study["handler_slack_ms"] == 0
    assert study["declared_count"] == 3 and not study["parallelism_verified"] and not study["timing_verified"]
    two, three = study["trials"]
    assert two["conflicts"] == ["nest"] and two["pitch_required_ms"] == 6750
    assert three["within_limit"] and three["nest_slack_ms"] == 0
    root = tmp_path / "ws"
    station = {k: request[k] for k in ("project", "revision", "pages", "process_sha256", "feed_window")}
    station.update(station="trial", product_sha256=_sha256(root / "Sample.SLDASM"),
                   snapshot_sha256=_sha256(root / "record.json"), scenarios=result["scenarios"])
    args = dict(product=str(root / "Sample.SLDASM"), snapshot=str(root / "record.json"),
                process=request["process"], request=station)
    bound = asyncio.run(retired.mcp.call_tool("cad_read_station_inputs", args)).structured_content
    assert bound["source_hashes_verified"] and len(bound["scenarios"]) == 1
    request["process_sha256"] = "1" * 64
    assert "error" in call(request)


def test_observed_module_count_is_bound_and_does_not_replace_process_count(tmp_path, monkeypatch):
    req = example(tmp_path, monkeypatch)
    model = tmp_path/"ws"/"Sample.SLDASM"
    record = tmp_path/"ws"/"as-built.json"
    pin = req["service"]["observation"] = dict(basis="one test nest", assembly=str(model),
        assembly_sha256=_sha256(model), configuration="run", snapshot=str(record), section="machine",
        parent="line", module_model="test.sldasm", module_configuration="A")

    def row(instance, suppressed=False, name="test.sldasm"):
        return dict(instance=instance, saved_path=name, loaded=name, configuration="A", suppressed=suppressed)

    rows = [row("line", name="parent.sldasm"), row("line/test-1"), row("line/test-2", True),
            row("line/test-1/nested"), row("spare")]
    data = dict(model=str(model), source_sha256=_sha256(model), configuration="run",
                missing_active=[], outside_copies=[], occurrences=rows)

    def plan():
        record.write_text(json.dumps(dict(machine=data)), "utf8")
        pin["snapshot_sha256"] = _sha256(record)
        return call(req)

    report = plan()
    service = report["service"]
    obs = service["observation"]
    assert obs["active"] == 1 and obs["suppressed"] == ["line/test-2"]
    assert not obs["matches_declared"] and service["declared_count"] == 3
    assert obs["conflicts"] == ["nest"] and obs["pitch_required_ms"] == 13500
    assert not obs["channel_count_verified"] and not report["production_release"]
    assert any("工艺标注 3 组" in issue for issue in report["unresolved"])
    record.write_bytes(b"{}")
    assert call(req)["error"]["code"] == "CHECKS_NOT_PASSED"
    for key, value in [("loaded", "other.sldasm"), ("configuration", "B"), ("suppressed", 0)]:
        original = rows[1][key]
        rows[1][key] = value
        assert plan()["error"]["code"] == "SPEC_INVALID"
        rows[1][key] = original
    rows[0]["suppressed"] = True
    assert plan()["error"]["code"] == "SPEC_INVALID"
    rows[0]["suppressed"] = False
    rows.append(rows[1])
    assert plan()["error"]["code"] == "SPEC_INVALID"
    rows.pop()
    model.write_bytes(b"changed")
    assert plan()["error"]["code"] == "CHECKS_NOT_PASSED"


def test_mixed_phases_and_handler_bottleneck(tmp_path, monkeypatch):
    request = example(tmp_path, monkeypatch)
    service = request["service"]
    service["cases"].append(dict(name="reject", basis="trial", unload_ms=501, load_ms=999,
                                 return_ms=3000, autonomous_ms=1000))
    service.update(trial_counts=[12], count_anchor=None)
    study = call(request)["service"]
    assert study["min_active_for_bounds"] is None and study["declared_count"] is None
    assert study["trials"][0]["conflicts"] == ["handler"] and study["handler_slack_ms"] == -1
    service["cases"][0]["return_ms"] = service["cases"][1]["return_ms"] = 2900
    study = call(request)["service"]
    assert study["min_active_for_bounds"] == 4
    assert study["trials"][0]["pitch_required_ms"] == 4401
    service["cases"][0]["return_ms"] = service["cases"][1]["return_ms"] = 1000
    study = call(request)["service"]
    assert study["trials"][0]["pitch_required_ms"] == 3376


def test_fork_and_caption_ambiguity(tmp_path, monkeypatch):
    _, r = _diagram_call(tmp_path, monkeypatch, _fork())
    req = ProcessLine(project="P", revision="1", pages=[1], flow_diagram=r["flow_diagram"],
                      process=str(tmp_path / "ws" / "Flow.pptx"), process_sha256=r["process_sha256"])
    result = call(req.model_dump(mode="json"))
    assert len(result["operations"]) == 4 and len(result["handoffs"]) == 3
    assert len(result["handoffs"][0]["routes"]) == 2
    assert not result["process_order_verified"] and not result["cycle_candidates"]
    rows = result["paragraphs"]
    draft = result["flow_diagram"]
    rows.update({"2/1/1": "检测机构", "2/2/1": "检测机构", "2/3/1": "检检测机构"})
    draft["linked_labels"] = [dict(anchor=a) for a in rows if a.startswith("2/")]
    result = plan_process_line(req, rows, draft)
    inspection = next(t for t in result["operations"] if t["action"] == "检测")
    assert inspection["equipment_candidates"] == ["2/1/1", "2/2/1"]
    assert result["unassigned_labels"] == ["2/3/1"]


@pytest.mark.parametrize("bad", ["cycle", "duplicate", "name", "missing", "source", "graph", "counter", "target"])
def test_fail_closed(tmp_path, monkeypatch, bad):
    request = example(tmp_path, monkeypatch)
    service = request["service"]
    steps = request["scenarios"][0]["steps"]
    if bad == "cycle":
        steps[1]["after"] = ["exit"]
    elif bad == "duplicate":
        steps[1]["anchor"] = steps[0]["anchor"]
    elif bad == "name":
        service["module_name"] = "另一模块"
    elif bad == "missing":
        service["operation_anchor"] = "1/9/4"
    elif bad == "source":
        service["cycle_anchor"] = "1/9/3"
    elif bad == "graph":
        steps[0]["after"] = ["missing"]
    elif bad == "counter":
        service["count_anchor"] = "2/9/1"
    else:
        service["cases"].append(service["cases"][0])
    assert "error" in call(request)


def test_discovery_without_order_or_exact_timing(tmp_path, monkeypatch):
    request = example(tmp_path, monkeypatch)
    request.update(service=None, feed_window=None, scenarios=[])
    rows = {"1/9/1": "单循环大约95秒。", "1/9/2": "节拍≤0秒", "1/9/3": "换款需更换4组工装"}
    result = plan_process_line(ProcessLine(**request), rows, None)
    assert not result["operations"] and not result["cycle_candidates"] and result["unresolved"]
    with pytest.raises(ValidationError):
        ProcessLine(**dict(request, pages=[True]))
