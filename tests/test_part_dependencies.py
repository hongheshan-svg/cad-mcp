import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import anyio
import pytest

from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
from cadmcp.errors import CHECKS_NOT_PASSED, POLICY_DENIED, CadError
from cadmcp.gateway.server import init
from cadmcp.gateway.service import Target
from cadmcp.learn.store import Learned


def _setup(svc, tmp_path):
    svc.learned = Learned(tmp_path / "learned")
    svc.learned.corpus.mkdir(parents=True)
    root = svc.policy.workspace_root
    root.mkdir(parents=True, exist_ok=True)
    part = root / "Plate.SLDPRT"
    part.write_bytes(b"part")
    adapter = SimpleNamespace(cad="solidworks", sw=Mock(), project_host_identity=Mock(return_value={"pid": 7}))
    adapter.saved_model_links = lambda path: SolidWorksAdapter.saved_model_links(adapter, path)
    svc.targets["desktop"] = Target("desktop", adapter)
    svc.select_target("desktop")
    return part, adapter


@pytest.mark.parametrize("fault", ["suppressed", "another", "cached", "later", None])
def test_saved_links_via_mcp(svc, tmp_path, fault):
    part, adapter = _setup(svc, tmp_path)
    target = part.with_name("Station.SLDASM")
    adapter.sw.GetDocumentDependencies2.return_value = ["Station", r"E:\Old\Station.SLDASM"]
    owner = part if fault != "another" else tmp_path/"other"/part.name
    row = dict(abs=str(target), kind="assembly", status="ok", source="solidworks", configuration="C1",
               components=[dict(name="Plate-1", file=str(owner), suppressed=fault=="suppressed", configuration="C2")])
    if fault == "cached":
        row["read_level"] = "saved_index"
    records = [row, dict(row, status="error")] if fault == "later" else [row]
    (svc.learned.corpus/"records.jsonl").write_text("".join(json.dumps(r)+"\n" for r in records), encoding="utf8")

    async def run():
        return (await init(svc).call_tool("cad_inspect_sw_part_links", {"files": [str(part)]})).structured_content

    result = anyio.run(run)
    adapter.sw.GetDocumentDependencies2.assert_called_once_with(str(part.resolve()), False, False, False)
    assert not result["standalone_verified"] and not result["references_rebound"]
    item, = result["parts"]
    assert item["requires_context_review"]
    ref, = item["references"]
    assert len(item["recorded_occurrences"]) == (0 if fault else 1)
    if fault:
        assert ref["status"] == ("unresolved" if fault == "later" else "same_folder_candidate")
    else:
        assert ref["status"] == "possible_context_cycle"
        assert ref["occurrences"] == [dict(instance="Plate-1", configuration="C2")]


def test_empty_dependencies_do_not_certify_independence(svc, tmp_path):
    part, adapter = _setup(svc, tmp_path)
    adapter.sw.GetDocumentDependencies2.return_value = None
    result = svc.inspect_sw_part_links([str(part)])
    assert not result["standalone_verified"] and not result["parts"][0]["references"]


@pytest.mark.parametrize("fault", ["changed", "host", "bad_pairs", "denied"])
def test_no_report_for_unstable_or_denied_inputs(svc, tmp_path, fault, monkeypatch):
    part, adapter = _setup(svc, tmp_path)
    query = adapter.sw.GetDocumentDependencies2
    query.return_value = None
    if fault == "changed":
        query.side_effect = lambda *_: (part.write_bytes(b"changed"), None)[1]
    elif fault == "host":
        adapter.project_host_identity.side_effect = [{"pid": 7}, {"pid": 8}]
    elif fault == "denied":
        monkeypatch.setattr(svc.policy, "check_read", Mock(side_effect=CadError(POLICY_DENIED, "denied")))
    else:
        query.return_value = ["missing path"]
    with pytest.raises(CadError) as exc:
        svc.inspect_sw_part_links([str(part)])
    if fault == "denied":
        query.assert_not_called()
    if fault in ("changed", "host"):
        assert exc.value.code == CHECKS_NOT_PASSED


