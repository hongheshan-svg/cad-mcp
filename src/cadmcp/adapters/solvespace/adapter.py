"""Run SolveSpace's native sketch solver and geometry exporter in a temporary workspace."""
from __future__ import annotations

import math
import re
import shutil
import struct
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

from ... import render_svg
from ...errors import (CAD_CRASHED, CAD_TIMEOUT, CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND, REGEN_FAILED,
                       SPEC_INVALID, TARGET_UNAVAILABLE, CadError)
from ..base import CAPABILITIES, BuildResult, CadAdapter
from .native import HEADER, Group, NativePart, compile_part

_TRIANGLE = struct.Struct("<12fH")
_CHORD_TOLERANCE_MM = "0.002"


def _mesh_properties(path: Path):
    data = path.read_bytes()
    if len(data) < 84 or (len(data) - 84) != _TRIANGLE.size * struct.unpack_from("<I", data, 80)[0]:
        raise ValueError("Expected a binary SolveSpace STL mesh")
    vertices = set()
    edges, orientation = Counter(), Counter()
    volumes = []
    for triangle in _TRIANGLE.iter_unpack(memoryview(data)[84:]):
        points = (triangle[3:6], triangle[6:9], triangle[9:12])
        if any(not math.isfinite(x) for point in points for x in point) or len(set(points)) != 3:
            raise ValueError("SolveSpace returned an invalid mesh triangle")
        vertices.update(points)
        # The planar cap and cylindrical wall can serialize the same seam with different floating-point noise.
        topology = [tuple(round(coordinate, 6) for coordinate in point) for point in points]
        if len(set(topology)) != 3:
            raise ValueError("SolveSpace returned a degenerate mesh triangle")
        for first, second in zip(topology, (*topology[1:], topology[0])):
            key = tuple(sorted((first, second)))
            edges[key] += 1
            orientation[key] += 1 if key[0] == first else -1
        (ax, ay, az), (bx, by, bz), (cx, cy, cz) = points
        volumes.append((ax * (by * cz - bz * cy) + ay * (bz * cx - bx * cz) + az * (bx * cy - by * cx)) / 6)
    if not vertices or any(n != 2 or orientation[key] for key, n in edges.items()):
        raise ValueError("The SolveSpace solid mesh is not closed and consistently oriented")
    volume = abs(math.fsum(volumes))
    bbox = [bound for axis in zip(*vertices) for bound in (min(axis), max(axis))]
    return bbox, volume


def _check_values(expected, actual):
    if len(expected) != len(actual) or any(not math.isclose(a, b, rel_tol=1e-7, abs_tol=1e-6)
                                            for a, b in zip(expected, actual)):
        raise ValueError(f"Native SolveSpace geometry differs from the spec: {actual} vs {expected}")


def _verify_spec(model, geometry):
    box = model.bbox
    _check_values([box.xmin, box.xmax, box.ymin, box.ymax, box.zmin, box.zmax], geometry["bounds"])
    if model.profile.shape == "circle":
        if geometry["outer_circle"] is None:
            raise ValueError("Expected the native circular outer profile")
        _check_values((*model.profile.data["center"], model.profile.data["diameter"] / 2), geometry["outer_circle"])
    elif geometry["outer_circle"] is not None:
        raise ValueError("Expected the native rectangular outer profile")
    holes = sorted((p.xyz[0], p.xyz[1], h.drill / 2) for h in model.holes for p in h.instances)
    actual_holes = sorted(geometry["holes"])
    if len(holes) != len(actual_holes):
        raise ValueError("Native SolveSpace hole count differs from the spec")
    for hole, actual in zip(holes, actual_holes):
        _check_values(hole, actual)


def _regen(errors=()):
    return {"status": "errors" if errors else "ok", "errors": list(errors), "warnings": []}


def _destination(directory: Path, name: str, suffix: str):
    if not name or name in {".", ".."} or any(c in name for c in '/\\:\x00'):
        raise CadError(SPEC_INVALID, f"Invalid SolveSpace document name {name!r}")
    return directory / f"{name}{suffix}"


