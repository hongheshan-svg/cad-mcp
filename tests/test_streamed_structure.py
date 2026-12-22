import json
from types import SimpleNamespace

import pytest

from cadmcp.gateway.service import CadService, _compact, _write_review_json
from cadmcp.ir.assembly_resolve import Box, Instance, ResolvedAssembly, SourceInfo, identity


def test_structure_page_reuses_subassembly_without_flattening(tmp_path, monkeypatch):
    box = Box(0, 0, 0, 10, 10, 10)

    def inst(name, kind="part", children=()):
        source = SourceInfo(name, kind, name, "取料座", None, 1, box, {}, children=list(children))
        return Instance(name, name, source, identity(), box)

    unit = inst("u", "assembly", [inst("seat"), inst("bearing", "standard")])
    roots = [inst("a", "assembly", [unit]), inst("b", "assembly", [unit]),
             inst("b/u", "assembly", [inst("other")]), inst("empty", "assembly")]
    asm = ResolvedAssembly("TOP", "TOP", "总装", {}, roots, box, 1, {})
    assert asm.leaf_count() == len(asm.flattened().instances) == 6
    monkeypatch.setattr(asm, "flattened", lambda: pytest.fail("unnecessary geometry expansion"))
    svc = SimpleNamespace(_get=lambda name: SimpleNamespace(kind="assembly", resolved=asm),
                          _session=lambda: SimpleNamespace(work=tmp_path/"work", out=tmp_path))
    page = CadService.get_structure(svc, "TOP", path="b/u", query="取料", limit=1)
    assert page["total"] == 2 and page["next_offset"] == 1
    assert page["nodes"][0]["path"] == "b/u/seat" and page["nodes"][0]["level"] == 0
    assert page["summary"] == dict(top_level=4, parts_total=6, distinct_parts=4, subassemblies=6,
                                   by_kind={"part": 3, "standard": 2, "assembly": 1})
    full = json.loads((tmp_path / "TOP.structure.json").read_text("utf8"))
    assert len(full) == 11
    assert full[6] == dict(page["nodes"][0], level=2)
    assert not (tmp_path/"work").exists()  # 读操作不改待发布内容


def test_interrupted_large_export_keeps_previous_json(tmp_path):
    path = tmp_path / "assembly.json"
    path.write_text("{}", "utf8")
    broken = {"rows": []}
    broken["rows"].append(broken)
    with pytest.raises(ValueError, match="Circular"):
        _compact(broken, path, 2000)
    assert path.read_text("utf8") == "{}"
    assert list(tmp_path.iterdir()) == [path]


def test_review_json_matches_existing_format(tmp_path):
    report = {"drawings": [{"name": "零件", "pdf": {"status": "verified"}}] * 2000}
    path = tmp_path / "review.json"
    _write_review_json(path, report)
    assert path.read_text("utf8") == json.dumps(report, ensure_ascii=False, indent=2)
