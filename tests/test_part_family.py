import json

import anyio
import pytest

from cadmcp.gateway.server import init
from cadmcp.learn.part_family import compare_family
from cadmcp.learn.store import Learned


def part(name, length, digest):
    return dict(abs=f"Z:/samples/{name}.SLDPRT", status="ok", source="solidworks", kind="part",
                readback_snapshot=dict(method="standalone_part", source_sha256=digest*64),
                feature_names=["Extrude", "Drill"], feature_types={"Extrusion": 1, "HoleWzd": 1},
                model_dims=[dict(feature="Extrude", value=length, unit="mm"),
                            dict(feature="Sketch", value=6, unit="mm"),
                            dict(feature="Sketch", value=6, unit="mm"),
                            dict(feature="Sketch", value=118, unit="deg")])


def write(folder, *records):
    folder.mkdir(exist_ok=True)
    (folder/"records.jsonl").write_text("".join(json.dumps(row)+"\n" for row in records), encoding="utf8")


@pytest.mark.parametrize("method,field", [
    ("nested_assembly_mirror", "loaded_model_sha256"),
    ("flat_assembly_mirror", "loaded_part_sha256"),
    ("reused_assembly_mirror", "loaded_model_sha256"),
])
def test_imported_solid_keeps_version_evidence_without_becoming_a_variant(tmp_path, method, field):
    a, b = part("A", 48, "a"), part("B", 62, "b")
    a.pop("model_dims")
    snapshot = dict(method=method, source_sha256="d"*64)
    snapshot[field] = {a["abs"].lower(): "A"*64, b["abs"]: "a"*64}
    assembly = dict(abs="Z:/Station.SLDASM", status="ok", source="solidworks", kind="assembly",
                    readback_snapshot=snapshot, components=[
                        dict(file=r["abs"], name=r["abs"], suppressed=False) for r in [a, b]])
    files = [a["abs"], b["abs"]]
    write(tmp_path, assembly, a, b)
    result = compare_family(tmp_path, files)
    assert result["summary"]["accepted"] == 1
    assert result["provenance"] == dict(hashed_parts=2, distinct_contents=2, recorded_occurrences=2,
                                        same_content=1, different_content=1, path_only=0)
    assert result["rejected"][0]["occurrences"][0]["version_match"] == "same_content"
    other = result["families"][0]["members"][0]["occurrences"][0]
    assert other["version_match"] == "different_content" and other["loaded_sha256"] == "a"*64
    write(tmp_path, a, b, assembly, dict(a, readback_snapshot=None))
    missing = compare_family(tmp_path, files)
    assert missing["unbound_occurrences"] == 1 and missing["provenance"]["hashed_parts"] == 1
    unbound, = missing["rejected"][0]["unbound_occurrences"]
    assert unbound["loaded_sha256"] == "a"*64 and "version_match" not in unbound
    for mapping in ({"Z:/other/A.SLDPRT": "a"*64}, {a["abs"]: "bad"},
                    {a["abs"].lower(): "a"*64, a["abs"]: "c"*64}):
        snapshot[field] = mapping
        write(tmp_path, a, b, assembly)
        use, = compare_family(tmp_path, files)["rejected"][0]["occurrences"]
        assert use["version_match"] == "path_only" and use["loaded_sha256"] is None


def test_compare_via_mcp_without_opening_sources(svc, tmp_path):
    a, b = part("A", 48, "a"), part("B", 62, "b")
    b["model_dims"].reverse()
    b["model_dims"][1]["value"] = 8
    assembly = dict(abs="Z:/Station.SLDASM", status="ok", source="solidworks", kind="assembly",
                    components=[dict(name="A-1", file=a["abs"].lower(), configuration="C", suppressed=False),
                                dict(name="A-2", file=a["abs"], suppressed=True),
                                dict(name="A-3", file="Z:/other/A.SLDPRT", suppressed=False)])
    svc.learned = Learned(tmp_path)
    write(svc.learned.corpus, a, b, assembly)

    async def run():
        return (await init(svc).call_tool("cad_compare_part_family",
                                         {"files": [b["abs"], a["abs"]]})).structured_content

    result = anyio.run(run)
    assert not result["geometry_verified"] and not result["rejected"]
    assert result["summary"] == dict(requested=2, accepted=2, distinct_hashes=2,
                                     recorded_occurrences=1, comparable_groups=1)
    group, = result["families"]
    assert group["comparison"] and group["distinct_files_by_hash"] == 2
    assert [r["values_by_member"] for r in group["differences"]] == [[[62], [48]], [[8], [6]]]
    assert group["differences"][1]["owner_evidence"] == "dimension_record_only"
    assert [r["values"] for r in group["shared"]] == [[118], [6]]
    occurrence, = group["members"][1]["occurrences"]
    assert occurrence["instance"] == "A-1" and occurrence["configuration"] == "C"