@pytest.mark.parametrize("reverse,basis", [
    (r"E:\old\PLATE.SLDPRT", "saved_sibling_path"),
    (r"E:\other\Plate.SLDPRT", "name_only"),
    (r".\Plate.SLDPRT", "relative_sibling_path"),
    ("Other.SLDPRT", None),
])
def test_cross_check_only_supplied_context(svc, tmp_path, reverse, basis):
    part, adapter = _setup(svc, tmp_path)
    asm = part.with_name("Station.SLDASM")
    asm.write_bytes(b"assembly")
    query = adapter.sw.GetDocumentDependencies2
    query.side_effect = [["Station", r"E:\Old\Station.SLDASM"], ["part", reverse]]

    async def run():
        args = {"files": [str(part)], "assemblies": [str(asm)]}
        return (await init(svc).call_tool("cad_inspect_sw_part_links", args)).structured_content

    result = anyio.run(run)
    assert result["assemblies_checked"] == 1
    check = result["parts"][0]["references"][0]["assembly_check"]
    assert check["file"] == str(asm.resolve())
    assert [m["basis"] for m in check["matches"]] == ([basis] if basis else [])
    assert [c.args for c in query.call_args_list] == [(str(p.resolve()), False, False, False) for p in (part, asm)]


def test_context_query_cannot_invalidate_prior_part(svc, tmp_path):
    part, adapter = _setup(svc, tmp_path)
    asm = part.with_name("Station.SLDASM")
    asm.write_bytes(b"assembly")

    def query(path, *_):
        if Path(path) == asm:
            part.write_bytes(b"changed")

    adapter.sw.GetDocumentDependencies2.side_effect = query
    with pytest.raises(CadError) as exc:
        svc.inspect_sw_part_links([str(part)], [str(asm)])
    assert exc.value.code == CHECKS_NOT_PASSED


@pytest.mark.parametrize("second,shared", [(r"e:\OLD\plate.sldprt", True), (r"E:\Other\Plate.SLDPRT", False),
                                           ("Plate.SLDPRT", False)])
def test_shared_saved_path_is_independent_of_part_context(svc, tmp_path, second, shared):
    part, adapter = _setup(svc, tmp_path)
    parents = [part.with_name(name + ".SLDASM") for name in ("Loader", "Lift")]
    records = []
    for parent in parents:
        parent.write_bytes(b"assembly")
        records.append(dict(abs=str(parent), kind="assembly", source="solidworks", status="ok",
                            configuration="Open", components=[
                                dict(name=f"Plate-{n}", file=str(part), configuration="Wide", suppressed=False)
                                for n in (1, 2)]))
    (svc.learned.corpus/"records.jsonl").write_text("".join(json.dumps(r)+"\n" for r in records), encoding="utf8")
    adapter.sw.GetDocumentDependencies2.side_effect = [
        ["Loader", r"E:\Old\Loader.SLDASM"], ["Plate", r"E:\Old\Plate.SLDPRT"], ["Plate", second]]
    row, = svc.inspect_sw_part_links([str(part)], list(map(str, parents)))["parts"]
    assert [u["saved_context_candidate"] for u in row["recorded_occurrences"]] == [True, True, False, False]
    expected = [dict(saved_path=r"E:\Old\Plate.SLDPRT", assemblies=sorted(map(str, parents)))] if shared else []
    assert row["shared_saved_paths"] == expected


def test_historical_uses_without_direct_part_links(svc, tmp_path):
    part, adapter = _setup(svc, tmp_path)
    adapter.sw.GetDocumentDependencies2.return_value = None
    record = dict(abs=str(part.with_name("Fixture.SLDASM")), kind="assembly", status="ok", source="solidworks",
                  components=[dict(name="Plate-1", file=str(part), suppressed=False)])
    bad = dict(record, errors=["partial"], abs=str(part.with_name("Broken.SLDASM")))
    (svc.learned.corpus/"records.jsonl").write_text(json.dumps(record)+"\n"+json.dumps(bad), encoding="utf8")
    row, = svc.inspect_sw_part_links([str(part)])["parts"]
    use, = row["recorded_occurrences"]
    assert use["assembly"] == record["abs"] and not use["saved_context_candidate"]
    assert "assembly_check" not in use and not row["references"]
