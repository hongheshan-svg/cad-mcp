"""Identify the SolidWorks design dependencies that prevent independent reuse."""
from __future__ import annotations

from ...errors import CAPABILITY_UNSUPPORTED, CadError

_EXTERNAL_FIELDS = (
    "context_model_path", "referenced_component_path", "feature", "data_type", "status",
    "referenced_entity", "affected_component",
)


def _read_columns(ex, method, count, fields, *, with_configuration=False):
    # ListExternalFileReferences2 supplies ConfigOptions and ConfigNames as
    # VARIANT outputs too. The scalar I4/BSTR slots belong to the older API.
    seeds = [None] * (len(fields) + (2 if with_configuration else 0))
    # Generated COM interfaces return the output arguments. Dynamic interfaces can need explicit slots.
    for args in (seeds, []):
        try:
            output = method(*args)
        except Exception:  # noqa: BLE001 — retry with the other supported COM calling convention
            continue
        if isinstance(output, (tuple, list)) and len(output) >= len(fields):
            break
    else:
        slots = [ex.win32.VARIANT(ex.pythoncom.VT_BYREF | ex.pythoncom.VT_VARIANT, seed)
                 for seed in seeds]
        method(*slots)
        output = [slot.value for slot in slots]
    columns = output[:len(fields)]
    if any(not isinstance(column, (tuple, list)) or len(column) != count for column in columns):
        raise ValueError("SolidWorks reference arrays do not match the reported count")
    rows = [dict(zip(fields, row, strict=True)) for row in zip(*columns, strict=True)]
    if with_configuration:
        for name, column in zip(("config_option", "config_name"), output[len(fields):]):
            if isinstance(column, (tuple, list)) and len(column) == count:
                for row, value in zip(rows, column, strict=True):
                    row[name] = value
    return rows


def require_self_contained(ex, model, file):
    extension = ex._qi(model.Extension, "ModelDocExtension")
    external_count = int(extension.ListExternalFileReferencesCount())
    auxiliary_count = int(model.ListAuxiliaryExternalFileReferencesCount())
    if not (external_count or auxiliary_count):
        return

    details = {"file": str(file), "external_count": external_count, "auxiliary_count": auxiliary_count}
    if external_count:
        try:
            details["external"] = _read_columns(ex, extension.ListExternalFileReferences2, external_count,
                                                _EXTERNAL_FIELDS, with_configuration=True)
        except Exception as error:  # noqa: BLE001 — keep the reuse guard even if the optional evidence cannot be read
            details["external_read_error"] = str(error)
    if auxiliary_count:
        try:
            details["auxiliary"] = _read_columns(ex, model.ListAuxiliaryExternalFileReferences, auxiliary_count,
                                                 ("path", "type"))
        except Exception as error:  # noqa: BLE001
            details["auxiliary_read_error"] = str(error)
    raise CadError(CAPABILITY_UNSUPPORTED, f"{file.name} has external or in-context references",
                   "保留原模型和装配上下文。按引用的特征、实体和路径核实设计输入，再选择可独立复用的模型。",
                   details=details)
