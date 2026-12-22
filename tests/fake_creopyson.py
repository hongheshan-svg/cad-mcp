"""记录调用并按 Creopyson 0.7.8 的 API 签名拒绝未知函数名和参数。"""
from __future__ import annotations

import re
import sys
import types
from pathlib import Path
from typing import Any

from fake_pdf import drawing_pdf_bytes

from cadmcp.adapters.creo.files import document_name, document_version
from cadmcp.detailing import SHEETS

SIGS = {
    "creo_cd": ["dirname"],
    "creo_pwd": [],
    "creo_set_creo_version": ["version"],
    "connect": [],
    "is_creo_running": [],
    "file_exists": ["file_"],
    "file_get_fileinfo": ["file_"],
    "file_get_length_units": ["file_"],
    "file_massprops": ["file_"],
    "file_relations_get": ["file_"],
    "file_relations_set": ["file_", "relations"],
    "file_regenerate": ["file_", "display"],
    "dimension_list_detail": ["name", "file_", "dim_type", "encoded", "select"],
    "dimension_set": ["name", "value", "file_"],
    "geometry_bound_box": ["file_"],
    "feature_list": ["file_", "inc_unnamed"],
    "bom_get_paths": ["file_", "paths", "top_level", "exclude_inactive", "skeletons"],
    "file_display": ["file_", "activate"],
    "file_list": ["file_"],
    "file_erase": ["file_", "erase_children"],
    "file_open": ["file_", "dirname", "generic", "display", "activate", "new_window", "regen_force"],
    "file_open_errors": ["file_"],
    "file_save": ["file_"],
    "parameter_list": ["file_"],
    "parameter_set": ["name", "value", "file_", "type_", "designate", "encoded", "no_create"],
    "parameter_delete": ["name", "file_"],
    "drawing_create": ["template", "model", "drawing", "scale", "display", "activate", "new_window"],
    "drawing_create_gen_view": ["model_view", "point", "drawing", "view", "sheet", "model", "scale",
                                "display_data", "exploded"],
    "drawing_create_proj_view": ["parent_view", "point", "drawing", "view", "sheet", "display_data", "exploded"],
    "drawing_regenerate": ["drawing"],
    "drawing_list_models": ["model", "drawing"],
    "drawing_list_views": ["drawing", "view"],
    "drawing_get_view_loc": ["view", "drawing"],
    "drawing_get_view_scale": ["view", "drawing"],
    "interface_export_pdf": ["file_", "dirname", "filename"],
    "interface_export_file": ["file_type", "file_", "filename", "dirname", "geom_flags", "advanced"],
}


def native_fixture(path: Path) -> Path:
    path.write_bytes(b"#UGC mock Creo Parametric 10.0\n")
    return path


def write_iteration(path: Path) -> Path:
    iterations = (p.suffix[1:] for p in path.parent.glob(path.name + ".*"))
    iteration = max((int(i) for i in iterations if i.isdigit()), default=0) + 1
    return native_fixture(path.with_name(f"{path.name}.{iteration}"))


