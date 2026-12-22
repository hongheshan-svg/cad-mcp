import os
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadmcp.learn.records import drawing_path_key
from cadmcp.adapters.solidworks.survey_mirror import (UnsupportedAssembly, _graph, assembly_mirror_record_key,
                                                    nested_dependencies, reuse_mirrored_assembly)


def doc(path, children=()):
    return SimpleNamespace(GetPathName=lambda: str(path), Extension=SimpleNamespace(ListExternalFileReferencesCount=lambda: 0),
                           ListAuxiliaryExternalFileReferencesCount=lambda: 0, GetLightWeightComponentCount=lambda: 0,
                           GetComponents=lambda top_level: children)


def component(path, children=()):
    return SimpleNamespace(GetModelDoc2=lambda: doc(path), GetSuppression2=lambda: 2, GetChildren=lambda: children,
                           Name2=path.stem, ReferencedConfiguration="Default", Transform2=None)


def test_nested_mirror_checks_parent_references_with_identical_file_sets(tmp_path):
    root, child, a, b = (tmp_path / name for name in ("Root.SLDASM", "Sub.SLDASM", "A.SLDPRT", "B.SLDPRT"))
    key = lambda path: drawing_path_key(str(path))
    required = {key(path): str(path) for path in (child, a, b)}
    edges = {key(root): {key(child), key(b)}, key(child): {key(a)}}
    ex = SimpleNamespace(saved_path=root, _qi=lambda value, _: value)
    ex.model = doc(root, [component(child, [component(a)]), component(b)])
    assert len(_graph(ex, required, edges)) == 3
    ex.model = doc(root, [component(child, [component(b)]), component(a)])
    with pytest.raises(UnsupportedAssembly, match="saved direct dependencies"):
        _graph(ex, required, edges)


@pytest.mark.parametrize("status, remaining, state", [(0, 0, 2), (2, 0, 2), (0, 1, 2), (0, 0, 5), (0, 0, 1)])
def test_mirror_requires_verified_resolution_and_component_state(tmp_path, status, remaining, state):
    root, part = tmp_path / "Root.SLDASM", tmp_path / "P.SLDPRT"
    opened = doc(root)
    opened.GetLightWeightComponentCount = lambda: 1
    item = component(part)
    item.GetSuppression2 = lambda: state
    active = doc(root, [item])
    active.GetLightWeightComponentCount = lambda: remaining
    ex = SimpleNamespace(model=opened, saved_path=root, _qi=lambda value, _: value,
                         resolve_lightweight_assembly=lambda: (active, status))
    required = {drawing_path_key(str(part)): str(part)}
    if status or remaining or state != 2:
        with pytest.raises(UnsupportedAssembly):
            _graph(ex, required)
    else:
        assert len(_graph(ex, required)) == 1


def test_nested_resolution_rejects_duplicate_names_in_other_folders(tmp_path):
    root = tmp_path / "Root.SLDASM"
    local = root.with_name("Sub.SLDASM")
    elsewhere = Path("D:/outside/Sub.SLDASM")
    calls = []

    def get_dependencies(path, traverse, search, readonly):
        rows = [local, elsewhere] if search else [local]
        return [value for filename in rows for value in (filename.name, str(filename))]

    sw = SimpleNamespace(GetDocumentDependencies2=get_dependencies, GetCurrentWorkingDirectory=lambda: "D:/before",
                         SetCurrentWorkingDirectory=lambda path: calls.append(path) or True)
    with pytest.raises(UnsupportedAssembly, match="ambiguous"):
        nested_dependencies(SimpleNamespace(sw=sw), root)
    assert calls == [str(root.parent), "D:/before"]


