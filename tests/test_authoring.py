import hashlib
import json
from types import SimpleNamespace

import anyio
import httpx
import pytest

from cadmcp.authoring import author_submission
from cadmcp.ir import DrawingSpec, PartSpec, ViewSpec
from scripts.win.accept_commercial import (REQUIRED_CAPABILITIES, ROOT, file_digest, fixture, hollow_shaft_fixture,
                                           read_authored_submission, revised_plate_specification, verify_published_specifications,
                                           verify_submitted_build, workflow)


def submission_text(pad_count=2):
    plate, pad, assembly = fixture("model", pad_count=pad_count)
    models = dict(plate=plate, pad=pad, assembly=assembly, shaft=hollow_shaft_fixture("model"))
    drawings = {role: {"model": spec["name"], "title_block": {"designer": "Reviewer"}, "broken_view": False}
                for role, spec in models.items()}
    return json.dumps({**models, "drawings": drawings}, ensure_ascii=False, indent=2)


def completion(text, reason="stop"):
    return httpx.Response(200, json={
        "id": "completion-1", "model": "observed-model", "usage": {"prompt_tokens": 97, "completion_tokens": 254},
        "choices": [{"finish_reason": reason, "message": {"content": text}}],
    })


@pytest.mark.parametrize("needs_repair", [False, True])
def test_authoring_keeps_original_spec_and_retries_with_validation_feedback(tmp_path, needs_repair):
    accepted = submission_text()
    wrong = json.loads(accepted)
    wrong["plate"]["features"][0]["pattern"]["dx"] = 51
    drafts = ([json.dumps(wrong, ensure_ascii=False)] if needs_repair else []) + [accepted]
    calls = []

    def serve(request):
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-key"
        data = json.loads(request.content)
        assert data["response_format"] == {"type": "json_object"} and "tools" not in data
        assert "提交格式 JSON Schema" in data["messages"][0]["content"]
        assert "target marker" in data["messages"][1]["content"] and "Excluded CLI" not in data["messages"][1]["content"]
        if calls:
            assert data["messages"][:2] == calls[0]["messages"]
            assert data["messages"][2] == {"role": "assistant", "content": drafts[0]}
            assert "centered at X" in data["messages"][3]["content"]
        calls.append(data)
        return completion(drafts[len(calls) - 1])

    output = tmp_path / "author"
    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        report = author_submission("# target marker\n\n## 提交规格\nExcluded CLI", cad="nx", model="requested-model",
                                   base_url="http://localhost/v1", output=output, client=client, api_key="test-key")
    assert report["status"] == "accepted"
    assert report["first_pass"] is not needs_repair
    assert report["rework_attempts"] == int(needs_repair)
    assert report["attempts"][-1]["model"] == "observed-model"
    assert report["attempts"][-1]["usage"]["completion_tokens"] == 254
    assert (output / report["submission"]["file"]).read_bytes() == accepted.encode()
    assert report["submission"]["sha256"] == hashlib.sha256(accepted.encode()).hexdigest()
    assert (output / "attempt-01.txt").read_bytes() == drafts[0].encode()
    assert all(b"test-key" not in file.read_bytes() for file in output.iterdir())


def test_authoring_exhaustion_never_creates_a_valid_submission(tmp_path):
    output = tmp_path / "author"
    text = submission_text()
    with httpx.Client(transport=httpx.MockTransport(lambda _: completion(text, "length"))) as client:
        report = author_submission("brief", cad="nx", model="model", base_url="http://localhost/v1", output=output,
                                   client=client, attempts=2)
    assert report["status"] == "failed" and report["rework_attempts"] == 1
    assert not report["first_pass"] and not (output / "submission.json").exists()
    assert {item["finish_reason"] for item in report["attempts"]} == {"length"}
    assert (output / "authoring.json").is_file()


def test_authoring_records_http_failure_without_retrying_or_exposing_error_body(tmp_path):
    output = tmp_path / "author"
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(401, text="credential echo"))) as client:
        report = author_submission("brief", cad="nx", model="model", base_url="http://localhost/v1", output=output, client=client)
    assert report["status"] == "failed"
    assert report["attempts"] == [{"number": 1, "status": "request_failed", "feedback": "Model endpoint returned HTTP 401"}]
    assert not (output / "submission.json").exists() and "credential echo" not in (output / "authoring.json").read_text(encoding="utf-8")


