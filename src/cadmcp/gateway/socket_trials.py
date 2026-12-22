"""Prepare exact nominal socket-head trial solids within the checked-build checkpoint."""
import hashlib
import math
from pathlib import Path
from tempfile import TemporaryDirectory

from ..beam_hook import socket_catalog
from ..changeset import _sha256
from ..errors import CadError, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, SPEC_INVALID
from ..learn.step_change import _difference
from ..learn.socket_head import catalog_step
from ..learn.socket_review import inspect
from .step_change import _load
from ..learn.step_pair import _read


def _require(condition, reason):
    if not condition:
        raise CadError(CHECKS_NOT_PASSED, reason)


def review(service, source, code=None, *, export_step=False, prepared=None):
    data = _load(service.policy, source)
    try:
        return inspect(data, service.library, code, export_step=export_step, prepared=prepared)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "socket review requires OCP") from exc
    except (ValueError, TypeError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


class SocketTrials:
    """One imported file per code per batch. Never accept a caller-supplied native path."""

    def __init__(self, service, session, adapter):
        self.service, self.session, self.adapter = service, session, adapter
        self.entries = {}
        self.verified = {}
        self.sources = {}
        self.reviews = {}

    def plan(self, spec, requested, taken, files, sources):
        adapter = self.adapter
        if adapter.cad != "solidworks" or not all(callable(getattr(adapter, k, None)) for k in
                                                  ("import_step_part", "read_component_source", "export_contact_step")):
            raise CadError(CAPABILITY_UNSUPPORTED, "socket trial requires SolidWorks standalone STEP import")
        result = {}
        for code, material in requested.items():
            members = [c for c in spec.components if c.source == "lib:"+code]
            if not members or any(not c.place or c.place.align not in ("CS_Origin", "CS_Head")
                                  or c.place.to != "ASM.CS_Origin" or c.place.mode == "offset_csys"
                                  for c in members):
                raise CadError(SPEC_INVALID, "socket trial requires explicit origin or head positions in assembly axes")
            if any(c.place and c.place.to.partition(".")[0] in {m.id for m in members} for c in spec.components):
                raise CadError(SPEC_INVALID, "cannot use a fixed trial screw as a mating reference")
            name = "TRIAL_SC_"+code
            if code not in self.entries:
                if name.casefold() in taken or any(f.startswith(name.casefold()+".") for f in files):
                    raise CadError(SPEC_INVALID, "socket trial requires a new native file")
                taken.add(name.casefold())
                try:
                    item, socket = socket_catalog(self.service.library, code)
                    data = catalog_step(item, socket)
                except ImportError as exc:
                    raise CadError(CAPABILITY_UNSUPPORTED, "socket trial requires OCP") from exc
                except (TypeError, ValueError, RuntimeError, ArithmeticError) as exc:
                    raise CadError(SPEC_INVALID, str(exc)) from exc
                self.entries[code] = (item, data, material, name+adapter.ext["part"])
            item, data, recorded, filename = self.entries[code]
            if material != recorded:
                raise CadError(SPEC_INVALID, "conflicting materials for one trial part number")
            result[code] = dict(file=filename, material=material, members=[m.id for m in members],
                                step_sha256=hashlib.sha256(data).hexdigest(), native_verified=False,
                                thread_verified=False, production_release=False, purchase_authorized=False)
            source = sources.get(code)
            if code in self.sources and source != self.sources[code]:
                raise CadError(SPEC_INVALID, "conflicting or missing reference for reused trial part")
            self.sources[code] = source
            if source:
                if code not in self.reviews:
                    report = review(self.service, source, code, prepared=data)
                    if not report["trial_geometry_ok"]:
                        raise CadError(CHECKS_NOT_PASSED, "trial screw reference did not match", details=report)
                    self.reviews[code] = dict(sha256=source.sha256, bottom=report["profile"]["bottom"],
                                              params=report["profile"]["params"],
                                              to_local=report["profile"]["to_local"], same_solid=True)
                result[code]["reference"] = self.reviews[code]
        return result

    def check_sources(self):
        for source in self.sources.values():
            if source:
                _load(self.service.policy, source)

    def _import(self, code, trial, paths):
        item, data, material, filename = self.entries[code]
        if source := self.sources[code]:
            _load(self.service.policy, source)
        session, adapter = self.session, self.adapter
        target = session.work/filename
        headroom = self.service.drawing_pool.require_document_headroom
        with TemporaryDirectory(dir=session.root, prefix=".socket-") as tmp:
            native = Path(tmp)/filename
            source = native.with_suffix(".step")
            source.write_bytes(data)
            props = dict(PartNo=code, Description=item.title, Material=material, Specification=item.model,
                         CADMCP_BOM_KIND="standard", CADMCP_REVIEW="hold",
                         CADMCP_SourceSHA256=trial["step_sha256"], DrawnBy="AI")
            headroom(adapter, operation="build")
            adapter.import_step_part(source, native, props)
            _require(native.is_file() and not native.is_symlink(), "missing imported screw")
            digest = _sha256(native)
            headroom(adapter)
            info = adapter.read_component_source(native, "file:"+filename)
            _require((info.kind, info.part_no, info.title, info.material) == ("standard", code, item.title, material)
                     and info.native_configuration and math.isfinite(info.mass_kg) and info.mass_kg > 0,
                     "reopened screw BOM, configuration or mass mismatch")
            ref = info.references.get("CS_Origin")
            _require(ref and not any((*ref.origin, *ref.rotate)), "reopened screw origin changed")
            back = native.with_suffix(".reopened.step")
            headroom(adapter)
            adapter.export_contact_step(native, info.native_configuration, back)
            _require(back.is_file() and not back.is_symlink() and 0 < back.stat().st_size <= 8 << 20,
                     "missing or oversized reopened screw STEP")
            comparison = _difference(_read(data), _read(back.read_bytes()))
            _require(comparison["same_solid"], "reopened screw differs from the catalog solid")
            _require(_sha256(native) == digest and self.service._session() is session,
                     "native screw or session changed during readback")
            with target.open("xb") as stream:
                paths.append(target)
                stream.write(native.read_bytes())
            self.verified[code] = dict(native_sha256=digest, native_verified=True,
                                       reopened_step_sha256=_sha256(back), mass_kg=info.mass_kg,
                                       configuration=info.native_configuration, comparison=comparison)
            self.check()

    def check(self):
        for code, evidence in self.verified.items():
            path = self.session.work/self.entries[code][3]
            _require(path.is_file() and not path.is_symlink() and _sha256(path) == evidence["native_sha256"],
                     "trial screw changed during checked build")

    def verify_assembly(self, spec, trials, measured):
        self.check()
        saved = measured.get("saved_workspace_occurrences", {})
        names = saved.get("occurrences", {})
        fixed = saved.get("placements", {}).get("fixed", [])
        model = self.service._models()[spec.name].resolved
        for code, trial in trials.items():
            rows = [i for i in model.instances if i.component in trial["members"]]
            _require(rows and measured.get("source") == "cad" and all(
                i.id in fixed and names.get(i.id) and i.source.native_configuration == trial["configuration"]
                and i.source.part_no == code and i.source.source == "file:"+trial["file"] for i in rows)
                and len({names[i.id] for i in rows}) == len(rows), "unverified saved trial screw placements")
            trial["saved_fixed_occurrences"] = {i.id: names[i.id] for i in rows}

    def prepare(self, spec, trials, paths):
        self.check()
        native = spec.model_copy(deep=True)
        native.properties.update(CADMCP_REVIEW="hold", CADMCP_SocketTrial="1")
        for code, trial in trials.items():
            if code not in self.verified:
                self._import(code, trial, paths)
            trial.update(self.verified[code])
            for component in native.components:
                if component.source == "lib:"+code:
                    component.source = "file:"+trial["file"]
                    component.place.align = "CS_Origin"
                    component.place.mode = "fixed"
        return native
