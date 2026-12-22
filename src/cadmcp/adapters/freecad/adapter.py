"""Run the FreeCAD Python API in an isolated process with its own Python ABI."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from xml.etree.ElementTree import ParseError, XMLPullParser, parse

from ...errors import (CAD_CRASHED, CAD_TIMEOUT, CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND,
                       POLICY_DENIED, REGEN_FAILED, SPEC_INVALID, TARGET_UNAVAILABLE, CadError)
from ..base import CAPABILITIES, BuildResult, CadAdapter
from .compile import compile_assembly, compile_part
from .drawing import compile_assembly_drawing, compile_drawing


class FreeCADAdapter(CadAdapter):
    cad = "freecad"
    ext = dict.fromkeys(("part", "assembly", "drawing"), ".FCStd")
    supports_broken_view = False

    def __init__(self, version: str, python: str = "", module_path: str = "", timeout: float = 60, gui: str = ""):
        executable = shutil.which(os.path.expanduser(python))
        if not executable:
            raise CadError(TARGET_UNAVAILABLE, f"FreeCAD Python executable not found: {python!r}",
                           hint="配置 workers[].python 为可以加载 FreeCAD 模块的 Python")
        self.python = os.path.abspath(executable)
        self.gui = shutil.which(os.path.expanduser(gui))
        self.timeout = timeout
        self.env = os.environ.copy()
        self.env.pop("PYTHONHOME", None)
        self.env.pop("PYTHONPATH", None)
        if module_path:
            self.env["PYTHONPATH"] = str(Path(module_path).expanduser().resolve())
        try:
            probe = self._run("probe")
        except CadError as exc:
            raise CadError(TARGET_UNAVAILABLE, f"FreeCAD probe failed: {exc.message}",
                           hint="检查 Python 与 FreeCAD 的版本、架构和 module_path 配置") from exc
        self.version = probe["version"]
        self.revision = probe["revision"]
        self.assembly_available = probe["assembly"]
        if self.version != version:
            raise CadError(TARGET_UNAVAILABLE, f"FreeCAD target requests {version}, found {self.revision}")

    def _run(self, op: str, **payload) -> dict:
        with tempfile.TemporaryDirectory(prefix="cadmcp-freecad-") as temp:
            request, response = (Path(temp) / name for name in ("request.json", "response.json"))
            request.write_text(json.dumps({"op": op, **payload}, ensure_ascii=False), encoding="utf-8")
            command = [self.python, str(Path(__file__).with_name("worker.py")), str(request), str(response)]
            try:
                proc = subprocess.run(command, env=self.env, cwd=temp, capture_output=True,
                                      encoding="utf-8", errors="replace", timeout=self.timeout, check=False)
            except subprocess.TimeoutExpired as exc:
                raise CadError(CAD_TIMEOUT, f"FreeCAD {op} timed out after {self.timeout}s") from exc
            except OSError as exc:
                raise CadError(TARGET_UNAVAILABLE, f"Could not run FreeCAD Python: {exc}") from exc
            if proc.returncode or not response.is_file():
                details = (proc.stderr.strip() or proc.stdout.strip())[-2000:]
                raise CadError(CAD_CRASHED, f"FreeCAD {op} exited ({proc.returncode}): {details}")
            try:
                result = json.loads(response.read_text(encoding="utf-8"))
            except (ValueError, OSError) as exc:
                raise CadError(CAD_CRASHED, f"Invalid response from FreeCAD {op}: {exc}") from exc
            if "error" in result:
                raise CadError(REGEN_FAILED, f"FreeCAD {op}: {result['error']}")
            return result

    def info(self) -> dict:
        return {"cad": self.cad, "version": self.version, "adapter": "freecad", "revision": self.revision}

    def inspect_step(self, path: Path, reference: list[dict] | dict) -> dict:
        path = path.resolve()
        if path.suffix.casefold() not in {".step", ".stp"} or not path.is_file():
            raise CadError(DOC_NOT_FOUND, f"STEP file not found: {path}")
        return self._run("inspect_step", path=str(path), reference=reference)

    def capabilities(self) -> dict[str, str]:
        return {**dict.fromkeys(CAPABILITIES, "none"), "build_part.extrude": "partial", "build_part.material_density": "partial",
                "build_drawing": "partial", "open_existing": "partial",
                "mass_properties": "partial", "export.step": "partial",
                "build_assembly": "partial" if self.assembly_available else "none",
                "interference.exact": "partial" if self.assembly_available else "none",
                "export.pdf": "partial" if self.gui else "none", "export.svg": "partial" if self.gui else "none"}

    def has_library_item(self, code: str) -> bool:
        return False

    def file_version(self, path: Path) -> tuple[str, str] | None:
        if path.suffix.lower() != ".fcstd":
            return None
        try:
            with zipfile.ZipFile(path) as archive, archive.open("Document.xml") as doc:
                parser = XMLPullParser(events=("start",))
                parser.feed(doc.read(4096))
                event = next(parser.read_events(), None)
                if event is not None and event[1].tag == "Document":
                    version = re.match(r"\d+\.\d+", event[1].get("ProgramVersion", ""))
                    if version:
                        return self.cad, version[0]
        except (OSError, KeyError, ValueError, ParseError, zipfile.BadZipFile):
            return None
        return None

    @staticmethod
    def _archive_info(path: Path) -> tuple[bool, list[str]]:
        try:
            with zipfile.ZipFile(path) as archive, archive.open("Document.xml") as xml:
                root = parse(xml).getroot()
        except (OSError, KeyError, ValueError, ParseError, zipfile.BadZipFile) as exc:
            raise CadError(DOC_NOT_FOUND, f"cannot read FreeCAD document {path.name}: {exc}") from exc
        assembly = any(obj.get("name") == "CADMCP_Assembly" and obj.get("type") == "Assembly::AssemblyObject"
                       for obj in root.findall("./Objects/Object"))
        references = sorted({link.get("file") for link in root.iter("XLink") if link.get("file")})
        return assembly, references

    def references(self, path: Path) -> list[str] | None:
        if path.suffix.lower() != ".fcstd":
            return None
        _, references = self._archive_info(path)
        return references or None

    def _validate_package(self, path: Path) -> bool:
        # A published FreeCAD package can be copied as a directory and reopened.
        # Check component links before the CAD process can follow them.
        assembly, refs = self._archive_info(path)
        root = path.parent.resolve()
        seen = {path.resolve()}
        pending = [(path, ref) for ref in refs]
        while pending:
            owning, ref = pending.pop()
            relative = Path(ref.replace("\\", "/"))
            target = (owning.parent / relative).resolve()
            if relative.is_absolute() or ":" in ref or not target.is_relative_to(root):
                raise CadError(POLICY_DENIED, f"FreeCAD link {ref!r} in {owning.name} leaves its package")
            if target not in seen:
                seen.add(target)
                _, refs = self._archive_info(target)
                pending.extend((target, child) for child in refs)
        return assembly

    def _write(self, destination: Path, op: str, *, linked: bool = False, **payload) -> dict:
        # Save to a sibling directory and publish atomically only after recompute and save succeed.
        with tempfile.TemporaryDirectory(prefix=".freecad-", dir=destination.parent) as temp:
            stage = Path(temp)
            if linked:
                # Linked documents need the same parent directory before and after rename.
                output = stage.with_suffix(".FCStd")
                seed = stage.with_suffix(".seed.FCStd")
                payload["seed"] = str(seed)
            else:
                output, seed = stage / destination.name, None
            try:
                result = self._run(op, output=str(output), **payload)
                if not output.is_file() or output.stat().st_size == 0:
                    raise CadError(REGEN_FAILED, f"FreeCAD {op} did not produce {destination.name}")
                if linked:
                    self._validate_package(output)
                output.replace(destination)
                return result
            finally:
                output.unlink(missing_ok=True)
                if seed is not None:
                    seed.unlink(missing_ok=True)

    def _destination(self, out_dir: Path, name: str, kind: str) -> Path:
        if not name or name in {".", ".."} or any(c in name for c in '/\\:\x00'):
            raise CadError(SPEC_INVALID, f"Invalid FreeCAD {kind} name {name!r}")
        return out_dir.resolve() / f"{name}{self.ext[kind]}"

    def build_part(self, spec, resolved, out_dir: Path) -> BuildResult:
        path = self._destination(out_dir, spec.name, "part")
        plan = compile_part(resolved)
        result = self._write(path, "build", plan=plan)
        return BuildResult(path, result["regen"], result["measured"], {"features": result["features"]})

    def build_assembly(self, spec, resolved, out_dir: Path, component_files) -> BuildResult:
        if not self.assembly_available:
            raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD Assembly workbench is unavailable")
        path = self._destination(out_dir, spec.name, "assembly")
        for component in set(component_files.values()):
            self._validate_package(component)
        result = self._write(path, "build_assembly", linked=True,
                             plan=compile_assembly(spec, resolved, component_files))
        return BuildResult(path, result["regen"], result["measured"],
                           {"instances": result["instances"], "placeholder_instances": result["placeholder_instances"]})

    def build_drawing(self, plan, model_file: Path, out_dir: Path, model) -> BuildResult:
        path = self._destination(out_dir, plan.name or f"{plan.model}_DRW", "drawing")
        linked = plan.model_kind == "assembly"
        if linked:
            self._validate_package(model_file)
        drawing = compile_assembly_drawing(plan, model) if linked else compile_drawing(plan, model)
        result = self._write(path, "build_drawing", linked=linked, plan=drawing, path=str(model_file.resolve()))
        rendered = {"views": result["views"], "dim_refs": [d["ref"] for d in result["dimensions"]] + result["baseline_refs"],
                    "revision_rows": result["revision_rows"]}
        if linked:
            rendered.update(bom_rows=result["bom_rows"], balloon_items=result["balloon_items"])
        return BuildResult(path, result["regen"], extra={"rendered": rendered})

    def open(self, path: Path, readonly: bool) -> dict:
        if not readonly:
            raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD: write access to existing files is unsupported")
        if not path.is_file():
            raise CadError(DOC_NOT_FOUND, f"{path} not found")
        result = self._run("read", path=str(path.resolve()), assembly=self._validate_package(path))
        return {"path": str(path), **result}

    def regenerate(self, path: Path) -> dict:
        return self.open(path, readonly=True)["regen"]

    def measure_interference(self, path: Path) -> dict:
        if not self._validate_package(path):
            raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD interference requires a CADMCP assembly")
        return self._run("interference", path=str(path.resolve()), assembly=True)

    def export(self, path: Path, fmt: str, out: Path) -> Path:
        fmt = fmt.lower()
        out.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "step":
            self._write(out.resolve(), "export_step", path=str(path.resolve()), assembly=self._validate_package(path))
        elif fmt in {"pdf", "svg"}:
            self._export_page(path.resolve(), fmt, out.resolve())
        else:
            raise CadError(CAPABILITY_UNSUPPORTED, f"FreeCAD: export {fmt!r} is unsupported")
        return out

    def _export_page(self, path: Path, fmt: str, out: Path):
        if not self.gui:
            raise CadError(CAPABILITY_UNSUPPORTED, f"FreeCAD {fmt.upper()} export needs an installed GUI executable",
                           hint="配置 workers[].gui")
        self._validate_package(path)
        with tempfile.TemporaryDirectory(prefix=".freecad-print-", dir=out.parent) as temp:
            stage = Path(temp)
            output, request, response = (stage / name for name in (out.name, "request.json", "response.json"))
            request.write_text(json.dumps({"path": str(path), "format": fmt, "output": str(output)}), encoding="utf-8")
            macro = stage / "ExportTechDraw.FCMacro"
            macro.write_text(f"import sys\nsys.path.insert(0, {str(Path(__file__).parent)!r})\n"
                             f"from export_gui import main\nmain({str(request)!r}, {str(response)!r})\n", encoding="utf-8")
            try:
                proc = subprocess.run([self.gui, "-u", str(stage / "freecad.cfg"), str(macro)], cwd=stage,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=self.timeout)
            except subprocess.TimeoutExpired as exc:
                raise CadError(CAD_TIMEOUT, f"FreeCAD {fmt} export timed out after {self.timeout}s") from exc
            except OSError as exc:
                raise CadError(TARGET_UNAVAILABLE, f"Could not run the FreeCAD GUI: {exc}") from exc
            if proc.returncode or not response.is_file():
                raise CadError(CAD_CRASHED, f"The FreeCAD GUI stopped during {fmt} export ({proc.returncode})")
            result = json.loads(response.read_text(encoding="utf-8"))
            if "error" in result:
                raise CadError(REGEN_FAILED, f"FreeCAD {fmt} export: {result['error']}")
            if not output.is_file() or output.stat().st_size == 0:
                raise CadError(REGEN_FAILED, f"FreeCAD did not render the {fmt} page")
            output.replace(out)