@pytest.mark.parametrize(("cad", "pad_count"), [("nx", 2), ("solidedge", 2), ("inventor", 1), ("creo", 1)])
def test_schema_constrained_authoring_sends_work_order_schema(tmp_path, cad, pad_count):
    def serve(request):
        payload = json.loads(request.content)
        format_ = payload["response_format"]
        assert format_["type"] == "json_schema"
        schema = format_["json_schema"]["schema"]
        assert set(schema["required"]) == {"plate", "pad", "assembly", "shaft", "drawings"}
        assert "parameters" in schema["$defs"]["PlateSpec"]["required"]
        assert "type" in schema["$defs"]["ExtrudeBase"]["required"]
        assert "shape" in schema["$defs"]["Rect"]["required"]
        assert "feature" in schema["$defs"]["Hole"]["required"]
        assert "type" in schema["$defs"]["ShaftBase"]["required"]
        assert set(schema["$defs"]["DrawingSpec"]["properties"]) == {"model", "title_block"}
        assert schema["$defs"]["ShaftDrawingSpec"]["properties"]["broken_view"]["const"] is False
        defs = schema["$defs"]
        assert defs["PlateSpec"]["properties"]["base"] == {"$ref": "#/$defs/PlateBase"}
        assert defs["PlateBase"]["properties"]["thickness"]["const"] == "Thickness"
        assert defs["PlateSpec"]["properties"]["parameters"]["required"] == ["Thickness"]
        assert defs["PlateSpec"]["properties"]["parameters"]["properties"]["Thickness"]["const"] == 8
        assert defs["PadSpec"]["properties"]["base"] == {"$ref": "#/$defs/ExtrudeBase"}
        assert defs["ShaftSpec"]["properties"]["parameters"]["required"] == ["SeatLength"]
        assert defs["ShaftSpec"]["properties"]["parameters"]["properties"]["SeatLength"]["const"] == 20
        assert defs["ShaftBase"]["properties"]["steps"]["prefixItems"][0] == {"$ref": "#/$defs/DrivenShaftStep"}
        assert defs["DrivenShaftStep"]["properties"]["length"]["const"] == "SeatLength"
        assert defs["ShaftStep"]["properties"]["length"]["type"] == "number"
        assembly = defs["AssemblySpec"]["properties"]
        assert assembly["parameters"]["required"] == ["Seat"]
        assert assembly["components"]["prefixItems"] == [{"$ref": "#/$defs/BaseComponentSpec"}, {"$ref": "#/$defs/PadComponentSpec"}]
        base = defs["BaseComponentSpec"]["properties"]
        pad = defs["PadComponentSpec"]["properties"]
        assert base["id"]["const"] == "base" and "place" not in base
        assert pad["id"]["const"] == "pad" and "place" in defs["PadComponentSpec"]["required"]
        place = pad["place"]["properties"]
        assert place["to"]["const"] == "base.CS_Origin"
        assert place["offset"]["prefixItems"] == [{"const": 0}, {"const": 0}, {"const": "Seat"}]
        if pad_count == 2:
            array = pad["array"]["properties"]
            assert array["count"]["const"] == 2
            assert array["step"]["prefixItems"][1:] == [{"const": 0}, {"const": 0}]
        else:
            assert "array" not in pad
        draft = json.loads(submission_text(pad_count))
        if cad == "solidedge":
            section = defs["SectionSpec"]["properties"]
            assert (section["kind"]["const"], section["view"]["const"], section["label"]["const"]) == ("full", "front", "B")
            draft["drawings"]["assembly"]["sections"] = [{"kind": "full", "view": "front", "at": [3], "label": "B"}]
        return completion(json.dumps(draft, ensure_ascii=False))

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        report = author_submission("brief", cad=cad, model="model", base_url="http://localhost/v1",
                                   output=tmp_path / "author", client=client, json_schema=True)
    assert report["status"] == "accepted" and report["response_format"] == "json_schema"


def test_authoring_identifies_wrong_source_then_explains_the_pose_repair(tmp_path):
    valid = submission_text()
    draft = json.loads(valid)
    pad = draft["assembly"]["components"][1]
    pad["array"]["step"] = [0, 0, 22]
    wrong_pose = json.dumps(draft)
    pad["source"] = "asm:model_fixture"
    wrong_link = json.dumps(draft)
    drafts = iter([wrong_link, wrong_pose, valid])
    replies = []

    def serve(request):
        messages = json.loads(request.content)["messages"]
        if len(messages) == 4:
            replies.append(messages[-1]["content"])
        return completion(next(drafts))

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        report = author_submission("brief", cad="nx", model="model", base_url="http://localhost/v1",
                                   output=tmp_path / "author", client=client)
    assert report["status"] == "accepted" and report["rework_attempts"] == 2
    assert "'pad' must use source 'part:model_pad', got 'asm:model_fixture'" in replies[0]
    assert 'pad.place.offset = [0, 0, "Seat"]' in replies[1] and "step = [22, 0, 0]" in replies[1]
    assert (tmp_path / "author" / "submission.json").read_text(encoding="utf-8") == valid


