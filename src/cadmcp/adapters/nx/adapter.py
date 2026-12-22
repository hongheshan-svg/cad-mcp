"""Translate the resolved part to NX Open requests and check native results."""
from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

from ...errors import (CAD_CRASHED, CAD_TIMEOUT, CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND,
                       NATIVE_ERROR, REGEN_FAILED, SPEC_INVALID, TARGET_UNAVAILABLE, CadError)
from ...rules import rectangular_through_hole_conflict
from ..base import BuildResult, CAPABILITIES, CadAdapter
from .assembly import check_assembly, compile_assembly, read_assembly, read_interference
from .drawing import (add_fit_refresh, check_drawing, check_plate_drawing_revision, compile_drawing,
                      compile_plate_drawing_revision, compile_release_stamp, read_drawing, verify_release_stamp)
from .shaft import check_shaft, compile_shaft, read_shaft, shaft_bore_parameter, shaft_parameters, validate_bore_wall

THICKNESS = "CADMCP_Thickness"
DIAMETER_PREFIX = "CADMCP_Dia_"
PLATE_HOLE_NAME = re.compile(r"Hole_[1-9][0-9]*_([1-9][0-9]*)\Z")


def _regen(*errors):
    return {"status": "errors" if errors else "ok", "errors": list(errors), "warnings": []}


