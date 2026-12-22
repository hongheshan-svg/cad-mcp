"""Bind saved component metadata to the native SolidWorks BOM columns."""
from __future__ import annotations

import math
import shutil
from contextlib import contextmanager
from dataclasses import astuple, fields, replace
from pathlib import Path
from tempfile import mkdtemp

from ...errors import CHECKS_NOT_PASSED, NATIVE_ERROR, CadError
from .executor import OpFailed


def _column_values(model, configuration: str) -> dict[str, str]:
    values = {}
    for scope in ("", configuration):
        manager = model.Extension.CustomPropertyManager(scope)
        for name in manager.GetNames() or ():
            key = name.casefold()
            if key in {"partno", "description", "material"}:
                _, _, value, _, _ = manager.Get6(name, True)
                values[key] = value.strip()
    return values


def _read_component(adapter, path, source):
    if source.native_references:
        references = {Path(owner) if owner else path: set(map(Path, files)) for owner, files in source.native_references.items()}
        return adapter.read_component_source(path, source.source, references=references)
    return adapter.read_component_source(path, source.source)


def _changed_fields(expected, actual):
    from .workspace_subassembly import same_member_identity, same_member_placement

    if expected.native_members:
        # SolidWorks re-evaluates geometry when a subassembly is reopened on its own.
        # Keep identity, configuration and dependency hashes exact, while comparing measurements numerically.
        if math.isclose(expected.mass_kg, actual.mass_kg, rel_tol=1e-7, abs_tol=1e-8):
            actual = replace(actual, mass_kg=expected.mass_kg)
        if all(abs(a - b) <= 1e-4 for a, b in zip(astuple(expected.bbox), astuple(actual.bbox), strict=True)):
            actual = replace(actual, bbox=expected.bbox)
        if len(expected.native_members) == len(actual.native_members) and all(
            same_member_identity(old, new) and same_member_placement(old, new)
            for old, new in zip(expected.native_members, actual.native_members, strict=True)
        ):
            actual = replace(actual, native_members=expected.native_members)
    elif expected.native_configuration and actual.native_configuration == expected.native_configuration:
        # CreateMassProperty on an unchanged part can return adjacent doubles
        # across cold opens. Do not extend the subassembly tolerance to parts.
        a, b = expected.mass_kg, actual.mass_kg
        if (a != b and a > 0 and b > 0 and math.isfinite(a) and math.isfinite(b)
                and math.nextafter(a, b) == b):
            actual = replace(actual, mass_kg=a)
        # Reopening the very same multibody part can shift GetExtremePoint
        # by two floating-point steps. Compare each bound at its own precision.
        if all(math.isfinite(a) and math.isfinite(b) and abs(a-b) <= 2 * min(math.ulp(a), math.ulp(b))
               for a, b in zip(astuple(expected.bbox), astuple(actual.bbox), strict=True)):
            actual = replace(actual, bbox=expected.bbox)
    return [field.name for field in fields(expected) if getattr(expected, field.name) != getattr(actual, field.name)]