@pytest.mark.parametrize("cad", ["nx", "solidedge"])
def test_invalid_target_section_is_returned_to_author_for_repair(tmp_path, cad):
    front_section = {"kind": "full", "view": "front", "at": [3], "label": "B"}
    draft = json.loads(submission_text())
    assembly = draft["drawings"]["assembly"]
    assembly["sections"] = [front_section, {**front_section, "view": "left"}] if cad == "nx" else "none"
    wrong = json.dumps(draft)
    assembly["sections"] = "auto" if cad == "nx" else [front_section]
    accepted = json.dumps(draft)

    def serve(request):
        messages = json.loads(request.content)["messages"]
        if len(messages) == 2:
            return completion(wrong)
        feedback = "one full front section" if cad == "nx" else "B-B front section at Y = 3 mm"
        assert feedback in messages[-1]["content"]
        return completion(accepted)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        report = author_submission("brief", cad=cad, model="model", base_url="http://localhost/v1",
                                   output=tmp_path / "author", client=client)
    assert report["status"] == "accepted" and report["rework_attempts"] == 1


def test_interrupted_authoring_keeps_the_attempt_status(tmp_path):
    def stop(_):
        raise KeyboardInterrupt

    output = tmp_path / "author"
    with httpx.Client(transport=httpx.MockTransport(stop)) as client:
        report = author_submission("brief", cad="nx", model="model", base_url="http://localhost/v1", output=output, client=client)
    assert report["status"] == "interrupted"
    assert report["attempts"] == [{"number": 1, "status": "interrupted"}]
    assert not (output / "submission.json").is_file()
    assert json.loads((output / "authoring.json").read_text(encoding="utf-8")) == report


@pytest.mark.parametrize(("fault", "message"), [(None, None), ("wrong_brief", "prompt does not match"),
    ("changed_draft", "checksum differs for attempt-02"), ("changed_submission", "differs from the accepted model output"),
    ("missing_history", "inconsistent attempt counts")])
def test_windows_acceptance_reads_the_original_accepted_authoring_evidence(tmp_path, fault, message):
    source, output = tmp_path / "model-generation", tmp_path / "acceptance"
    output.mkdir()
    text = submission_text(1)
    response = iter((completion("{}"), completion(text)))
    brief = (ROOT / "docs" / "COMMERCIAL_BRIEF.md").read_text(encoding="utf-8")
    with httpx.Client(transport=httpx.MockTransport(lambda _: next(response))) as client:
        origin = author_submission("# different work order" if fault == "wrong_brief" else brief, cad="solidworks", model="model",
                                   base_url="http://localhost/v1", output=source, client=client)
    assert origin["status"] == "accepted"
    if fault == "changed_draft":
        (source / "attempt-02.txt").write_text(text + "\n", encoding="utf-8")
    if fault == "changed_submission":
        data = (text + "\n").encode()
        (source / "submission.json").write_bytes(data)
        origin["submission"]["sha256"] = hashlib.sha256(data).hexdigest()
    if fault == "missing_history":
        origin["attempts"].pop(0)
    if fault in {"changed_submission", "missing_history"}:
        (source / "authoring.json").write_text(json.dumps(origin), encoding="utf-8")

    evidence = {"steps": []}
    if message:
        with pytest.raises(ValueError, match=message):
            read_authored_submission(source, output, evidence)
        assert not list(output.iterdir())
        return

    submission = read_authored_submission(source, output, evidence)
    archived = evidence["specification"]
    for source_file in source.iterdir():
        assert (output / "authoring" / source_file.name).read_bytes() == source_file.read_bytes()
    assert archived["source"] == "model" and archived["sha256"] == origin["submission"]["sha256"]
    assert archived["authoring"]["accepted_attempt"] == 2
    assert archived["authoring"]["sha256"] == hashlib.sha256((source / "authoring.json").read_bytes()).hexdigest()

    async def tool(name, args):
        if name == "cad_list_targets":
            result = {"targets": [{"id": "creo", "cad": "creo", "adapter": "creoson+toolkit"}], "unavailable": {}}
        else:
            assert name == "cad_get_capabilities" and args == {"target": "creo"}
            result = {"capabilities": dict.fromkeys((*REQUIRED_CAPABILITIES, "revise_plate_holes"), "full")}
        return SimpleNamespace(is_error=False, structured_content={"ok": True, **result})

    # Creo and SolidWorks use the same part count, so geometry alone cannot identify the target.
    with pytest.raises(RuntimeError, match="targets solidworks, selected CAD is creo"):
        anyio.run(workflow, SimpleNamespace(call_tool=tool), "creo", output, evidence, submission)
    assert [step["tool"] for step in evidence["steps"]] == ["cad_list_targets", "cad_get_capabilities"]


