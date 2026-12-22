"""Read a SolidWorks assembly from an isolated mirror of its resolved models."""
from contextlib import contextmanager
from copy import deepcopy
from hashlib import file_digest, sha256
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from time import perf_counter

from ...errors import CHECKS_NOT_PASSED, CadError
from ...learn.records import drawing_path_key, solidworks_session_cache


class UnsupportedAssembly(ValueError):
    """Use the original reference directory when the flat mirror cannot prove equivalence."""


_MODEL_HASHES = {"flat_assembly_mirror": "loaded_part_sha256", "nested_assembly_mirror": "loaded_model_sha256"}


def _version(path):
    state = path.stat()
    return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns


def assembly_mirror_record_key(record):
    """Only a fully loaded, independently mirrored native read can supply reusable data."""
    snapshot = record.get("readback_snapshot", {})
    hashes = _MODEL_HASHES.get(snapshot.get("method"))
    if (record.get("source") != "solidworks" or record.get("kind") != "assembly" or record.get("status") != "ok"
            or record.get("errors") or record.get("unresolved_references") or not record.get("references") or not record.get("components")
            or not hashes or not snapshot.get(hashes) or not snapshot.get("source_sha256")):
        return None
    if any(not component.get("file") or component.get("suppressed") for component in record.get("components", ())):
        return None
    return PureWindowsPath(record["abs"]).name.casefold(), record["size"]


def _hash_checked(path, version):
    with path.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    if _version(path) != version:
        raise UnsupportedAssembly(f"{path.name} changed while checking the reusable assembly")
    return digest


def _verify_resolved_parents(adapter, assembly, models, root_refs, verified_edges):
    paths = {path.name.casefold(): drawing_path_key(str(path)) for path in models}
    for parent in (assembly, *(path for path in models if path.suffix.casefold() == ".sldasm")):
        names = verified_edges.get(parent.name.casefold())
        if names is None:
            saved = root_refs if parent == assembly else _dependencies(adapter, parent, search=False)
            names = [path.name.casefold() for path in saved]
        found = _dependencies(adapter, parent, search=True)
        unique = set(names)
        if (len(unique) != len(names) or len(found) != len(names) or not unique <= paths.keys()
                or any(not path.is_absolute() or ".." in path.parts for path in found)
                or {drawing_path_key(str(path)) for path in found} != {paths[name] for name in unique}):
            raise UnsupportedAssembly(f"{parent.name} resolves a different set of direct references")


def reuse_mirrored_assembly(adapter, assembly, candidates, *, source_scope, include_subassemblies=False):
    """Reuse a complete readback after checking the root, every member and each resolved parent edge."""
    if not candidates:
        return None
    started = perf_counter()
    root_version = _version(assembly)
    root_hash = _hash_checked(assembly, root_version)
    matches = [row for row in candidates if row["readback_snapshot"]["source_sha256"] == root_hash]
    if not matches:
        return None
    kinds = {row["readback_snapshot"]["method"] for row in matches}
    if len(kinds) != 1:
        return None
    method, = kinds
    nested = method == "nested_assembly_mirror"
    if nested and not include_subassemblies:
        return None
    adapter._recycle_if_needed()
    basis = next((row["readback_snapshot"] for row in matches if row["readback_snapshot"].get("verified_parent_refs")),
                 matches[0]["readback_snapshot"])
    if nested and (roots := basis.get("verified_parent_refs", {}).get(assembly.name.casefold())):
        saved = [PureWindowsPath(path) for path in basis["loaded_model_sha256"]
                 if PureWindowsPath(path).name.casefold() in roots]
    elif nested:
        saved = _dependencies(adapter, assembly, search=False)
    else:
        saved = [PureWindowsPath(path) for path in basis["loaded_part_sha256"]]
    models = (nested_dependencies(adapter, assembly, saved=saved, source_scope=source_scope) if nested else
              [path.resolve(strict=True) for path in flat_parts(adapter, assembly, saved=saved)])
    scope = PureWindowsPath(source_scope)
    if any(not PureWindowsPath(path).is_relative_to(scope) for path in models):
        raise UnsupportedAssembly("A reusable assembly reference leads outside the source directory")
    versions = {path: _version(path) for path in models}
    hashes = {str(path): _hash_checked(path, versions[path]) for path in models}
    local = {path.name.casefold(): (str(path), hashes[str(path)]) for path in models}
    for source in matches:
        info = source["readback_snapshot"]
        proof = info[_MODEL_HASHES[info["method"]]]
        old = {PureWindowsPath(path).name.casefold(): (path, digest) for path, digest in proof.items()}
        if len(old) != len(proof) or local.keys() != old.keys() or any(local[name][1] != value[1] for name, value in old.items()):
            continue
        paths = {drawing_path_key(path): local[name][0] for name, (path, _) in old.items()}
        refs = source["references"]
        components = source.get("components", ())
        if any(drawing_path_key(path) not in paths for path in (*refs, *(row["file"] for row in components))):
            continue
        if nested:
            _verify_resolved_parents(adapter, assembly, models, saved, info.get("verified_parent_refs", {}))
        if _version(assembly) != root_version or any(_version(path) != version for path, version in versions.items()):
            raise UnsupportedAssembly("Assembly or reference changed while reusing the verified snapshot")
        reused = {key: deepcopy(value) for key, value in source.items()
                  if key not in {"file", "abs", "size", "mtime", "name", "references", "components", "readback_snapshot"}}
        reused["references"] = [paths[drawing_path_key(path)] for path in refs]
        reused["components"] = [{**row, "file": paths[drawing_path_key(row["file"])]} for row in components]
        reused["readback_snapshot"] = {"method": "reused_assembly_mirror", "source_sha256": root_hash,
                                       "loaded_model_sha256": hashes, "reused_from": source["abs"],
                                       "source_method": info["method"], "seconds": round(perf_counter() - started, 3)}
        return reused
    return None