def _prepare_part(adapter, path, staged, source) -> dict:
    from .adapter import _digest

    digest = _digest(path)
    actual = _read_component(adapter, path, source)
    if changed := _changed_fields(source, actual):
        details = {"changed_fields": changed}
        if "mass_kg" in changed:
            details.update(planned_mass_kg=source.mass_kg, read_mass_kg=actual.mass_kg)
        raise CadError(CHECKS_NOT_PASSED, f"{path.name} differs from the component used to plan this assembly",
                       hint="重新构建装配以采用当前模型与构型", details=details)
    configuration = source.native_configuration
    with adapter._close_opened_documents(), adapter._native_document(path, close_after=True) as ex:
        current = _column_values(ex.model, configuration)
    expected = {"PartNo": source.part_no, "Description": source.title, "Material": source.material or ""}
    updates = {name: value for name, value in expected.items() if current.get(name.casefold(), "") != value}
    if not updates:
        return {}
    staged.parent.mkdir()
    shutil.copy2(path, staged)
    if _digest(staged) != digest:
        raise CadError(CHECKS_NOT_PASSED, f"{path.name} changed while copying BOM inputs")
    with adapter._close_opened_documents(), adapter._native_document(staged, close_after=True, readonly=False) as ex:
        if ex.model.ConfigurationManager.ActiveConfiguration.Name != configuration:
            raise OpFailed(f"{path.name} opened in a different configuration")
        manager = ex.model.Extension.CustomPropertyManager(configuration)
        for name, value in updates.items():
            result = manager.Add3(name, ex.c.swCustomInfoText, value, ex.c.swCustomPropertyReplaceValue)
            if result != ex._k("swCustomInfoAddResult_AddedOrChanged", 0):
                raise OpFailed(f"{path.name} could not set BOM property {name}: {result}")
        ex.op_save_document()
    if changed := _changed_fields(source, _read_component(adapter, staged, source)):
        raise CadError(CHECKS_NOT_PASSED, f"{path.name} changed its measured geometry or identity when binding BOM properties",
                       details={"changed_fields": changed})
    with adapter._close_opened_documents(), adapter._native_document(staged, close_after=True) as ex:
        saved = _column_values(ex.model, configuration)
    if any(saved.get(name.casefold(), "") != value for name, value in expected.items()):
        raise CadError(CHECKS_NOT_PASSED, f"{path.name} did not retain its BOM properties after reopening")
    if _digest(path) != digest:
        raise CadError(CHECKS_NOT_PASSED, f"{path.name} changed while preparing BOM properties")
    return {"configuration": configuration, "properties": updates, "before_sha256": digest.hex(),
            "after_sha256": _digest(staged).hex()}


@contextmanager
def prepare_workspace_bom(adapter, plan, assembly, model_file: Path, work: Path):
    """Stage component metadata and restore original working files if drawing export fails."""
    from .adapter import _digest

    work = work.resolve()
    included = {row.get("source") for row in plan.bom}
    parts = {}
    for instance in getattr(assembly, "instances", ()):
        source = instance.source
        if source.native_configuration is not None and source.source in included:
            path = (work / source.source.removeprefix("file:")).resolve()
            if work not in path.parents:
                raise CadError(CHECKS_NOT_PASSED, f"{path} is outside the change workspace")
            parts[path] = source
    if not parts:
        yield []
        return
    adapter.prepare_edit_measurement([model_file, *parts])
    directory = Path(mkdtemp(prefix=".bom-properties-", dir=work.parent)).resolve()
    prepared, replaced = {}, {}
    cleanup = True
    try:
        for index, (path, source) in enumerate(parts.items()):
            staged = directory / str(index) / path.name
            if (evidence := _prepare_part(adapter, path, staged, source)):
                prepared[path] = (staged, {"file": path.relative_to(work).as_posix(), **evidence})
        for path, (staged, evidence) in prepared.items():
            if _digest(path).hex() != evidence["before_sha256"]:
                raise CadError(CHECKS_NOT_PASSED, f"{path.name} changed while checking BOM input files")
            backup = directory / f"original-{staged.parent.name}"
            shutil.copy2(path, backup)
            staged.replace(path)
            replaced[path] = backup
            if parts[path].native_references:
                if changed := _changed_fields(parts[path], _read_component(adapter, path, parts[path])):
                    raise CadError(CHECKS_NOT_PASSED, f"{path.name} changed when installing BOM properties",
                                   details={"changed_fields": changed})
        yield [evidence for _, evidence in prepared.values()]
    except Exception:
        try:
            for path, backup in reversed(tuple(replaced.items())):
                backup.replace(path)
        except OSError as error:
            cleanup = False
            raise CadError(NATIVE_ERROR, "SolidWorks could not restore a working part after a drawing failure",
                           hint=f"Backup files: {directory}; {error}") from error
        raise
    finally:
        if cleanup and directory.parent == work.parent:
            shutil.rmtree(directory)
