"""Creo 端"修改现有模型"：inspect / apply_edits / references / refresh（CAD 无关的编辑语义在 cadmcp.edit）。

只做翻译：把平台统一的 inspect 结构与 edit op 映射到 Creopyson（CREOSON）调用。
平台统一 mm / deg / kg：尺寸与质量按 Creo 模型单位换算（file_get_length_units / file_get_mass_units），
查不到单位时假设 mm / kg 并在返回的 warnings 中提示。
⚠ 字段名按 creopyson 0.7.x 源码与 CREOSON 文档编写，实机核对项见 docs/WINDOWS_TEST.md「Creo 修改现有模型」。
"""
from __future__ import annotations

import re
from collections.abc import Callable
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any

from ...changeset import _sha256
from ...edit import verify_edit_values
from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from .files import CreoSave, document_name, open_document, resident_file

# Creo 长度单位名 → mm；质量单位名 → kg（小写，精确或前缀匹配）
LENGTH_TO_MM = {"mm": 1.0, "millimeter": 1.0, "cm": 10.0, "centimeter": 10.0, "m": 1000.0, "meter": 1000.0,
                "in": 25.4, "inch": 25.4, "ft": 304.8, "foot": 304.8}
MASS_TO_KG = {"kg": 1.0, "kilogram": 1.0, "g": 1e-3, "gram": 1e-3, "tonne": 1000.0, "ton": 1000.0,
              "lbm": 0.45359237, "pound": 0.45359237, "lb": 0.45359237}
SUPPRESSED_STATUS = {"SUPPRESSED", "PROGRAM_SUPPRESSED", "FAMILY_TABLE_SUPPRESSED", "SIMP_REP_SUPPRESSED", "INACTIVE"}
REF_DIM = re.compile(r"^rd\d+", re.I)  # Creo 参考（从动）尺寸默认名 rdN
EQ_LINE = re.compile(r"^\s*([A-Za-z_][\w:.]*)\s*=\s*(.+?)\s*$")


def unit_factor(unit: str | None, table: dict[str, float]) -> float | None:
    u = (unit or "").strip().lower()
    if not u:
        return None
    if u in table:
        return table[u]
    return next((v for k, v in table.items() if len(k) > 2 and u.startswith(k)), None)


def _kind(name: str) -> str:
    return {".prt": "part", ".asm": "assembly", ".drw": "drawing"}.get(Path(document_name(name)).suffix.lower(), "?")