def _dependencies(adapter, assembly, *, search, traverse=False):
    cwd = adapter.sw.GetCurrentWorkingDirectory()
    try:
        if search and not adapter.sw.SetCurrentWorkingDirectory(str(assembly.parent)):
            raise UnsupportedAssembly("SolidWorks could not use the source assembly directory")
        rows = adapter.sw.GetDocumentDependencies2(str(assembly), traverse, search, False) or ()
    finally:
        if search:
            adapter.sw.SetCurrentWorkingDirectory(cwd)
    if len(rows) % 2:
        raise UnsupportedAssembly("Invalid SolidWorks dependency list")
    return [PureWindowsPath(path) for path in rows[1::2]]


def flat_parts(adapter, assembly, *, saved=None):
    if saved is None:
        saved = _dependencies(adapter, assembly, search=False)
    keys = {path.name.casefold() for path in saved}
    if not keys or len(keys) != len(saved) or any(path.suffix.casefold() != ".sldprt" for path in saved):
        raise UnsupportedAssembly("The saved dependencies are not a flat part set")
    found = _dependencies(adapter, assembly, search=True)
    if len(found) != len(saved) or {path.name.casefold() for path in found} != keys:
        raise UnsupportedAssembly("The saved and resolved references must identify the same flat part set")
    if any(not path.is_absolute() or path.parent != PureWindowsPath(assembly.parent) for path in found):
        raise UnsupportedAssembly("A resolved part lives outside the source assembly folder")
    return [Path(path) for path in found]


def nested_dependencies(adapter, assembly, *, saved=None, source_scope=None):
    if saved is None:
        saved = _dependencies(adapter, assembly, search=False)
    if not any(path.suffix.casefold() == ".sldasm" for path in saved):
        raise UnsupportedAssembly("No saved subassembly references")
    direct = {path.name.casefold() for path in saved}
    if len(direct) != len(saved):
        raise UnsupportedAssembly("The root has ambiguous document names")
    found = list(dict.fromkeys(_dependencies(adapter, assembly, search=True, traverse=True)))
    paths = {path.name.casefold(): path for path in found}
    if (len(paths) != len(found) or not direct <= paths.keys() or assembly.name.casefold() in paths
            or any(path.suffix.casefold() not in {".sldasm", ".sldprt"} for path in found)):
        raise UnsupportedAssembly("The recursive dependency listing has ambiguous or unsupported references")
    scope = PureWindowsPath(source_scope or assembly.parent)
    if any(solidworks_session_cache(str(path)) for path in found):
        raise UnsupportedAssembly("The resolved assembly graph includes SolidWorks session cache models")
    if any(not path.is_absolute() or ".." in path.parts or not path.is_relative_to(scope) for path in found):
        raise UnsupportedAssembly("The resolved assembly graph crosses its authorized source directory")
    resolved = [Path(path).resolve(strict=True) for path in found]
    if any(not PureWindowsPath(path).is_relative_to(scope) for path in resolved):
        raise UnsupportedAssembly("A resolved document leads outside the authorized source directory")
    return resolved