@pytest.mark.skipif(os.name != "nt", reason="SolidWorks dependency paths require a Windows filesystem")
def test_nested_resolution_accepts_only_models_within_the_authorized_scope(tmp_path):
    source = tmp_path / "project"
    other = tmp_path / "libraries"
    source.mkdir()
    other.mkdir()
    assembly = source / "Root.SLDASM"
    child = source / "Sub.SLDASM"
    shared = other / "Shared.SLDPRT"
    for path in (assembly, child, shared):
        path.touch()

    def get_dependencies(path, traverse, search, readonly):
        rows = [child, shared] if search else [child]
        return [value for filename in rows for value in (filename.name, str(filename))]

    sw = SimpleNamespace(GetDocumentDependencies2=get_dependencies, GetCurrentWorkingDirectory=lambda: "D:/before",
                         SetCurrentWorkingDirectory=lambda path: True)
    adapter = SimpleNamespace(sw=sw)
    with pytest.raises(UnsupportedAssembly, match="authorized"):
        nested_dependencies(adapter, assembly, source_scope=source)
    assert nested_dependencies(adapter, assembly, source_scope=tmp_path) == [child, shared]


@pytest.mark.skipif(os.name != "nt", reason="SolidWorks dependency paths require a Windows filesystem")
@pytest.mark.parametrize("nested", [False, True])
def test_reuses_a_verified_assembly_only_with_identical_members_and_parent_resolution(tmp_path, nested):
    old, new = (tmp_path / folder for folder in ("archive", "production"))
    filenames = (("Root.SLDASM", "Sub.SLDASM", "Leaf.SLDPRT") if nested else ("Root.SLDASM", "Leaf.SLDPRT"))
    for folder in (old, new):
        folder.mkdir()
        for name in filenames:
            (folder / name).write_bytes(name.encode())
    root = new / filenames[0]
    children = [new / name for name in filenames[1:]]
    prior = [old / name for name in filenames[1:]]
    digest = lambda p: sha256(p.read_bytes()).hexdigest()
    recorded = {
        "source": "solidworks", "kind": "assembly", "status": "ok", "abs": str(old / root.name),
        "file": f"archive/{root.name}", "name": root.stem, "size": root.stat().st_size, "mtime": 7,
        "references": [str(prior[0])], "configuration": "Default",
        "components": [{"name": "child-1", "file": str(prior[0]), "configuration": "Default"}],
        "readback_snapshot": {
            "method": "nested_assembly_mirror" if nested else "flat_assembly_mirror",
            "source_sha256": digest(root),
            "loaded_model_sha256" if nested else "loaded_part_sha256": {str(path): digest(path) for path in prior},
        },
    }
    assert assembly_mirror_record_key(recorded) == (root.name.casefold(), root.stat().st_size)
    redirect = False

    def dependencies(path, traverse, search, _readonly):
        path = Path(path)
        if path == root:
            refs = children if traverse else children[:1]
        elif path == children[0] and nested:
            refs = [prior[-1] if redirect and search else children[-1]]
        else:
            refs = []
        return [field for ref in refs for field in (ref.name, str(ref))]

    sw = SimpleNamespace(GetDocumentDependencies2=dependencies, GetCurrentWorkingDirectory=lambda: str(tmp_path),
                         SetCurrentWorkingDirectory=lambda _: True)
    adapter = SimpleNamespace(sw=sw, _recycle_if_needed=lambda: None)
    kwargs = {"source_scope": tmp_path, "include_subassemblies": True}
    result = reuse_mirrored_assembly(adapter, root, [recorded], **kwargs)
    assert result["references"] == [str(children[0])]
    assert result["components"][0]["file"] == str(children[0])
    assert result["readback_snapshot"]["reused_from"] == recorded["abs"]
    assert {"file", "abs", "name", "mtime", "size"}.isdisjoint(result)
    assert recorded["components"][0]["file"] == str(prior[0])
    assert assembly_mirror_record_key({**recorded, **result}) is None

    if nested:
        redirect = True
        with pytest.raises(UnsupportedAssembly, match="different set of direct references"):
            reuse_mirrored_assembly(adapter, root, [recorded], **kwargs)
        redirect = False
        recorded["readback_snapshot"]["verified_parent_refs"] = {
            root.name.casefold(): [children[0].name.casefold()],
            children[0].name.casefold(): [children[1].name.casefold()],
        }
        assert reuse_mirrored_assembly(adapter, root, [recorded], **kwargs)["components"] == result["components"]
    children[-1].write_bytes(b"x" * children[-1].stat().st_size)
    assert reuse_mirrored_assembly(adapter, root, [recorded], **kwargs) is None