class FakeCreoClient:
    def __init__(self):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail: set[str] = set()  # 让这些方法抛异常；"ext" 表示所有扩展命令
        self.views: list[str] = []
        self.view_centers: dict[str, dict] = {}
        self.view_scales: dict[str, float] = {}
        self.drawing_views: dict[str, tuple[list, dict, dict]] = {}
        self.drawing_paper: dict[str, tuple[int, int]] = {}
        self.resident: dict[str, Path] = {}
        self.dependencies: dict[str, set[str]] = {}
        self.saved_dependencies: dict[str, set[str]] = {}
        self.boxes: dict[str, dict[str, float]] = {}
        self.volumes: dict[str, float] = {}
        self.relations: dict[str, list[str]] = {}
        self.dimensions: dict[str, dict[str, float]] = {}
        self.parameters: dict[str, dict[str, dict[str, Any]]] = {}
        self.length_unit = "millimeter"
        self.cwd: Path | None = None
        self.skip_save = False
        self.skip_export = False

    def __getattr__(self, name):
        if name not in SIGS:
            raise AttributeError(f"creopyson.Client has no method {name!r}")

        def call(*args, **kw):
            allowed = SIGS[name]
            assert len(args) <= len(allowed), f"{name}: too many positional args"
            kw = {**dict(zip(allowed, args)), **kw}
            bad = set(kw) - set(allowed)
            assert not bad, f"{name}: unknown parameter(s) {bad}; real: {allowed}"
            self.calls.append((name, kw))
            if name in self.fail:
                raise RuntimeError(f"{name} failed")
            if name == "is_creo_running":
                return True
            if name == "creo_cd":
                self.cwd = Path(kw["dirname"])
            if name == "creo_pwd":
                return str(self.cwd or Path.cwd())
            if name == "file_exists":
                return kw["file_"].casefold() in self.resident
            if name == "file_list":
                return list(self.resident)
            if name == "file_erase":
                filename = kw["file_"].casefold()
                assert kw["erase_children"] is False
                if any(filename in refs for parent, refs in self.dependencies.items() if parent in self.resident):
                    raise RuntimeError(f"{filename} is still in use")
                self.resident.pop(filename, None)
                if filename in self.dependencies:
                    self.saved_dependencies[filename] = self.dependencies.pop(filename)
            if name == "file_get_fileinfo":
                path = self.resident[kw["file_"].casefold()]
                return {"file": document_name(path.name), "dirname": str(path.parent),
                        "revision": int(path.suffix[1:]) if path.suffix[1:].isdigit() else 0}
            if name == "file_open":
                path = Path(kw["dirname"]) / kw["file_"]
                assert path.is_file()
                self._retrieve(path)
            if name == "file_open_errors":
                return False
            if name == "parameter_list":
                assert kw["file_"].casefold() in self.resident
                return list(self.parameters.get(kw["file_"].casefold(), {}).values())
            if name == "parameter_set":
                self.parameters.setdefault(kw["file_"].casefold(), {})[kw["name"]] = {
                    "name": kw["name"], "value": kw["value"], "type": kw.get("type_", "DOUBLE")}
            if name == "parameter_delete":
                del self.parameters[kw["file_"].casefold()][kw["name"]]
            if name == "file_get_length_units":
                return self.length_unit
            if name == "file_massprops":
                return {"volume": self.volumes.get(kw["file_"], 0.0)}
            if name == "file_relations_get":
                return self.relations.get(kw["file_"], []).copy()
            if name == "file_relations_set":
                self.relations[kw["file_"]] = list(kw["relations"])
            if name == "file_regenerate":
                file = kw["file_"].casefold()
                for relation in self.relations.get(file, ()):
                    match = re.fullmatch(r"(d\d+) = (\(?\w+\[\w+\](?: \+ \w+\[\w+\])*\)?)(?: / ([0-9.]+))?", relation)
                    if match:
                        names = re.findall(r"(\w+)\[\w+\]", match[2])
                        parameters = self.parameters.get(file, {})
                        if all(key in parameters for key in names):
                            self.dimensions[file][match[1]] = sum(float(parameters[key]["value"]) for key in names) / float(match[3] or 1)
            if name == "dimension_list_detail":
                return [{"name": symbol, "value": value} for symbol, value in self.dimensions.get(kw["file_"], {}).items()]
            if name == "dimension_set":
                self.dimensions.setdefault(kw["file_"].casefold(), {})[kw["name"]] = kw["value"]
            if name == "geometry_bound_box":
                return self.boxes[kw["file_"].casefold()]
            if name == "feature_list":
                return [{"name": "Base"}]
            if name == "bom_get_paths":
                return {"children": {"children": [{"file": ref} for ref in sorted(self.dependencies[kw["file_"].casefold()])]}}
            if name == "drawing_list_models":
                return sorted(self.dependencies[kw["drawing"].casefold()])
            if name == "file_save" and not self.skip_save:
                assert self.cwd is not None
                path = write_iteration(self.cwd / kw["file_"])
                self.resident[kw["file_"].casefold()] = path
            if name == "drawing_create":
                filename = (kw.get("drawing") or Path(kw["model"]).stem) + ".drw"
                key = filename.casefold()
                if key in self.resident:
                    raise RuntimeError(f"{filename} already exists in session")
                self.resident[key] = (self.cwd or Path.cwd()) / filename
                self.dependencies[key] = {kw["model"].casefold()}
                self.parameters.pop(key, None)
                self.views = []
                self.view_centers = {}
                self.view_scales = {}
                self.drawing_views[key] = self.views, self.view_centers, self.view_scales
                self.drawing_paper[key] = SHEETS.get(Path(kw["template"]).stem.upper(), SHEETS["A3"])
                return filename
            if name in ("drawing_create_gen_view", "drawing_create_proj_view"):
                view = kw["view"]
                point = kw["point"]
                parent = kw.get("parent_view")
                self.views.append(view)
                self.view_centers[view] = ({axis: point[axis] + self.view_centers[parent][axis] for axis in "xyz"}
                                           if parent else point.copy())
                self.view_scales[view] = self.view_scales[parent] if parent else kw.get("scale", 1.)
            if name == "drawing_list_views":
                views, _, _ = self.drawing_views.get(kw["drawing"].casefold(), (self.views, {}, {}))
                return list(views)
            if name == "drawing_get_view_loc":
                return self.drawing_views[kw["drawing"].casefold()][1][kw["view"]].copy()
            if name == "drawing_get_view_scale":
                return self.drawing_views[kw["drawing"].casefold()][2][kw["view"]]
            if name.startswith("interface_export_") and not self.skip_export:
                pdf = name.endswith("pdf")
                stage = (Path(kw["dirname"]) / kw["filename"]).with_suffix(".pdf" if pdf else ".stp")
                if pdf:
                    key = document_name(kw["file_"]).casefold()
                    paper = self.drawing_paper.get(key, SHEETS["A3"])
                    title = self.resident[key].name if key in self.resident else key
                    stage.write_bytes(drawing_pdf_bytes(paper, title=title))
                else:
                    stage.write_bytes(b"ISO-10303-21;\nmock export\n")
            return None
        return call

    def _retrieve(self, path: Path) -> None:
        logical = document_name(path.name).casefold()
        if logical in self.resident:
            return
        self.resident[logical] = path
        if logical not in self.dependencies and logical in self.saved_dependencies:
            self.dependencies[logical] = self.saved_dependencies[logical].copy()
        for child in self.dependencies.get(logical, ()):
            candidates = [q for q in path.parent.iterdir() if q.is_file() and document_name(q.name).casefold() == child]
            if candidates:
                self._retrieve(max(candidates, key=lambda q: document_version(q.name)[1]))

    def _creoson_post(self, command, function, data=None, key_data=None):  # 与 creopyson 0.7.8 签名一致
        request = {"command": command, "function": function, "data": data}
        self.calls.append(("ext:" + function, request))
        if "ext" in self.fail:
            raise RuntimeError("Unknown command: cadmcp")
        return None


def install_fake_creopyson() -> FakeCreoClient:
    holder = FakeCreoClient()
    mod = types.ModuleType("creopyson")
    mod.Client = lambda ip_adress="localhost", port=9056: holder  # type: ignore[attr-defined]
    sys.modules["creopyson"] = mod
    return holder