def mirror_edges(adapter, local):
    by_name = {path.name.casefold(): path for path in local.values()}
    edges = {}
    for path in local.values():
        refs = _dependencies(adapter, path, search=False)
        if path.suffix.casefold() == ".sldprt":
            if refs:
                raise UnsupportedAssembly(f"{path.name} has saved external references")
            continue
        names = {ref.name.casefold() for ref in refs}
        if len(names) != len(refs) or not names <= by_name.keys() or path.name.casefold() in names:
            raise UnsupportedAssembly(f"{path.name} has unverified saved child references")
        edges[drawing_path_key(str(path))] = {drawing_path_key(str(by_name[name])) for name in names}
    return edges


@contextmanager
def local_mirror(folder, paths):
    versions = {path: _version(path) for path in paths}
    folder = folder.resolve()
    folder.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=folder) as directory:
        directory = Path(directory).resolve()
        if directory.parent != folder:
            raise UnsupportedAssembly("The temporary mirror must stay inside its workspace folder")
        local_paths, digests = {}, {}
        for path in paths:
            local = directory / path.name
            digest = sha256()
            with path.open("rb") as source, local.open("xb") as output:
                while block := source.read(1024 * 1024):
                    digest.update(block)
                    output.write(block)
            if _version(path) != versions[path] or local.stat().st_size != versions[path][2]:
                raise UnsupportedAssembly(f"{path.name} changed while copying")
            local_paths[path] = local
            digests[path] = digest.hexdigest()
        yield local_paths, digests
        for path, local in local_paths.items():
            with local.open("rb") as stream:
                current = file_digest(stream, "sha256").hexdigest()
            if current != digests[path] or _version(path) != versions[path]:
                raise UnsupportedAssembly(f"{path.name} changed during the mirror readback")


def _graph(ex, required, edges=None):
    assembly = ex._qi(ex.model, "AssemblyDoc")
    if assembly.GetLightWeightComponentCount():
        assembly, status = ex.resolve_lightweight_assembly()
        remaining = assembly.GetLightWeightComponentCount()
        if status != 0 or remaining:
            raise UnsupportedAssembly(f"Lightweight resolution status {status}, {remaining} components still lightweight")
    if ex.model.Extension.ListExternalFileReferencesCount() or ex.model.ListAuxiliaryExternalFileReferencesCount():
        raise UnsupportedAssembly("The assembly has additional external references")
    used = set()
    components = []
    queue = [(drawing_path_key(str(ex.saved_path)), assembly.GetComponents(edges is not None) or ())]
    while queue:
        owner, children = queue.pop()
        loaded = set()
        for entry in children:
            component = ex._qi(entry, "Component2")
            model = ex._qi(component.GetModelDoc2(), "ModelDoc2")
            if component.GetSuppression2() not in (2, 3) or model is None:
                raise UnsupportedAssembly(f"{component.Name2} must be resolved and loaded in the mirror")
            get_path = model.GetPathName
            path = get_path() if callable(get_path) else get_path
            key = drawing_path_key(path) if path else None
            if key not in required:
                raise UnsupportedAssembly(f"{component.Name2} does not resolve to a verified model")
            if key not in used and (model.Extension.ListExternalFileReferencesCount() or model.ListAuxiliaryExternalFileReferencesCount()):
                raise UnsupportedAssembly(f"{component.Name2} has additional external references")
            used.add(key)
            loaded.add(key)
            transform = ex._qi(component.Transform2, "MathTransform")
            row = {"instance": component.Name2, "file": required[key], "configuration": component.ReferencedConfiguration,
                   "transform": tuple(round(n, 9) for n in transform.ArrayData) if transform is not None else ()}
            if edges is not None:
                row["parent_file"] = required.get(owner)
                if key in edges:
                    child_assembly = ex._qi(model, "AssemblyDoc")
                    if child_assembly.GetLightWeightComponentCount():
                        raise UnsupportedAssembly("The subassembly still has lightweight components")
                    queue.append((key, component.GetChildren() or ()))
            components.append(row)
        if edges is not None and loaded != edges[owner]:
            raise UnsupportedAssembly(f"{owner} did not load its saved direct dependencies")
    if used != set(required):
        raise UnsupportedAssembly("Some of the saved dependencies did not load")
    return sorted(components, key=lambda row: row["instance"])