@pytest.mark.parametrize("fault", [None, "registry", "saved"])
def test_submitted_build_requires_both_registry_and_native_workspace_specification(tmp_path, fault):
    requested = DrawingSpec(model="plate", title_block={"designer": "Model Draft"})
    expected = requested.model_copy(update={"broken_view": False})
    native = tmp_path / "plate_DRW.drw.5"
    native.write_bytes(b"native drawing")
    record = {"name": "plate_DRW", "kind": "drawing", "file": str(native)}
    wrong = expected.model_copy(update={"title_block": {"designer": "Changed"}})
    stored = wrong if fault == "saved" else expected
    (tmp_path / "plate_DRW.spec.json").write_text(stored.model_dump_json(), encoding="utf-8")

    async def call(tool, **args):
        assert tool == "cad_get_model" and args == {"name": "plate_DRW"}
        selected = wrong if fault == "registry" else expected
        return {**record, "spec": selected.model_dump(mode="json")}

    async def verify():
        return await verify_submitted_build(call, tmp_path, tmp_path, record, requested, force_full_length=True)

    if fault:
        with pytest.raises(RuntimeError, match="CAD specification differs from the submitted specification"):
            anyio.run(verify)
    else:
        proof = anyio.run(verify)
        assert proof["normalized_fields"] == {"broken_view": False}
        assert (tmp_path / proof["saved_specification"]["file"]).read_bytes() == (tmp_path / "plate_DRW.spec.json").read_bytes()
        assert proof["native_file"] == {"file": native.name, "sha256": hashlib.sha256(native.read_bytes()).hexdigest()}


@pytest.mark.parametrize("fault", [None, "material", "second_hole", "drawing_note", "view_scale"])
def test_revision_specifications_reject_changes_even_with_matching_archive_hashes(tmp_path, fault):
    plate = PartSpec.model_validate(fixture("author")[0])
    name = f"{plate.name}_DRW"
    drawing = DrawingSpec(model=plate.name, title_block={"designer": "Model Draft"})
    a, b = ({"rev": rev, "by": "CADMCP", "date": "2026-11-29", "description": detail}
            for rev, detail in (("A", "Initial release"), ("B", "Move one hole")))
    expected = {plate.name: revised_plate_specification(plate, "Mount", 2, 5.), name: drawing}
    views = [ViewSpec(type=role) for role in ("front", "top", "iso")]
    current_plate = expected[plate.name]
    current_drawing = drawing.model_copy(update={"title_block": {**drawing.title_block, "revision": "B"},
                                                  "revisions": [a, b], "views": views})
    if fault == "material":
        current_plate = current_plate.model_copy(update={"material": "45#"})
    if fault == "second_hole":
        current_plate = revised_plate_specification(current_plate, "Mount", 1, 1.)
    if fault == "drawing_note":
        current_drawing = current_drawing.model_copy(update={"notes": ["Altered manufacturing instruction"]})
    if fault == "view_scale":
        current_drawing = current_drawing.model_copy(update={"views": [views[0], ViewSpec(type="top", scale=2), views[-1]]})
    archive, output = tmp_path / "archive", tmp_path / "output"
    archive.mkdir()
    actual = {plate.name: current_plate, name: current_drawing}
    previous = {name: {"kind": spec.kind, "sha256": hashlib.sha256(spec.model_dump_json().encode()).hexdigest()}
                for name, spec in ((plate.name, plate), (name, drawing))}
    manifest = {"revision": "B", "revision_history": [a, b], "spec_sha256": {}, "published_files": {}}
    for document, spec in actual.items():
        filename = f"{document}.spec.json"
        path = archive / filename
        path.write_text(spec.model_dump_json(), encoding="utf-8")
        manifest["published_files"][document] = document
        manifest["spec_sha256"][filename] = file_digest(path)

    def verify():
        return verify_published_specifications(archive, manifest, output, previous, expected, [a, b], preserved_views={name: views})

    if fault:
        with pytest.raises(RuntimeError, match="changes outside the work order"):
            verify()
        assert not output.exists()
    else:
        verified = verify()
        assert verified[name]["native_views_recorded"] is True
        assert verified[plate.name]["previous_sha256"] == previous[plate.name]["sha256"]
        assert file_digest(output / verified[name]["file"]) == manifest["spec_sha256"][f"{name}.spec.json"]
