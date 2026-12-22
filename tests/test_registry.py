"""能力库：默认条目、外部来源、检索，以及不得带项目专用内容。"""
import json
import re
from types import SimpleNamespace

import pytest

from cadmcp.errors import CadError
from cadmcp.registry import catalog, methods
from cadmcp.registry.model import Entry, Method, digest
from cadmcp.registry.search import score, tokens

PROJECT_CODES = re.compile(r"a99\d\d", re.IGNORECASE)


def source(*entries, **extra):
    return SimpleNamespace(entries=lambda: list(entries), read=lambda key: {"content": "正文"}, **extra)


def entry(entry_id, **values):
    return Entry(id=entry_id, title=values.pop("title", "标题"), summary=values.pop("summary", "摘要"),
                 source="test", **values)


def test_default_catalog_has_methods_and_spec_schemas():
    store = catalog.Catalog(catalog.default_sources())
    assert {m.entry.id for m in methods.METHODS} <= set(store.methods)
    assert 12 <= len(methods.METHODS) <= 22
    for key, name in (("data/part-spec", "PartSpec"), ("data/assembly-spec", "AssemblySpec"),
                      ("data/drawing-spec", "DrawingSpec")):
        assert store.read(key)["schema"]["title"] == name


def test_default_entries_carry_no_project_codes():
    store = catalog.Catalog(catalog.default_sources())
    for key, item in store.entries.items():
        parts = [item.model_dump(mode="json"), store.read(key)]
        if method := store.methods.get(key):
            parts += [method.schema(), method.example]
        found = PROJECT_CODES.search(json.dumps(parts, ensure_ascii=False))
        assert found is None, f"{key} 含项目代号 {found[0]}，项目内容请走 entry point {catalog.ENTRY_POINT_GROUP}"


def test_duplicate_ids_and_methods_without_definition_are_rejected():
    with pytest.raises(CadError, match="重复"):
        catalog.Catalog([source(entry("card/a")), source(entry("card/a"))])
    with pytest.raises(CadError, match="可执行定义"):
        catalog.Catalog([source(entry("method/a"))])


def test_entry_point_sources_load_and_failures_are_reported(monkeypatch):
    plugin = source(entry("card/from-plugin"))
    good = SimpleNamespace(name="good", load=lambda: plugin)
    monkeypatch.setattr(catalog, "entry_points", lambda group: [good])
    assert "card/from-plugin" in catalog.Catalog(catalog.default_sources()).entries

    def broken():
        raise ImportError("boom")

    monkeypatch.setattr(catalog, "entry_points", lambda group: [SimpleNamespace(name="bad", load=broken)])
    with pytest.raises(CadError, match="bad 加载失败"):
        catalog.default_sources()


def test_absent_builtin_is_skipped_but_broken_one_raises(monkeypatch):
    monkeypatch.setattr(catalog, "BUILTIN", ("methods", "not_there"))
    monkeypatch.setattr(catalog, "entry_points", lambda group: [])
    assert catalog.default_sources() == [methods]

    def broken(name):
        raise ImportError("broken source")

    monkeypatch.setattr(catalog.importlib, "import_module", broken)
    with pytest.raises(ImportError):
        catalog.default_sources()


def test_chinese_lexical_match():
    assert tokens("气缸缸径 M6") == {"气缸", "缸缸", "缸径", "m6"}
    bolt = entry("method/x", title="螺栓组校核", tags=["紧固"])
    assert score("螺栓校核", bolt) > score("紧固件", bolt) > 0
    assert score("气缸", bolt) == 0


def test_digest_is_stable():
    method = methods.METHODS[0]
    assert isinstance(method, Method)
    assert digest(method.schema()) == digest(json.loads(json.dumps(method.schema())))