def _digest(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def _same(a, b, tolerance=0.002):
    return len(a) == len(b) and all(math.isclose(x, y, rel_tol=0, abs_tol=tolerance) for x, y in zip(a, b))


def _numbers(node, key):
    return [float(value) for value in node.attrib[key].split()]


def _position_names(hole):
    feature = PLATE_HOLE_NAME.fullmatch(hole.get("feature", ""))
    parameter = hole.get("parameter", "")
    if feature and hole.get("id") and parameter.startswith(DIAMETER_PREFIX):
        group = parameter.removeprefix(DIAMETER_PREFIX)
        return tuple(f"CADMCP_Hole{axis}_{group}_{feature[1]}" for axis in "XY")
    return ()


def _destination(directory, name):
    if not name or name.endswith((" ", ".")) or re.search(r'[<>:"/\\|?*\x00-\x1f]', name):
        raise CadError(SPEC_INVALID, f"Invalid NX document name: {name!r}")
    return directory.resolve() / f"{name}.prt"


class NXAdapter(CadAdapter):
    cad = "nx"
    ext = dict.fromkeys(("part", "assembly", "drawing"), ".prt")
    supports_release_revision = True

    def __init__(self, version: str, run_journal: str = "", timeout: float = 120, step_settings: str = ""):
        executable = shutil.which(os.path.expanduser(run_journal or "run_journal.exe"))
        if not executable:
            raise CadError(TARGET_UNAVAILABLE, "NX run_journal executable was not found",
                           hint="配置 workers[].run_journal 为 NX 随附的 run_journal.exe 完整路径")
        self.runner = str(Path(executable).absolute())
        self.timeout = timeout
        self.step_settings = Path(step_settings).expanduser().resolve() if step_settings else None
        if self.step_settings and not self.step_settings.is_file():
            raise CadError(TARGET_UNAVAILABLE, f"NX STEP settings file not found: {self.step_settings}")
        try:
            probe = self._run(ET.Element("probe"))
            self.revision = probe.attrib["revision"]
        except (CadError, KeyError) as exc:
            raise CadError(TARGET_UNAVAILABLE, f"NX journal probe failed: {exc}") from exc
        series = re.match(r"(?:NX\s*)?(\d{4})(?:\D|$)", self.revision, re.I)
        if not series or series[1] != version:
            raise CadError(TARGET_UNAVAILABLE, f"NX target requests {version}, found {self.revision}")
        self.version = version

    def _run(self, operation):
        with TemporaryDirectory(prefix="cadmcp-nx-") as directory:
            request, response = (Path(directory) / name for name in ("request.xml", "response.xml"))
            ET.ElementTree(operation).write(request, encoding="utf-8", xml_declaration=True)
            env = {**os.environ, "CADMCP_NX_REQUEST": str(request), "CADMCP_NX_RESPONSE": str(response)}
            journal = Path(__file__).with_name("journal.vb")
            try:
                worker = subprocess.run([self.runner, str(journal)], cwd=directory, env=env, capture_output=True,
                                        timeout=self.timeout, encoding="utf-8", errors="replace", check=False)
            except subprocess.TimeoutExpired as exc:
                raise CadError(CAD_TIMEOUT, f"NX {operation.tag} timed out after {self.timeout}s") from exc
            except OSError as exc:
                raise CadError(TARGET_UNAVAILABLE, f"Could not start NX journal runner: {exc}") from exc
            if worker.returncode or not response.is_file():
                details = (worker.stderr.strip() or worker.stdout.strip())[-2000:]
                raise CadError(CAD_CRASHED, f"NX {operation.tag} exited ({worker.returncode}): {details}")
            try:
                result = ET.parse(response).getroot()
            except (OSError, ET.ParseError) as exc:
                raise CadError(CAD_CRASHED, f"Invalid NX {operation.tag} response: {exc}") from exc
            if result.tag != "result" or result.get("op") != operation.tag:
                raise CadError(CAD_CRASHED, f"Unexpected response from NX {operation.tag}")
            if error := result.get("error"):
                raise CadError(REGEN_FAILED, f"NX {operation.tag}: {error}", native_code=result.get("code"))
            return result

    def info(self):
        return {"cad": self.cad, "version": self.version, "revision": self.revision, "adapter": "nxopen-journal"}

    def capabilities(self):
        active = ("build_part.extrude", "build_part.shaft", "build_assembly", "build_drawing", "open_existing", "native_readback",
                  "set_parameters_existing", "revise_plate_holes", "export.step", "export.pdf", "interference.exact")
        return {**dict.fromkeys(CAPABILITIES, "none"), **dict.fromkeys(active, "partial")}

    def file_version(self, path):
        if path.suffix.lower() != ".prt" or not path.is_file():
            return None
        try:
            result = self._run(ET.Element("identify", {"source": str(path.resolve())}))
        except CadError as exc:
            if exc.code == REGEN_FAILED:
                return None  # NX rejected the file. Creo uses the same extension.
            raise
        release = result.get("generated_by", "")
        return self.cad, release if re.fullmatch(r"\d{4}", release) else None

    @staticmethod
    def _geometry(result):
        solid = result.find("solid")
        if solid is None:
            raise CadError(NATIVE_ERROR, "NX did not return a solid for this part")
        bounds = _numbers(solid, "bounds")
        volume = float(solid.attrib["volume"])
        holes = []
        for hole in result.findall("hole"):
            row = {"name": hole.attrib["group"], "center_mm": _numbers(hole, "center"),
                   "depth_bounds_mm": _numbers(hole, "depth"), "diameter_mm": float(hole.attrib["diameter"])}
            if names := _position_names(hole):
                row.update(position_index=int(names[0].rsplit("_", 1)[1]), coordinate_controls=dict(zip("xy", names)))
            holes.append(row)
        metrics = [*bounds, volume, *(v for h in holes for v in [*h["center_mm"], *h["depth_bounds_mm"], h["diameter_mm"]])]
        if (len(bounds) != 6 or not all(math.isfinite(v) for v in metrics) or volume <= 0
                or any(len(h["center_mm"]) != 2 or len(h["depth_bounds_mm"]) != 2 or h["diameter_mm"] <= 0 for h in holes)):
            raise CadError(NATIVE_ERROR, "NX returned invalid solid or hole measurements")
        size = [b - a for a, b in zip(bounds[:3], bounds[3:])]
        if any(length <= 0 for length in size):
            raise CadError(NATIVE_ERROR, "NX solid dimensions must be positive")
        shaft = {"base_type": "shaft", **read_shaft(result)} if result.get("profile") == "shaft" else {}
        return {"source": "cad", "kind": "part", "bbox_mm": size, **shaft,
                "bbox_bounds_mm": [bounds[i] for i in (0, 3, 1, 4, 2, 5)], "volume_mm3": volume,
                "holes": holes, "feature_names": [f.attrib["name"] for f in result.findall("feature") if f.get("suppressed") != "true"]}

    @classmethod
    def _check_plate(cls, result, expected_bounds, volume, holes):
        report = cls._geometry(result)
        if (not _same(report["bbox_bounds_mm"], expected_bounds)
                or not math.isclose(report["volume_mm3"], volume, rel_tol=1e-6, abs_tol=0.03)):
            raise CadError(NATIVE_ERROR, f"NX plate geometry differs from the specification: {report}")
        unmatched = report["holes"].copy()
        for group, center, diameter in holes:
            candidates = [h for h in unmatched if h["name"] == group and _same(h["center_mm"], center)
                          and _same(h["depth_bounds_mm"], expected_bounds[-2:])
                          and math.isclose(h["diameter_mm"], diameter, rel_tol=0, abs_tol=0.002)]
            if len(candidates) != 1:
                raise CadError(NATIVE_ERROR, f"NX did not produce the full-depth {group} hole at {center} with diameter {diameter:g} mm")
            unmatched.remove(candidates[0])
        if unmatched:
            raise CadError(NATIVE_ERROR, f"NX returned unexpected holes: {unmatched}")
        return report

    @classmethod
    def _verify_native_shaft(cls, result, geometry=None):
        return check_shaft(result, geometry if geometry is not None else cls._geometry(result),
                           shaft_parameters(result), shaft_bore_parameter(result))

    def build_part(self, spec, resolved, out_dir):
        p = resolved
        if p.base_type == "shaft":
            request = compile_shaft(p, self.version)
            path = _destination(out_dir, spec.name)
            with TemporaryDirectory(prefix=".cadmcp-nx-", dir=out_dir) as directory:
                staged = Path(directory) / path.name
                request.set("output", str(staged.resolve()))
                result = self._run(request)
                bore = p.shaft_bores[0]["d"] if p.shaft_bores else None
                report = check_shaft(result, self._geometry(result), p.shaft_steps, bore)
                self._publish(staged, path)
            return BuildResult(path, _regen(), report)
        if (p.base_type != "extrude" or not p.profile or p.profile.shape != "rect" or p.profile.data.get("corner_radius")
                or p.gear or p.pockets or p.bosses or p.finishes or p.casting
                or any(not h.plain_through_hole or h.face not in {"top", "bottom"} or h.at is not None for h in p.holes)):
            raise CadError(CAPABILITY_UNSUPPORTED, "NX supports rectangular extrusions with plain top or bottom through holes")
        b = p.bbox
        request = ET.Element("build", {"version": self.version, "part_no": p.part_no, "title": p.title,
                                       "material": p.material or "", "min_x": str(b.xmin), "min_y": str(b.ymin),
                                       "min_z": str(b.zmin), "max_z": str(b.zmax), "length": str(b.xmax - b.xmin),
                                       "width": str(b.ymax - b.ymin), "thickness": str(b.zmax - b.zmin)})
        holes, used = [], set()
        for index, group in enumerate(p.holes, 1):
            name = DIAMETER_PREFIX + (re.sub(r"[^A-Za-z0-9_]+", "_", group.name).strip("_") or f"Hole{index}")
            if name.casefold() in used:
                raise CadError(SPEC_INVALID, f"NX hole group parameter {name} is ambiguous")
            used.add(name.casefold())
            feature = ET.SubElement(request, "group", name=group.name, parameter=name, diameter=str(group.drill), side=group.face)
            for hole in group.instances:
                x, y, _ = hole.xyz
                ET.SubElement(feature, "center", x=str(x), y=str(y))
                holes.append((group.name, (x, y), group.drill))
        path = _destination(out_dir, spec.name)
        with TemporaryDirectory(prefix=".cadmcp-nx-", dir=out_dir) as directory:
            staged = Path(directory) / path.name
            request.set("output", str(staged.resolve()))
            result = self._run(request)
            report = self._check_plate(result, (b.xmin, b.xmax, b.ymin, b.ymax, b.zmin, b.zmax), p.volume_mm3, holes)
            self._publish(staged, path)
        return BuildResult(path, _regen(), report)

    def build_assembly(self, spec, resolved, out_dir, component_files):
        path = _destination(out_dir, spec.name)
        request, files, transforms, constraints = compile_assembly(spec, resolved, path.parent, component_files, self.version)
        with TemporaryDirectory(prefix=".cadmcp-nx-", dir=path.parent) as directory:
            staged = Path(directory) / path.name
            request.set("output", str(staged))
            result = self._run(request)
            measured = check_assembly(result, files, transforms, constraints)
            self._publish(staged, path)
        return BuildResult(path, _regen(), measured)

    def build_drawing(self, plan, model_file, out_dir, model):
        path, source = _destination(out_dir, plan.name), model_file.resolve()
        if source.parent != path.parent or source == path or not source.is_file():
            raise CadError(SPEC_INVALID, "NX drawings require a distinct native model in the same package directory")
        request, expected, views, revisions = compile_drawing(plan, model, source, self.version)
        with TemporaryDirectory(prefix=".cadmcp-nx-drawing-", dir=path.parent) as directory:
            staged = Path(directory) / path.name
            request.set("output", str(staged))
            result = self._run(request)
            report = check_drawing(result, source, expected, views, revisions, request)
            self._publish(staged, path)
        return self._drawing_result(path, report)

    def revise_plate_drawing(self, drawing, plan, model_file, out_dir, model):
        path, source = drawing.resolve(), model_file.resolve()
        if path != _destination(out_dir, plan.name) or source.parent != path.parent or source == path:
            raise CadError(SPEC_INVALID, "NX plate revision requires the registered drawing and model in the same package")
        original, model_digest = _digest(path), _digest(source)
        with TemporaryDirectory(prefix=".cadmcp-nx-plate-drawing-", dir=path.parent) as directory:
            staged, master = (Path(directory) / file.name for file in (path, source))
            shutil.copyfile(path, staged)
            shutil.copyfile(source, master)
            if _digest(staged) != original or _digest(master) != model_digest:
                raise CadError(NATIVE_ERROR, "NX source changed while staging the plate drawing revision")
            before = self._read(staged)
            request, planned = compile_plate_drawing_revision(staged, before, plan, model, master, self.version)
            check_plate_drawing_revision(before, self._run(request), planned)
            report = check_plate_drawing_revision(before, self._read(staged), planned)
            if _digest(path) != original or _digest(source) != model_digest or _digest(master) != model_digest:
                raise CadError(NATIVE_ERROR, "NX source changed during plate drawing revision")
            self._publish(staged, path)
        return self._drawing_result(path, report)

    def plate_drawing_views(self, drawing):
        report = self._read(drawing)
        views = [row.get("kind", "") for row in report.findall("view")]
        if not views or "" in views or len(views) != len(set(views)):
            raise CadError(CAPABILITY_UNSUPPORTED, "NX plate revision needs identifiable original drawing views")
        return views

    @staticmethod
    def _drawing_result(path, report):
        rendered = {"dim_refs": [item["name"] for item in report["dimensions"]], "revision_rows": report["revision_rows"],
                    "bom_rows": [(row["item"], row["part_no"], row["qty"]) for row in report["parts_list"]],
                    "balloon_items": [row["item"] for row in report["balloons"]]}
        return BuildResult(path, _regen(), extra={"rendered": rendered})

    @staticmethod
    def _publish(staged, destination):
        if not staged.is_file() or staged.stat().st_size == 0:
            raise CadError(NATIVE_ERROR, f"NX did not save {destination.name}")
        staged.replace(destination)

    @staticmethod
    def _inspection(result):
        if result.get("kind") == "drawing":
            return {"name": result.attrib["name"], **read_drawing(result), "features": [], "variables": [], "equations": [],
                    "references": sorted({c.attrib["source"] for c in result.findall("component")})}
        if result.get("kind") == "assembly":
            return {"name": result.attrib["name"], **read_assembly(result), "features": [], "dimensions": [],
                    "variables": [], "equations": [], "properties": [],
                    "references": sorted({c.attrib["source"] for c in result.findall("component")})}
        variables = [{"name": v.attrib["name"], "value": float(v.attrib["value"]), "unit": "mm", "driven": False}
                     for v in result.findall("variable")]
        if result.get("generated_by") and result.get("profile") != "shaft":
            variables.extend({"name": name, "value": value, "unit": "mm", "driven": False, "kind": "signed"}
                             for hole in result.findall("hole") for name, value in zip(_position_names(hole), _numbers(hole, "center")))
        return {"kind": "part", "name": result.attrib["name"],
                "features": [{"name": f.attrib["name"], "type": f.attrib["type"], "parents": [],
                              "suppressed": f.get("suppressed") == "true"} for f in result.findall("feature")],
                "variables": variables, "equations": [], "dimensions": [], "properties": [], "references": []}

    def _read(self, path, op="read"):
        if not path.is_file() or path.suffix.lower() != ".prt":
            raise CadError(DOC_NOT_FOUND, f"NX part not found: {path}")
        return self._run(ET.Element(op, {"source": str(path.resolve())}))

    def inspect(self, path):
        return self._inspection(self._read(path))

    def open(self, path, readonly):
        return self.inspect(path)

    def read_native(self, path):
        result = self._read(path)
        read = {"assembly": read_assembly, "drawing": read_drawing}.get(result.get("kind"), self._geometry)
        geometry = read(result)
        if result.get("profile") == "shaft":
            self._verify_native_shaft(result, geometry)
        return {**geometry, "name": result.attrib["name"], "file": str(path.resolve()),
                "references": sorted({c.attrib["source"] for c in result.findall("component")}), "unresolved_references": []}

    def references(self, path):
        if path.suffix.lower() != ".prt":
            return None
        return self._reported_references(self._read(path, "identify"))

    @staticmethod
    def _reported_references(result):
        if result.get("kind") in {"assembly", "drawing"}:
            return sorted({c.attrib["source"] for c in result.findall("component")})
        return None

    def prepare_release(self, staged, work, destination, source_paths):
        package = work.resolve()
        manifest = {}
        for path in self.native_documents(staged, ("assembly", "part", "drawing")):
            rel = path.relative_to(staged)
            working = self.references(work / rel)
            native = self._read(path, "identify")
            actual = self._reported_references(native)
            if working is None and actual is None:
                if native.get("profile") == "shaft":
                    self.read_native(path)
                continue
            if working is None or actual is None:
                raise CadError(NATIVE_ERROR, f"NX release document kind differs for {rel}")
            refs = {Path(ref).resolve() for ref in working}
            if any(ref.parent != package for ref in refs):
                raise CadError(NATIVE_ERROR, f"NX working references for {rel} leave the package")
            internal = {ref.relative_to(package) for ref in refs}
            if {Path(ref).resolve() for ref in actual} != {(staged / item).resolve() for item in internal}:
                raise CadError(NATIVE_ERROR, f"NX release references do not match {rel}: {actual}")
            if native.get("kind") == "drawing":
                self._verify_drawing_annotations(self._read(path), f"NX release drawing {rel}")
            manifest[rel.as_posix()] = {"rewritten": 0, "internal": sorted(item.as_posix() for item in internal), "external": []}
        return manifest

    def stamp_release_drawing(self, path, plan, references):
        before = self._read(path)
        self._verify_drawing_annotations(before, f"NX release drawing {path.name}")
        request = compile_release_stamp(plan, path.resolve(), before)
        for result in (self._run(request), self._read(path)):
            self._verify_drawing_annotations(result, f"NX release drawing {path.name}")
            if {Path(ref).resolve() for ref in self._reported_references(result) or ()} != references:
                raise CadError(NATIVE_ERROR, f"NX stamped drawing {path.name} has incorrect native file references")
            verify_release_stamp(before, result, request)
        if (pdf := path.with_suffix(".pdf")).is_file():
            self.export(path, "pdf", pdf)

    def measure_interference(self, path):
        return {"interferences": read_interference(self._read(path, "interference"))}

    def apply_edits(self, path, edits):
        if any(edit.op != "set_variable" for edit in edits):
            raise CadError(CAPABILITY_UNSUPPORTED, "NX editing supports dimension variables of generated plates and shafts")
        try:
            if any(not math.isfinite(edit.value) for edit in edits):
                raise CadError(SPEC_INVALID, "NX edit values must be finite")
            original = _digest(path)
            before = self._read(path)
            variables = {v["name"]: v for v in self._inspection(before)["variables"]}
            updates = {edit.name: edit.value for edit in edits}
            if not updates.keys() <= variables.keys() or before.get("generated_by") != self.version:
                raise CadError(CAPABILITY_UNSUPPORTED, "NX editing requires a generated part in its authoring release with editable variables")
            if any(value <= 0 and variables[name].get("kind") != "signed" for name, value in updates.items()):
                raise CadError(SPEC_INVALID, "NX dimension variables must be positive")
            report = self._geometry(before)
            positions = {}
            is_shaft = before.get("profile") == "shaft"
            if is_shaft:
                self._verify_native_shaft(before, report)
                steps = shaft_parameters(before, updates)
                bore = shaft_bore_parameter(before, updates)
                validate_bore_wall(steps, bore)
            else:
                bounds = report["bbox_bounds_mm"]
                if THICKNESS in updates:
                    bounds[-1] = bounds[-2] + updates[THICKNESS]
                holes = []
                for node, hole in zip(before.findall("hole"), report["holes"]):
                    original_center = hole["center_mm"]
                    names = _position_names(node)
                    center = tuple(updates.get(name, value) for name, value in zip(names, original_center)) if names else original_center
                    holes.append((hole["name"], center, updates.get(node.attrib["parameter"], hole["diameter_mm"])))
                    if names:
                        positions[node.attrib["id"]] = (node.attrib["feature"], center, any(name in updates for name in names))
                if conflict := rectangular_through_hole_conflict(bounds, holes):
                    raise CadError(SPEC_INVALID, conflict)
                length, width = report["bbox_mm"][:2]
                volume = (length * width - sum(math.pi * (d / 2)**2 for _, _, d in holes)) * (bounds[-1] - bounds[-2])
            with TemporaryDirectory(prefix=".cadmcp-nx-edit-", dir=path.parent) as directory:
                staged = Path(directory) / path.name
                shutil.copyfile(path, staged)
                request = ET.Element("edit", source=str(staged.resolve()), version=self.version)
                for name, value in updates.items():
                    if variables[name].get("kind") != "signed":
                        ET.SubElement(request, "variable", name=name, value=str(value))
                for identity, (feature, center, changed) in positions.items():
                    if changed:
                        ET.SubElement(request, "hole_position", id=identity, feature=feature, x=str(center[0]), y=str(center[1]))
                edited = self._run(request)
                if is_shaft:
                    check_shaft(edited, self._geometry(edited), steps, bore)
                else:
                    results = (edited, self._read(staged)) if request.find("hole_position") is not None else (edited,)
                    for result in results:
                        self._check_plate(result, bounds, volume, holes)
                        actual = {h.attrib["id"]: h for h in result.findall("hole") if _position_names(h)}
                        if positions.keys() != actual.keys() or any(
                            actual[key].get("feature") != feature or not _same(_numbers(actual[key], "center"), center)
                            for key, (feature, center, _) in positions.items()
                        ):
                            raise CadError(NATIVE_ERROR, "NX edit did not preserve the original native hole features and their positions")
                    edited = results[-1]
                if _digest(path) != original:
                    raise CadError(NATIVE_ERROR, f"NX source changed during the edit: {path}")
                self._publish(staged, path)
            return {"regen": _regen(), "after": self._inspection(edited), "native_file": str(path.resolve())}
        except (OSError, CadError) as exc:
            return {"regen": _regen(str(exc)), "after": None}

    def regenerate(self, path):
        try:
            result = self._read(path, "regenerate")
            if result.get("kind") == "drawing":
                self._verify_drawing_annotations(result, f"NX drawing {path.name}")
            elif result.get("profile") == "shaft":
                self._verify_native_shaft(result)
        except CadError as exc:
            return _regen(exc.message)
        return _regen()

    def refresh(self, path, preload=None):
        try:
            original = _digest(path)
            prior = self._read(path)
            kind = prior.get("kind")
            if kind not in {"assembly", "drawing"}:
                raise CadError(CAPABILITY_UNSUPPORTED, f"NX refresh requires a drawing or assembly: {path}")
            by_name = {Path(row.attrib["source"]).name.casefold(): Path(row.attrib["source"]).resolve()
                       for row in prior.findall("component")}
            if any(by_name[p.name.casefold()] != p.resolve() for p in preload or () if p.name.casefold() in by_name):
                raise CadError(NATIVE_ERROR, f"NX resolved the wrong component while updating {path}")
            with TemporaryDirectory(prefix=".cadmcp-nx-refresh-", dir=path.parent) as directory:
                staged = Path(directory) / path.name
                request = ET.Element("refresh", source=str(path.resolve()), output=str(staged))
                if kind == "drawing":
                    add_fit_refresh(request, prior)
                result = self._run(request)
                if kind == "drawing":
                    self._check_drawing_refresh(prior, result)
                else:
                    before = read_assembly(prior)
                    files = {c["instance"]: Path(c["file"]).resolve() for c in before["components"]}
                    transforms = {c["instance"]: c["transform"] for c in before["components"]}
                    constraints = {(c["type"], tuple(c["components"])) for c in before["constraints"]}
                    check_assembly(result, files, transforms, constraints)
                if _digest(path) != original:
                    raise CadError(NATIVE_ERROR, f"NX source changed during refresh of {path}")
                self._publish(staged, path)
        except (CadError, OSError) as exc:
            return {"status": "errors", "errors": [str(exc)], "dangling": 0, "exports": []}
        return {"status": "ok", "dangling": 0, "exports": [], "native_file": str(path.resolve())}

    @staticmethod
    def _check_drawing_refresh(previous, result):
        before, after = read_drawing(previous), read_drawing(result)
        refs = lambda root: [Path(row.attrib["source"]).resolve() for row in root.findall("component")]
        tags = lambda drawing: sorted((d["name"], d["view"], d["kind"], d.get("id", ""), d.get("prefix", ""), d.get("suffix", ""))
                                      for d in drawing["dimensions"])
        items = lambda drawing: sorted((row["item"], row["part_no"]) for row in drawing["parts_list"])
        axes = lambda drawing: sorted((line["name"], line["view"]) for line in drawing["centerlines"])
        if (result.get("kind") != "drawing" or refs(previous) != refs(result) or len(refs(result)) != 1
                or previous.get("shaft_fits", "") != result.get("shaft_fits", "")
                or previous.get("shaft_breaks", "") != result.get("shaft_breaks", "")
                or sorted(before["views"]) != sorted(after["views"]) or before["notes"] != after["notes"]
                or items(before) != items(after) or before["balloons"] != after["balloons"] or axes(before) != axes(after)
                or tags(before) != tags(after) or after["dangling"] or any(not d["nominal"] for d in after["dimensions"])):
            raise CadError(NATIVE_ERROR, "NX drawing refresh changed the source or lost associative annotations")

    @staticmethod
    def _verify_drawing_annotations(result, source):
        drawing = read_drawing(result)
        if (result.get("kind") != "drawing" or not drawing["views"] or drawing["dangling"]
                or any(not d["nominal"] for d in drawing["dimensions"])):
            raise CadError(NATIVE_ERROR, f"{source} lost its drawing views or valid associative annotations")

    def export(self, path, fmt, out):
        signatures = {"step": b"ISO-10303-21;", "pdf": b"%PDF-"}
        if fmt not in signatures:
            raise CadError(CAPABILITY_UNSUPPORTED, f"NX {fmt} export is unavailable")
        with TemporaryDirectory(prefix=".cadmcp-nx-export-", dir=out.parent) as directory:
            staged = Path(directory) / out.name
            operation = ET.Element(fmt, source=str(path.resolve()), output=str(staged.resolve()))
            if fmt == "step" and self.step_settings:
                operation.set("settings", str(self.step_settings))
            result = self._run(operation)
            if fmt == "pdf":
                self._verify_drawing_annotations(result, "NX PDF source")
            elif result.get("profile") == "shaft":
                self._verify_native_shaft(result)
            if not staged.is_file():
                raise CadError(NATIVE_ERROR, f"NX did not produce a {fmt} file")
            with staged.open("rb") as exported:
                if exported.read(len(signatures[fmt])) != signatures[fmt]:
                    raise CadError(NATIVE_ERROR, f"NX did not return {fmt} data")
            self._publish(staged, out)
        return out

    def export_published(self, path, fmt, out, release, references):
        for owner, expected in references.items():
            actual = {Path(ref).resolve() for ref in self.references(owner) or ()}
            if actual != expected:
                raise CadError(NATIVE_ERROR, f"NX archive references do not match {owner}: {actual}")
        return self.export(path, fmt, out)