def survey_assembly(adapter, assembly, parts, originals, *, edges=None):
    """Open once, verify the loaded component graph, then read native fields."""
    keys = {drawing_path_key(str(part)): str(originals[part]) for part in parts}
    start = perf_counter()
    with adapter._close_opened_documents(), adapter._native_document(assembly, close_after=True) as ex:
        opened = perf_counter()
        try:
            graph = _graph(ex, keys, edges)
        except UnsupportedAssembly as error:
            raise CadError(CHECKS_NOT_PASSED, str(error)) from error
        checked = perf_counter()
        ex.op_inspect()
        inspected = perf_counter()
        inspect = ex.readback["inspect"][-1]
        native = adapter._read_native_document(ex)
        read = perf_counter()
    expected = keys.keys() if edges is None else edges[drawing_path_key(str(assembly))]
    if native.get("unresolved_references") or {drawing_path_key(p) for p in native["references"]} != expected:
        raise UnsupportedAssembly("Native readback did not confirm direct model references")
    for component in inspect["components"]:
        component["file"] = keys.get(drawing_path_key(component["file"]))
        if component["file"] is None:
            raise UnsupportedAssembly("The component metadata did not match the loaded reference")
    inspect["components"].sort(key=lambda row: row["instance"])
    native["references"] = sorted(keys[drawing_path_key(path)] for path in native["references"])
    native["file"] = str(originals[assembly])
    if edges is not None and assembly != originals[assembly]:
        if assembly.parent.name.casefold() in str((inspect, native)).casefold():
            raise UnsupportedAssembly("Readback contains paths from the temporary staging directory")
    timings = {"open": opened - start, "graph": checked - opened, "inspect": inspected - checked,
               "native": read - inspected, "close": perf_counter() - read}
    return (inspect, native, None, []), graph, timings


def verify_leaf_parts(adapter, parts):
    for part in parts:
        if adapter.sw.GetDocumentDependencies2(str(part), False, False, False):
            raise UnsupportedAssembly(f"{part.name} has saved external references")


def staged_assembly_survey(adapter, assembly, folder, *, include_subassemblies=False, source_scope=None):
    """Return original-path evidence only after the entire mirror has been checked."""
    started = perf_counter()
    adapter._recycle_if_needed()
    saved = _dependencies(adapter, assembly, search=False)
    if include_subassemblies and any(path.suffix.casefold() == ".sldasm" for path in saved):
        return _staged_nested_survey(adapter, assembly, folder, started, saved, source_scope)
    parts = flat_parts(adapter, assembly, saved=saved)
    with local_mirror(folder, [assembly, *parts]) as (local, digests):
        leaves = [local[part] for part in parts]
        verify_leaf_parts(adapter, leaves)
        adapter._builds += 1
        survey, _, steps = survey_assembly(adapter, local[assembly], leaves, {value: key for key, value in local.items()})
    snapshot = {"method": "flat_assembly_mirror", "source_sha256": digests[assembly],
                "loaded_part_sha256": {str(part): digests[part] for part in parts},
                "seconds": round(perf_counter() - started, 3), "native_open_seconds": round(steps["open"], 3)}
    return survey, snapshot


def _staged_nested_survey(adapter, assembly, folder, started, saved, source_scope):
    dependencies = nested_dependencies(adapter, assembly, saved=saved, source_scope=source_scope)
    with local_mirror(folder, [assembly, *dependencies]) as (local, digests):
        edges = mirror_edges(adapter, local)
        names = {drawing_path_key(str(path)): path.name.casefold() for path in local.values()}
        verified_parents = {names[parent]: sorted(names[child] for child in refs) for parent, refs in edges.items()}
        adapter._builds += 1
        survey, _, steps = survey_assembly(adapter, local[assembly], [local[p] for p in dependencies],
                                           {value: key for key, value in local.items()}, edges=edges)
    snapshot = {"method": "nested_assembly_mirror", "source_sha256": digests[assembly],
                "loaded_model_sha256": {str(path): digests[path] for path in dependencies},
                "verified_parent_refs": verified_parents,
                "seconds": round(perf_counter() - started, 3), "native_open_seconds": round(steps["open"], 3)}
    return survey, snapshot