class SolveSpaceAdapter(CadAdapter):
    cad = "solvespace"
    ext = {"part": ".slvs", "assembly": ".slvs", "drawing": ".svg"}
    supports_broken_view = False

    def __init__(self, version: str, cli: str = "solvespace-cli", timeout: float = 45):
        executable = shutil.which(str(Path(cli).expanduser()))
        if not executable:
            raise CadError(TARGET_UNAVAILABLE, f"SolveSpace CLI not found: {cli!r}",
                           hint="配置 workers[].cli 为 solvespace-cli 程序路径")
        self.cli = str(Path(executable).resolve())
        self.timeout = timeout
        try:
            probe = self._run("version", accepts_status_one=True)
        except CadError as exc:
            raise CadError(TARGET_UNAVAILABLE, f"SolveSpace version probe failed: {exc.message}") from exc
        match = re.search(r"^SolveSpace version ((\d+\.\d+)\S*)", probe, re.MULTILINE)
        if match is None or match[2] != version:
            raise CadError(TARGET_UNAVAILABLE, f"SolveSpace target requires {version}, CLI reports {probe.strip()!r}")
        self.version, self.revision = match[2], match[1]

    def _run(self, *args, cwd=None, accepts_status_one=False) -> str:
        try:
            proc = subprocess.run([self.cli, *args], cwd=cwd, capture_output=True, encoding="utf-8",
                                  errors="replace", timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise CadError(CAD_TIMEOUT, f"SolveSpace {args[0]} timed out after {self.timeout}s") from exc
        except OSError as exc:
            raise CadError(TARGET_UNAVAILABLE, f"Could not run SolveSpace: {exc}") from exc
        output = proc.stdout + proc.stderr
        if proc.returncode not in ({0, 1} if accepts_status_one else {0}):
            code = CAD_CRASHED if proc.returncode < 0 else REGEN_FAILED
            raise CadError(code, f"SolveSpace {args[0]} failed ({proc.returncode}): {output.strip()[-1200:]}")
        return output

    def info(self):
        return {"cad": self.cad, "version": self.version, "adapter": self.cad, "revision": self.revision}

    def capabilities(self):
        return {**dict.fromkeys(CAPABILITIES, "none"), **dict.fromkeys(("build_part.extrude", "build_drawing", "open_existing",
                "set_parameters_existing", "mass_properties", "export.step", "export.pdf", "export.dxf", "export.svg"), "partial")}

    def file_version(self, path: Path) -> tuple[str, None] | None:
        if path.suffix.lower() == ".slvs":
            try:
                with path.open("rb") as handle:
                    if handle.readline(len(HEADER) + 2).rstrip(b"\r\n") == HEADER:
                        return self.cad, None  # SolveSpaceREVa is a file-format identifier, not an application version.
            except OSError:
                pass
        return None

    def _solve(self, data: bytes, directory: Path):
        source = directory / "part.slvs"
        try:
            initial = NativePart(data)
            source.write_bytes(data)
            self._run("regenerate", "--chord-tol", _CHORD_TOLERANCE_MM, source.name, cwd=directory)
            solved = NativePart(source.read_bytes())
            if [c["h.v"] for c in solved.constraints] != [c["h.v"] for c in initial.constraints]:
                raise ValueError("SolveSpace removed constraints during regeneration")
            solved.verify_constraints()
            geom = solved.profile()
            self._run("export-mesh", "--chord-tol", _CHORD_TOLERANCE_MM, "--output", "check.stl", source.name, cwd=directory)
            bbox, mesh_volume = _mesh_properties(directory / "check.stl")
            if any(not math.isclose(a, b, rel_tol=1e-7, abs_tol=0.003) for a, b in zip(bbox, geom["bounds"])):
                raise ValueError("SolveSpace's solid bounding box disagrees with the solved sketch")
            if mesh_volume <= 0 or not math.isclose(mesh_volume, geom["volume_mm3"], abs_tol=0.01, rel_tol=0.003):
                raise ValueError("SolveSpace's solid volume disagrees with the solved sketch")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise CadError(REGEN_FAILED, f"SolveSpace: {exc}") from exc
        return source, solved, geom, mesh_volume

    @staticmethod
    def _measure(geom, mesh_volume):
        bounds = geom["bounds"]
        return {"source": "solvespace", "bbox_mm": [bounds[i + 1] - bounds[i] for i in (0, 2, 4)],
                "bbox_bounds_mm": list(bounds), "volume_mm3": geom["volume_mm3"], "mesh_volume_mm3": mesh_volume,
                "through_hole_count": len(geom["holes"])}

    @staticmethod
    def _describe(path, solved, geom, mesh_volume):
        measured = SolveSpaceAdapter._measure(geom, mesh_volume)
        return {"path": str(path), "kind": "part", "name": path.stem, "dimensions": solved.dimensions,
                "bbox_mm": measured["bbox_mm"], "measured": measured, "regen": _regen(),
                "holes": [{"center_mm": [x, y], "diameter_mm": 2 * radius} for x, y, radius in geom["holes"]],
                "features": [{"name": group.get("name", ""), "type": Group(int(group["type"])).name.lower(),
                              "suppressed": group.get("suppress") == "1"} for group in solved.groups[1:]]}

    def _input(self, path: Path) -> bytes:
        if not self.file_version(path):
            raise CadError(DOC_NOT_FOUND, f"{path} is not a SolveSpace native file")
        return path.read_bytes()

    def build_part(self, spec, resolved, out_dir: Path):
        path = _destination(out_dir, spec.name, self.ext["part"])
        with tempfile.TemporaryDirectory(prefix=".solvespace-", dir=out_dir) as temp:
            source, _, geom, mesh_volume = self._solve(compile_part(resolved), Path(temp))
            try:
                _verify_spec(resolved, geom)
            except ValueError as exc:
                raise CadError(REGEN_FAILED, str(exc)) from exc
            source.replace(path)
        measured = self._measure(geom, mesh_volume)
        measured["mass_kg"] = measured["volume_mm3"] * resolved.density * 1e-9
        return BuildResult(path, _regen(), measured)

    def build_assembly(self, spec, resolved, out_dir: Path, component_files):
        raise CadError(CAPABILITY_UNSUPPORTED, "SolveSpace assembly compilation is not available")

    def build_drawing(self, plan, model_file: Path, out_dir: Path, model):
        if plan.model_kind != "part":
            raise CadError(CAPABILITY_UNSUPPORTED, "SolveSpace engineering sheets currently require a standalone part")
        path = _destination(out_dir, plan.name or f"{plan.model}_DRW", self.ext["drawing"])
        with tempfile.TemporaryDirectory(prefix=".solvespace-drawing-", dir=out_dir) as temp:
            stage = Path(temp)
            _, _, geom, _ = self._solve(self._input(model_file), stage)
            try:
                _verify_spec(model, geom)
            except ValueError as exc:
                raise CadError(REGEN_FAILED, f"SolveSpace drawing geometry: {exc}") from exc
            svg, rendered = render_svg.render(plan, model)
            output = stage / path.name
            output.write_text(svg, encoding="utf-8")
            output.replace(path)
        return BuildResult(path, _regen(), extra={"rendered": rendered, "preview_svg": str(path)})

    def open(self, path: Path, readonly: bool):
        if not readonly:
            raise CadError(CAPABILITY_UNSUPPORTED, "Use the SolveSpace dimension edit operation on a workspace copy")
        return self.inspect(path)

    def inspect(self, path: Path):
        with tempfile.TemporaryDirectory(prefix="cadmcp-solvespace-") as temp:
            _, solved, geom, mesh_volume = self._solve(self._input(path), Path(temp))
            return self._describe(path, solved, geom, mesh_volume)

    def regenerate(self, path: Path):
        return self.inspect(path)["regen"]

    def apply_edits(self, path: Path, edits):
        if any(e.op != "set_dimension" for e in edits):
            raise CadError(CAPABILITY_UNSUPPORTED, "SolveSpace workspace editing supports driving dimensions")
        data = self._input(path)
        try:
            adjusted = NativePart(data).edit_dimensions({e.name: e.value for e in edits})
            with tempfile.TemporaryDirectory(prefix=".solvespace-", dir=path.parent) as temp:
                source, solved, geom, mesh_volume = self._solve(adjusted, Path(temp))
                after = self._describe(path, solved, geom, mesh_volume)
                source.replace(path)
        except CadError as exc:
            if exc.code != REGEN_FAILED:
                raise
            return {"regen": _regen((exc.message,))}
        except (KeyError, ValueError) as exc:
            return {"regen": _regen((str(exc),))}
        return {"regen": _regen(), "after": after}

    def export(self, path: Path, fmt: str, out: Path):
        fmt = fmt.lower()
        if path.suffix.lower() == ".svg":
            if fmt != "svg":
                raise CadError(CAPABILITY_UNSUPPORTED, "The SolveSpace multi-view engineering sheet is an SVG")
            out.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".solvespace-export-", dir=out.parent) as temp:
                stage = Path(temp) / "drawing.svg"
                shutil.copyfile(path, stage)
                stage.replace(out)
            return out
        if fmt not in {"step", "pdf", "dxf", "svg"}:
            raise CadError(CAPABILITY_UNSUPPORTED, f"SolveSpace export of {fmt!r} is not supported")
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".solvespace-export-", dir=out.parent) as temp:
            directory = Path(temp)
            source, _, _, _ = self._solve(self._input(path), directory)
            output = directory / f"output.{fmt}"
            command = ("export-surfaces",) if fmt == "step" else ("export-view", "--view", "front", "--chord-tol", _CHORD_TOLERANCE_MM)
            self._run(*command, "--output", output.name, source.name, cwd=directory)
            if not output.is_file() or output.stat().st_size == 0:
                raise CadError(REGEN_FAILED, f"SolveSpace did not export {fmt}")
            if fmt == "step" and b"MANIFOLD_SOLID_BREP" not in output.read_bytes():
                raise CadError(REGEN_FAILED, "SolveSpace STEP export did not contain a closed solid")
            output.replace(out)
        return out