class CreoEditor:
    def __init__(self, client: Any, toolkit: Any = None):
        self.c = client
        self.tk = toolkit

    def verify_shaft(self, name: str, *, volume_mm3: float | None = None) -> dict[str, Any] | None:
        from .shaft import read_shaft

        return read_shaft(self.c, self.tk, name, volume_mm3=volume_mm3) if _kind(name) == "part" else None

    def verify_plate(self, name: str, **expected) -> dict[str, Any] | None:
        from .plate import read_plate

        return read_plate(self.c, self.tk, name, **expected) if _kind(name) == "part" else None

    def open(self, path: Path, display: bool = True) -> str:
        self.c.creo_cd(str(path.parent.resolve()))
        return open_document(self.c, path, display=display, activate=display)

    def _units(self, name: str) -> tuple[float, float, list[str]]:
        """(长度→mm 系数, 质量→kg 系数, 警告)。"""
        warns: list[str] = []
        try:
            lf = unit_factor(self.c.file_get_length_units(file_=name), LENGTH_TO_MM)
        except Exception as e:  # noqa: BLE001
            lf = None
            warns.append(f"读取长度单位失败（{e}）")
        try:
            mf = unit_factor(self.c.file_get_mass_units(file_=name), MASS_TO_KG)
        except Exception as e:  # noqa: BLE001
            mf = None
            warns.append(f"读取质量单位失败（{e}）")
        if lf is None:
            lf = 1.0
            warns.append("无法确定模型长度单位，按 mm 处理；若模型是 inch 等单位，尺寸与修改值会错")
        if mf is None:
            mf = 1.0
            warns.append("无法确定模型质量单位，按 kg 处理")
        return lf, mf, warns

    # ---- inspect ----
    def inspect(self, path: Path) -> dict[str, Any]:
        before = self._loaded_names() if _kind(path.name) in ("assembly", "drawing") else None
        try:
            name = self.open(path, display=before is None)
        except CadError:
            raise
        except Exception as e:  # noqa: BLE001
            raise CadError(NATIVE_ERROR, f"Creo open {path.name} failed: {e}") from None
        try:
            return self._inspect(name)
        finally:
            if before is not None and name.casefold() not in before:
                self._release_loaded({name: None}, before)

    def _inspect(self, name: str, *, include_positions=True) -> dict[str, Any]:
        from .plate import POSITION_PREFIX, position_variables

        c = self.c
        kind = _kind(name)
        lf, mf, warns = self._units(name)

        feats = []
        for f in c.feature_list(file_=name, inc_unnamed=True) or []:
            status = str(f.get("status", "ACTIVE")).upper()
            fid = f.get("feat_id", f.get("feature_id"))
            feats.append({"name": f.get("name") or f"id{fid}", "type": f.get("feat_type") or f.get("type") or "",
                          "suppressed": status in SUPPRESSED_STATUS, "status": status, "id": fid, "parents": []})

        dims = []
        try:
            raw = c.dimension_list_detail(file_=name)
        except Exception:  # noqa: BLE001  老版本 CREOSON 没有 list_detail
            raw = c.dimension_list(file_=name)
        for d in raw or []:
            if d.get("dwg_dim") and kind != "drawing":
                continue
            try:
                v = float(d.get("value"))
            except (TypeError, ValueError):
                continue  # 字符串/编码尺寸不参与数值修改
            ang = str(d.get("dim_type", "")).lower() == "angular"
            dims.append({"name": d["name"], "value": round(v if ang else v * lf, 6), "unit": "deg" if ang else "mm",
                         "feature": None, "driven": bool(REF_DIM.match(d["name"]))})

        variables, props = [], []
        parameters = c.parameter_list(file_=name) or []
        for p in parameters:
            ptype = str(p.get("type", "")).upper()
            if ptype in ("DOUBLE", "INTEGER"):
                variables.append({"name": p["name"], "value": p.get("value"), "equation": f"{p['name']} = {p.get('value')}"})
            elif ptype in ("STRING", "BOOL") and not p.get("encoded"):
                props.append({"name": p["name"], "value": str(p.get("value"))})
        if include_positions and kind == "part" and any(p["name"].upper().startswith(POSITION_PREFIX) for p in parameters):
            variables.extend(position_variables(self.verify_plate(name)))

        equations = []
        try:
            for line in c.file_relations_get(file_=name) or []:
                m = EQ_LINE.match(str(line))
                if m:
                    equations.append({"lhs": m.group(1), "rhs": m.group(2), "index": len(equations)})
        except Exception as e:  # noqa: BLE001
            warns.append(f"读取关系式失败（{e}）：无法判断尺寸是否被关系式驱动")

        info: dict[str, Any] = {
            "kind": kind, "features": feats, "dimensions": dims, "equations": equations, "variables": variables,
            "properties": props,
            "references": [x["name"] for x in feats if str(x["type"]).upper().startswith(("DATUM", "COORD"))]}
        if kind == "assembly":
            info["components"] = self._components(name)
        if kind in ("part", "assembly"):
            try:
                info["mass_kg"] = round(float(c.file_massprops(file_=name)["mass"]) * mf, 4)
            except Exception as e:  # noqa: BLE001
                warns.append(f"读取质量失败（{e}）")
        if kind == "part":
            try:
                info["material"] = c.file_get_cur_material(file_=name) or ""
            except Exception:  # noqa: BLE001
                info["material"] = ""
            info["bbox_mm"] = None
        if warns:
            info["warnings"] = warns
        return info

    def assembly_children(self, name: str, *, active_only: bool = False) -> list[dict[str, Any]]:
        options = {"exclude_inactive": True, "skeletons": True} if active_only else {}
        res = self.c.bom_get_paths(file_=name, paths=True, top_level=True, **options) or {}
        node = res.get("children")
        if isinstance(node, dict):  # 根节点是装配自身，其 children 才是直接子件
            node = node.get("children", [])
        return list(node or [])

    def _components(self, name: str) -> list[dict[str, Any]]:
        out = []
        for ch in self.assembly_children(name):
            f = str(ch.get("file", ""))
            out.append({"instance": ch.get("seq_path") or f, "file": f, "code": f.split(".")[0],
                        "suppressed": str(ch.get("status", "ACTIVE")).upper() in SUPPRESSED_STATUS})
        return out

    # ---- references ----
    def references(self, path: Path) -> list[str] | None:
        kind = _kind(path.name)
        if kind not in ("assembly", "drawing"):
            return None
        try:
            before = self._loaded_names()
            name = self.open(path, display=False)
            files = []
            try:
                files = self._references_in_session(name)
            finally:
                if name.casefold() not in before:
                    self._release_loaded({name: files}, before)
        except Exception as e:  # noqa: BLE001
            raise CadError(NATIVE_ERROR, f"Creo references of {path.name} failed: {e}") from None
        return list(dict.fromkeys(f for f in files if f))

    def session_models(self) -> dict[str, str]:
        return {document_name(item).casefold(): document_name(item) for item in self.c.file_list() or ()}

    def _loaded_names(self) -> set[str]:
        return set(self.session_models())

    def resolved_references(self, name: str, *, active_only: bool = False) -> tuple[list[Path], list[str]]:
        files, unresolved = [], []
        for ref in dict.fromkeys(self._references_in_session(name, active_only=active_only)):
            logical = document_name(Path((ref or "").replace("\\", "/")).name)
            info = self.c.file_get_fileinfo(file_=logical) if logical and self.c.file_exists(logical) else None
            file = resident_file(info, logical) if info else None
            if file is None:
                unresolved.append(ref or "unknown component")
            else:
                files.append(file)
        return files, unresolved

    def _references_in_session(self, name: str, *, active_only: bool = False) -> list[str]:
        if _kind(name) == "drawing":
            return [ref or "" for ref in self.c.drawing_list_models(drawing=name) or ()]
        if _kind(name) == "assembly":
            return [child.get("file") or "" for child in self.assembly_children(name, active_only=active_only)]
        return []

    def _release_loaded(self, opened: dict[str, list[str] | None], before: set[str]) -> None:
        new = self.session_models()
        pending = list(opened)
        seen = set(opened)
        deps: dict[str, list[str]] = {}
        while pending:
            name = pending.pop()
            refs = opened.get(name)
            if refs is None:
                refs = self._references_in_session(name)
            deps[name] = []
            for ref in refs:
                key = document_name(Path(ref.replace("\\", "/")).name).casefold()
                if key not in new or key in before:
                    continue
                child = new[key]
                deps[name].append(child)
                if child not in seen:
                    seen.add(child)
                    pending.append(child)
        for name in reversed(tuple(TopologicalSorter(deps).static_order())):
            self._discard(name)

    # ---- apply_edits ----
    def apply_edits(self, path: Path, edits: list[Any], *, before_regenerate: Callable[[str], None] | None = None) -> dict[str, Any]:
        from .plate import CONTROL_PREFIXES, METADATA_PREFIXES, check_plate_edits, position_variables
        from .plate_drawing import PITCH_PREFIX, PREFIX as PLATE_ORDINATE_PREFIX
        from .shaft import MARKER

        c = self.c
        if any(e.op == "replace_component" for e in edits):
            raise CadError(CAPABILITY_UNSUPPORTED, "Creo: replace_component 暂不支持（creopyson 没有替换组件函数）",
                           hint="需要 CREOSON 扩展命令（J-Link 替换组件）；或在 Creo 中手工替换后再导入")
        loaded = self._loaded_names() if _kind(path.name) in ("assembly", "drawing") else None
        name = self.open(path, display=loaded is None)
        before = self._inspect(name, include_positions=False)
        keep_loaded = loaded is None or name.casefold() in loaded
        saved = CreoSave(path)
        lf, _, warns = self._units(name)
        units = {d["name"]: d["unit"] for d in before["dimensions"]}
        try:
            if _kind(name) == "part":
                for e in edits:
                    if e.op in ("set_property", "set_variable") and (
                        e.name.upper() == MARKER or e.name.upper().startswith(METADATA_PREFIXES)
                        or (e.op == "set_property" and e.name.upper().startswith(CONTROL_PREFIXES))
                    ):
                        raise ValueError(f"{e.name} is reserved for Creo model validation")
            elif _kind(name) == "drawing" and any(
                e.op == "set_property" and e.name.upper().startswith((PLATE_ORDINATE_PREFIX, PITCH_PREFIX)) for e in edits
            ):
                raise ValueError("Creo plate location metadata is reserved for drawing validation")
            plate = self.verify_plate(name)
            requested = {e.name.upper(): e.value for e in edits if e.op == "set_variable"}
            controls = (plate or {}).get("plate_position_controls", {})
            before["variables"].extend(position_variables(plate))
            preserve_centers = not any(e.op == "set_dimension" for e in edits)
            if plate is not None and preserve_centers and requested.keys() & (controls.keys() | set(plate["plate_diameter_parameters"].values())):
                check_plate_edits(plate, requested)
            for e in edits:
                if e.op == "set_dimension":
                    v = e.value if units.get(e.name) == "deg" else e.value / lf
                    c.dimension_set(e.name, v, file_=name)
                elif e.op == "set_variable":
                    if control := controls.get(e.name.upper()):
                        c.dimension_set(control["dimension"], (e.value - control["origin_mm"]) / lf, file_=name)
                    else:
                        c.parameter_set(e.name, e.value, file_=name, no_create=True)
                elif e.op == "set_property":
                    c.parameter_set(e.name, e.value, file_=name, type_="STRING")
                elif e.op == "suppress":
                    (c.feature_suppress if e.suppressed else c.feature_resume)(file_=name, name=e.feature)
                elif e.op == "set_material":
                    c.file_set_cur_material(e.material, file_=name)
            if before_regenerate is not None:
                before_regenerate(name)
            regen = self._regenerate(name)
            if regen["status"] != "errors":
                self.verify_shaft(name)
                if plate is not None:
                    self.verify_plate(name, before=plate, expect_values=requested, preserve_centers=preserve_centers)
                verify_edit_values(self._inspect(name), edits)
        except Exception as ex:  # noqa: BLE001
            regen = {"status": "errors", "errors": [str(ex)], "warnings": []}
        regen["warnings"] = [*regen["warnings"], *warns]
        if regen["status"] == "errors":
            if keep_loaded:
                self._discard(name)
            else:
                self._release_loaded({name: None}, loaded)
            return {"regen": regen, "after": before}
        try:
            c.file_save(file_=name)
            written = saved.written_file()
        finally:
            if keep_loaded:
                self._discard(name)
            else:
                self._release_loaded({name: None}, loaded)
        if c.file_exists(name):
            raise CadError(NATIVE_ERROR, f"Creo kept {name} loaded after saving, so its saved edits could not be verified")
        digest = _sha256(written)
        try:
            after = self.inspect(written)
            commands = verify_edit_values(after, edits)
        except ValueError as exc:
            raise CadError(NATIVE_ERROR, f"Creo saved edit readback failed for {written.name}", hint=str(exc)) from exc
        if _sha256(written) != digest:
            raise CadError(NATIVE_ERROR, f"Creo file changed during saved edit readback: {written}")
        return {"regen": regen, "after": after, "native_file": str(written.resolve()),
                "saved_edit_verification": {"commands": commands, "sha256": digest}}

    def _regenerate(self, name: str) -> dict[str, Any]:
        try:
            self.c.file_regenerate(file_=name)
        except Exception as e:  # noqa: BLE001
            return {"status": "errors", "errors": [f"regenerate: {e}"], "warnings": []}
        return {"status": "ok", "errors": [], "warnings": []}

    def _discard(self, name: str) -> None:
        try:
            self.c.file_erase(file_=name, erase_children=False)
        except Exception:  # noqa: BLE001
            pass

    # ---- refresh ----
    def refresh(self, path: Path, preload: list[Path] | None = None, *,
                check_drawing: Callable[[str], dict] | None = None,
                before_regenerate: Callable[[str], None] | None = None) -> dict[str, Any]:
        errors: list[str] = []
        written = None
        annotations = {}
        opened: dict[str, list[str] | None] = {}
        try:
            before = self._loaded_names()
            for q in preload or []:
                name = self.open(q, display=False)
                if name.casefold() not in before:
                    opened[name] = None
            name = self.open(path, display=False)
            if _kind(name) in ("assembly", "drawing"):
                opened[name] = None  # 后续读取使用磁盘中的最新迭代。
            saved = CreoSave(path)
            if _kind(name) == "drawing":
                self.c.drawing_regenerate(drawing=name)
                if check_drawing is not None:
                    annotations = check_drawing(name)
                    if annotations.get("dangling"):
                        raise ValueError("native drawing has missing annotations or unresolved references")
            else:
                if before_regenerate is not None:
                    before_regenerate(name)
                self.c.file_regenerate(file_=name)
                self.verify_shaft(name)
                self.verify_plate(name)
            self.c.file_save(file_=name)
            written = saved.written_file()
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))
        finally:
            if opened:
                try:
                    self._release_loaded(opened, before)
                except Exception as e:  # noqa: BLE001
                    errors.append(f"release refreshed documents: {e}")
        return {"status": "errors" if errors else "ok", "dangling": 0, **annotations, "exports": [],
                **({"native_file": str(written.resolve())} if written else {}), **({"errors": errors} if errors else {})}