@pytest.mark.parametrize("update", [dict(status="error"), dict(read_level="saved_index"),
                                    dict(readback_snapshot={}), dict(feature_names=["Extrude", "Extrude"]),
                                    dict(model_dims=[dict(feature="Extrude", value=1, unit="inch")])])
def test_later_unusable_part_supersedes_history(tmp_path, update):
    a, b = part("A", 48, "a"), part("B", 62, "b")
    write(tmp_path, a, b, dict(a, **update))
    report = compare_family(tmp_path, [a["abs"], b["abs"]])
    assert report["rejected"][0]["file"] == a["abs"]
    assert not report["families"][0]["comparison"]


def test_copies_and_different_trees_are_not_independent_variants(tmp_path):
    a, b, c = part("A", 48, "a"), part("B", 48, "a"), part("C", 56, "c")
    c["feature_names"].reverse()
    write(tmp_path, a, b, c)
    report = compare_family(tmp_path, [r["abs"] for r in [a,b,c]])
    assert len(report["families"]) == 2
    assert all(not group["comparison"] and not group["shared"] for group in report["families"])
    with pytest.raises(ValueError, match="duplicate"):
        compare_family(tmp_path, [a["abs"], a["abs"].lower()])


@pytest.mark.parametrize("fault", ["same_size", "new_record", "source_record", "dimensions", "failed", None])
def test_verified_project_copy_keeps_its_own_occurrences(tmp_path, fault):
    import hashlib
    from cadmcp.learn.part_links import verify_links

    project, archive = tmp_path/"local", tmp_path/"archive"
    project.mkdir()
    archive.mkdir()
    raw = b"standalone part"
    rows = []
    for folder in (project, archive):
        path = folder/"Plate.SLDPRT"
        path.write_bytes(raw)
        row = part("Plate", 48, "a")
        row.update(abs=str(path), size=len(raw), mtime=path.stat().st_mtime_ns//10**9)
        rows.append(row)
    copy, original = rows
    copy.pop("readback_snapshot")
    copy["production_references"] = {"drawing_code": "P"}
    original["readback_snapshot"]["source_sha256"] = hashlib.sha256(raw).hexdigest()
    other = part("Other", 60, "b")
    assembly = dict(abs=str(project/"Top.SLDASM"), kind="assembly", source="solidworks", status="ok",
                    components=[dict(file=copy["abs"], name="Plate-2", suppressed=False)])
    corpus = tmp_path/"corpus"
    if fault == "dimensions":
        copy["model_dims"][0]["value"] = 50
    write(corpus, copy, original, other, assembly)
    if fault == "same_size":
        import os
        path = project/"Plate.SLDPRT"
        path.write_bytes(b"x"*len(raw))
        os.utime(path, (copy["mtime"], copy["mtime"]))
    before = (corpus/"records.jsonl").read_bytes()
    report = verify_links(corpus, project, archive)
    assert (corpus/"records.jsonl").read_bytes() == before
    if fault in ("dimensions", "same_size"):
        assert report["matched"] == 0 and report["rejected"]
    else:
        assert report["matched"] == 1
    if fault in ("new_record", "source_record", "failed"):
        updated = dict(original if fault == "source_record" else copy, mtime=1)
        if fault == "failed":
            updated["status"] = "error"
        write(corpus, copy, original, other, assembly, updated)
    result = compare_family(corpus, [copy["abs"], other["abs"]])
    if fault:
        assert result["rejected"][0]["file"] == copy["abs"]
    else:
        member = result["families"][0]["members"][0]
        assert member["verified_from"] == original["abs"]
        assert member["file"] == copy["abs"]
        assert member["occurrences"][0]["instance"] == "Plate-2"
        assert result["summary"]["distinct_hashes"] == 2
        (project/"Plate.SLDPRT").unlink()
        assert verify_links(corpus, project, archive)["matched"] == 0
        assert compare_family(corpus, [copy["abs"], other["abs"]])["rejected"]
