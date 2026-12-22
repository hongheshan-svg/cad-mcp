"""Preflight trial uses offline, or draw one project on a pinned existing SW 2024."""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

import yaml
from pydantic import TypeAdapter

from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
from cadmcp.adapters.solidworks.memory import available_memory_mb, require_headroom
from cadmcp.changeset import _sha256
from cadmcp.drawing_delivery import Label
from cadmcp.errors import CadError
from cadmcp.gateway import cad_owner, server
from cadmcp.gateway.drawing_pool import DrawingJob
from cadmcp.gateway.project_review import read_project_evidence, verify_project_files
from cadmcp.gateway.service import CadService, Target
from cadmcp.gateway.station_input import _bytes, _check
from cadmcp.ir.common import Strict
from cadmcp.ir.resolve import resolve_part
from cadmcp.jaw_pickup import Pose
from cadmcp.learn.step_shoulders import _LIMIT
from cadmcp.policy import Policy
from cadmcp.port_order import FixedPart
from cadmcp.stepped_joint import _rigid_matrix
from cadmcp.trial_project import TrialUse
from cadmcp.versioning import sw_version_from_revision

if __package__:
    from . import sw2024_resize as single
else:
    import sw2024_resize as single


WORKSPACE = Path(__file__).resolve().parents[2] / ".cache" / "sw2024-trial-project"
TARGET = "sw2024"


def _save(root, name, value):
    _check(root.resolve(strict=True) == root, "redirected trial directory")
    with (root / f"{name}.json").open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False, default=str)


def _templates(node):
    raw = node.read_bytes()
    workers = [w for w in yaml.safe_load(raw)["workers"]
               if w.get("adapter") == "solidworks" and str(w.get("version")) == "2024"]
    _check(len(workers) == 1, "expected one SW 2024 template set")
    templates = workers[0]["templates"]
    _check(isinstance(templates, dict) and templates.get("part")
           and any(k.startswith("drawing_") for k in templates), "missing part or drawing templates")
    for name, value in templates.items():
        path = Path(value)
        _check(path.is_absolute() and not path.drive.startswith("\\\\") and path.is_file(),
               f"expected local template file for {name}")
    return templates, hashlib.sha256(raw).hexdigest()


class _ScopedApplication:
    """Constrain CloseDoc in both the executor and the adapter's cleanup paths."""

    def __init__(self, sw, workspace, pid, filenames):
        self._dispatch = sw
        self._workspace = workspace
        self._pid = pid
        self._filenames = {name.casefold() for name in filenames}

    def __getattr__(self, name):
        _check(name not in ("ExitApp", "CloseAllDocuments"), "desktop shutdown forbidden")
        return getattr(self._dispatch, name)

    def _owned_title(self, title):
        docs = self.GetDocuments() or ()
        matches = [doc for doc in docs if doc.GetTitle().casefold() == title.casefold()]
        _check(title and len(matches) == 1 and len(docs) == self.GetDocumentCount(),
               "cannot identify unique trial document")
        for doc in docs:
            path = Path(doc.GetPathName())
            _check(path.is_absolute() and path.is_relative_to(self._workspace)
                   and path.name.casefold() in self._filenames, "refusing to close unrelated document")
            single._local_file(path)

    def CloseDoc(self, title):
        _check(self.GetProcessID() == self._pid, "desktop process changed")
        # Drop enumeration wrappers before calling CloseDoc.
        self._owned_title(title)
        return self._dispatch.CloseDoc(title)


class _Desktop(SolidWorksAdapter):
    def __init__(self, host, templates, workspace, filenames):
        self._workspace = workspace
        self._expected = host
        self._filenames = tuple(filenames)
        super().__init__("2024", visible=True, templates=templates, holes_via="cut", recovery_host=host)

    def _connect(self):
        raise RuntimeError("normal SW connection forbidden for a trial project")

    def _attach_project_host(self, expected):
        _check(expected == self._expected, "unexpected desktop")
        super()._attach_project_host(expected)
        self.sw = _ScopedApplication(self.sw, self._workspace, expected["pid"], self._filenames)

    def _before_build(self):
        single._guard(self._expected["pid"], self._expected["started"])
        _check(self.project_host_identity() == self._expected, "expected idle original desktop")

    def build_part(self, *args, **kwargs):
        self._before_build()
        return super().build_part(*args, **kwargs)

    def build_drawing(self, *args, **kwargs):
        self._before_build()
        return super().build_drawing(*args, **kwargs)

    def capture_trial_step(self, path, number, out):
        """Inspect and export the same saved, single-configuration part without switching it."""
        self.require_idle_readback("trial plate STEP")
        _check(not self.saved_model_links(path), f"expected independent trial part: {path.name}")
        with self._close_opened_documents(), self._native_document(path, close_after=True, readonly=True) as ex:
            def identity():
                doc = ex.model
                config = doc.ConfigurationManager.ActiveConfiguration.Name
                _check(doc.GetType() == self.constants.swDocPART and Path(doc.GetPathName()).resolve() == path
                       and config and list(doc.GetConfigurationNames() or ()) == [config]
                       and doc.GetCustomInfoValue("", "PartNo") == number
                       and doc.GetCustomInfoValue(config, "PartNo") in ("", None, number)
                       and doc.Extension.ListExternalFileReferencesCount() == 0
                       and doc.ListAuxiliaryExternalFileReferencesCount() == 0
                       and doc.GetSaveFlag() is False, f"unverified saved trial part: {path.name}")
                return config

            config = identity()
            self._export_document(path, "step", out, opened=ex)
            _check(identity() == config, "trial part configuration changed during STEP export")
            return config


def _idle(adapter, host, record):
    app = adapter.sw._app
    record.update(host=adapter.project_connection_identity(), documents=app.GetDocumentCount(),
                  command_in_progress=app.CommandInProgress, memory=available_memory_mb())
    single._guard(host["pid"], host["started"])
    _check(record["host"] == host and record["documents"] == 0 and record["command_in_progress"] is False
           and adapter.project_host_identity() == host, "expected idle original desktop")
    adapter.require_idle_readback("trial project")
    record["idle"] = True


def _gates(result):
    gates = result["gates"]
    _check({"has_models", "regen_ok", "rules_no_error", "drawings_no_error",
            "every_part_has_drawing"} <= gates.keys() and all(v is True for v in gates.values()),
           f"trial validation gates failed: {gates}")


def _verify(service, host, project, files, queue, validation):
    session = service._session()
    progress = Path(queue["progress"])
    _check(progress.parent == session.root, "unexpected progress path")
    journal = json.loads(single._local_file(progress).read_bytes())
    records = queue["created"]
    _check(queue["project"] == project and queue["pid"] == host["pid"] and queue["change_id"] == session.id
           and queue["target"] == TARGET and queue["resumed"] == 0 and queue["review_only"] is True
           and journal["stage"] == "complete" and journal["remaining"] == [] and journal["host"] == host
           and all(journal[k] == queue[k] for k in ("change_id", "pid", "project", "target", "checkpoint"))
           and journal["completed"] == records and len(records) == len(files)
           and {r["name"] for r in records} == files.keys(), "incomplete or mismatched trial queue")
    native = {}
    for row in records:
        path = session.work / files[row["name"]]
        _check(row["file"] == str(path) and row["pid"] == host["pid"]
               and row["kind"] == ("drawing" if path.suffix == ".SLDDRW" else "part")
               and single._local_file(path).stat().st_size and _sha256(path) == row["sha256"],
               f"unverified saved native file: {path.name}")
        native[str(path)] = row["sha256"]
    review = queue["review"]
    manifest = Path(review["evidence"])
    _check(review["ok"] is True and manifest.is_relative_to(session.root / "out"), "invalid review location")
    single._local_file(manifest)
    evidence = read_project_evidence(review, queue["checkpoint"])
    _check(all(evidence[k] == queue[k] for k in ("change_id", "project", "target"))
           and not evidence["pending_native_drawings"] and len(evidence["drawings"]) * 2 == len(files),
           "incomplete trial drawing review")
    _gates(evidence)
    _gates(validation)
    verify_project_files(review, evidence, records, service._models(), queue["checkpoint"])
    return dict(native_sha256=native, evidence=str(manifest), evidence_sha256=review["evidence_sha256"],
                pdf_sha256={str(manifest.parent / r["pdf"]["file"]): r["pdf"]["sha256"] for r in evidence["drawings"]})


class _UnsupportedStep(ValueError):
    pass


@contextmanager
def _quiet_transfer():
    from OCP.Message import Message, Message_Warning

    # STEPControl_Writer otherwise emits transfer statistics into the CLI JSON stream.
    levels = [(p, p.GetTraceLevel()) for p in Message.DefaultMessenger_s().Printers()]
    try:
        for printer, _ in levels:
            printer.SetTraceLevel(Message_Warning)
        yield
    finally:
        for printer, level in levels:
            printer.SetTraceLevel(level)


def _source_bytes(policy, ref):
    from cadmcp.gateway.step_change import _load
    from cadmcp.ring_plate import RingFile

    path = Path(ref["source_file"])
    _check(path.is_absolute() and not path.drive.startswith("\\\\"), "expected a local external STEP")
    policy.check_read(path)
    single._local_file(path)
    return _load(policy, RingFile(file=str(path), sha256=ref["source_sha256"]))


class CounterboreSource(Strict):
    part_no: Label
    source: FixedPart
    trial_to_assembly: Pose


def _counterbore_sources(policy, paths, references):
    """Pin both independent poses; never register by finding a best-fit transform."""
    for path in paths:
        raw = path.read_bytes()
        q = CounterboreSource.model_validate_json(raw)
        _rigid_matrix(q.trial_to_assembly)
        _check(q.part_no not in references, f"{q.part_no}: duplicate external reference")
        data = q.model_dump(mode="json")
        ref = dict(scope="counterbore_plate", request_sha256=hashlib.sha256(raw).hexdigest(),
                   source_file=q.source.part.file, source_sha256=q.source.part.sha256,
                   source_to_assembly=data["source"]["pose"], trial_to_assembly=data["trial_to_assembly"],
                   verified=False, status="hold")
        _source_bytes(policy, ref)
        references[q.part_no] = ref


def _source_plan(policy, pairs, uses, plan):
    """Replay the original tool. A report alone cannot authorize a source or supply a transform."""
    from cadmcp.drawing_scope import spec_digest
    from cadmcp.ir.assembly_resolve import matmul
    from cadmcp.recessed_trial import RecessedTrial
    from cadmcp.trial_project import plan_trials

    references = {}
    for request, report in pairs:
        raw, receipt = request.read_bytes(), report.read_bytes()
        q = RecessedTrial.model_validate_json(raw)
        saved = json.loads(receipt)
        _check(q.part_no not in references, f"{q.part_no}: duplicate external reference")
        _check(saved["ok"] is True and saved["input_sha256"] == spec_digest(q.model_dump(mode="json")),
               f"{q.part_no}: external request and report disagree")
        for key in ("trial", "revised"):
            proof = saved.get(key)
            _check(isinstance(proof, dict) and proof["scope"] == "recessed_plate" and proof["source_checked"] is True
                   and proof["passed"] is True and proof["difference"]["same_solid"] is True,
                   f"{q.part_no}: missing successful {key} comparison")
        _check(saved["trial"]["source_sha256"] == q.plate.part.sha256,
               f"{q.part_no}: source STEP digest does not match report")
        ref = dict(source_file=q.plate.part.file, source_sha256=q.plate.part.sha256,
                   request_sha256=hashlib.sha256(raw).hexdigest(), report_sha256=hashlib.sha256(receipt).hexdigest(),
                   input_sha256=saved["input_sha256"], verified=False)
        _source_bytes(policy, ref)
        with _quiet_transfer():
            replay = server.cad_rebuild_recessed_plate(q)
        _check(replay.get("ok") is True and replay["trial"]["passed"] is True
               and replay["trial"]["source_checked"] is True and replay["trial"]["source_sha256"] == ref["source_sha256"]
               and replay["trial"]["source_to_part"] == saved["trial"]["source_to_part"]
               and all(replay[k] == saved[k] for k in ("input_sha256", "trial_to_assembly", "uses", "jobs",
                                                      "register", "status", "issues")),
               f"{q.part_no}: external reconstruction, pose or report changed")
        _check(len(replay["uses"]) == 1 and TrialUse.model_validate(replay["uses"][0]) in uses
               and len(replay["jobs"]) == 1 and replay["jobs"][0]["part"]["part_no"] == q.part_no,
               f"{q.part_no}: external reconstruction does not match trial uses")
        expected, = plan_trials(plan["project"], [TrialUse.model_validate(replay["uses"][0])])["jobs"]
        _check(plan["jobs"].count(expected) == 1, f"{q.part_no}: external plate is missing from the compiled queue")
        trial_pose = replay["trial_to_assembly"]
        source_pose = q.plate.model_dump(mode="json")["pose"]
        composed = matmul(trial_pose, replay["trial"]["source_to_part"])
        _check(all(math.dist(a, b) <= 1e-8 for a, b in zip(composed, source_pose, strict=True)),
               f"{q.part_no}: inconsistent assembly registration")
        ref.update(source_to_assembly=source_pose, trial_to_assembly=trial_pose,
                   status=replay["status"], issues=replay["issues"])
        references[q.part_no] = ref
    return references


def _compare_assembly(policy, ref, candidate, stage):
    """Compare the direct STEP imports after applying each placement exactly once."""
    from cadmcp.learn.step_change import _difference
    from cadmcp.learn.step_pair import _mounted, _read

    source = _mounted(_read(_source_bytes(policy, ref)), ref["source_to_assembly"][:3])
    trial = _mounted(candidate, ref["trial_to_assembly"][:3])
    diff = ref[stage + "_difference"] = _difference(source, trial)
    _check(diff["same_solid"] is True, f"{stage} STEP differs from external plate in assembly coordinates")


def _nominal_step(part):
    from cadmcp.ir.recessed_plate import recessed_geometry
    from cadmcp.ir.sheet_metal_mass import slotted_angle, window_plan

    if part.base_type == "shaft":
        if part.properties.get("TrialGeometry") == "FlangePin":
            from cadmcp.learn.trial_flange_pin import export_flange_pin

            with _quiet_transfer():
                return export_flange_pin(part)
        from cadmcp.learn.trial_pin import _supported, export_trial_pin

        if not _supported(part):
            raise _UnsupportedStep("expected one flat-ended solid shaft step without cuts")
        with _quiet_transfer():
            return export_trial_pin(part)
    if slotted_angle(part):
        from cadmcp.learn.folded_angle import export_angle

        with _quiet_transfer():
            return export_angle(part)
    if window_plan(part):
        from cadmcp.learn.trial_plate import export_plate

        with _quiet_transfer():
            return export_plate(part)
    if (part.base_type != "extrude" or not part.profile or part.casting
            or any(h.drill_point_depth for h in part.holes)):
        raise _UnsupportedStep("expected an extruded trial plate without casting or drill-point features")
    recessed = not part.bosses and recessed_geometry(
        part.profile, part.thickness, part.pockets, part.holes, part.finishes)
    if recessed:
        from cadmcp.learn.recessed_plate import export_recessed_plate as rebuild
    elif part.profile.shape == "rect" and any(h.cbore for h in part.holes):
        from cadmcp.learn.counterbore_plate import _supported, export_counterbore_plate as rebuild

        if not _supported(part):
            raise _UnsupportedStep("expected one-sided counterbores with optional simple through bores")
    elif part.profile.shape == "rect":
        from cadmcp.learn.trial_plate import _slot, export_plate as rebuild

        if (part.profile.data["corner_radius"] or part.bosses or part.finishes or part.gear or part.tube_stock
                or part.cylinder_seat or len(part.pockets) > 1 or any(
                    h.type not in {"simple", "clearance"} or not h.through or h.face not in {"top", "bottom"}
                    or h.at is not None or h.slot or h.cbore or h.csink or h.intermediate_recesses for h in part.holes)):
            raise _UnsupportedStep("expected a plain rectangular plate, optional normal through bores and one blind slot")
        try:
            _slot(part)
        except ValueError as exc:
            raise _UnsupportedStep(str(exc)) from exc
    elif part.profile.shape == "polygon" and part.pockets:
        from cadmcp.learn.stepped_plate import export_stepped_plate as rebuild
    else:
        raise _UnsupportedStep("expected rectangular stock or a supported stepped polygon")
    with _quiet_transfer():
        try:
            return rebuild(part)
        except ValueError as exc:
            if not recessed and part.profile.shape == "polygon":
                raise _UnsupportedStep(str(exc)) from exc
            raise


def _prepare_steps(root, jobs, checks, references=None):
    if root:
        (root / "step").mkdir()
    for job in jobs:
        part = resolve_part(job.part)
        row = checks[part.name] = dict(part_no=part.part_no, status="pending", verified=False)
        try:
            nominal = _nominal_step(part)
        except _UnsupportedStep as exc:
            row.update(status="unsupported", reason=str(exc))
            continue
        except ImportError as exc:
            row.update(status="unavailable", reason=str(exc))
            _check(not root, "STEP support required for trial part verification")
            continue
        except Exception as exc:
            row.update(status="failed", reason=str(exc))
            raise
        data = base64.b64decode(nominal.pop("step_base64"), validate=True)
        _check(nominal["passed"] is True and not nominal["source_checked"]
               and hashlib.sha256(data).hexdigest() == nominal["sha256"], "invalid nominal part STEP")
        row.update(scope=nominal["scope"], status="planned", nominal_sha256=nominal["sha256"],
                   nominal_volume_mm3=nominal["volume_mm3"], nominal_bounds_mm=nominal["bounds_mm"])
        if nominal["scope"] == "slotted_angle":
            row.update(nominal_slot_plan=nominal["slot_plan"], nominal_slots=nominal["slots"],
                       flat_verified=False)
        elif nominal["scope"] == "window_plate":
            row.update(nominal_bore_walls=nominal["bore_walls"], nominal_cones=nominal["cones"],
                       window_count=nominal["window_count"], round_count=nominal["round_count"],
                       thread_verified=False)
        elif nominal["scope"] == "recessed_plate":
            row.update(nominal_slots=nominal["slots"], nominal_thickness_mm=part.thickness,
                       nominal_bores=[[*h["center_mm"], h["diameter_mm"]] for h in nominal["holes"]],
                       thread_verified=False)
            if any(h.cbore for h in part.holes):
                row["nominal_bore_spans_mm"] = [h["span_mm"] for h in nominal["holes"]]
        elif nominal["scope"] == "counterbore_plate":
            row.update(nominal_bores=nominal["holes"], corner_radius_mm=nominal["corner_radius_mm"])
        elif nominal["scope"] in {"trial_pin", "trial_flange_pin"}:
            row.update(nominal_diameter_mm=nominal["diameter_mm"], nominal_length_mm=nominal["length_mm"],
                       nominal_ends_z_mm=nominal["ends_z_mm"])
            if nominal["scope"] == "trial_flange_pin":
                row.update(nominal_flange_diameter_mm=nominal["flange_diameter_mm"],
                           nominal_flange_thickness_mm=nominal["flange_thickness_mm"],
                           nominal_shank_length_mm=nominal["shank_length_mm"],
                           nominal_shoulder_z_mm=nominal["shoulder_z_mm"])
        if references and part.part_no in references:
            from cadmcp.learn.step_pair import _read

            ref = row["assembly_reference"] = references.pop(part.part_no)
            _check(ref.get("scope", "recessed_plate") == row["scope"], f"{part.name}: wrong external plate type")
            _compare_assembly(server.svc().policy, ref, _read(data), "nominal")
        if root:
            path = root / "step" / f"{part.name}.nominal.step"
            _check(path.parent.resolve(strict=True) == path.parent, "redirected nominal plate STEP directory")
            with path.open("xb") as stream:
                stream.write(data)
            row.update(nominal_file=str(path))
            _save(root / "step", f"{part.name}.nominal", nominal)
    _check(not references, "external plate missing or unsupported by the trial queue")


def _capture_steps(root, session, adapter, result, required):
    from cadmcp.learn.step_change import _difference
    from cadmcp.learn.step_pair import _read, _volume

    checks, host = result["step_checks"], result["expected_host"]
    for name, row in checks.items():
        if row["status"] == "unsupported":
            continue
        try:
            path = session.work / result["files"][name]
            digest = result["verified"]["native_sha256"][str(path)]
            nominal = _bytes(single._local_file(Path(row["nominal_file"])), _LIMIT, row["nominal_sha256"])
            out = root / "step" / f"{name}.saved.step"
            _check(out.parent.resolve(strict=True) == out.parent and not out.exists() and not out.is_symlink(),
                   "expected a fresh STEP export path")
            _idle(adapter, host, row.setdefault("before", {}))
            require_headroom(required)
            _check(_sha256(single._local_file(path)) == digest, "native part changed before STEP export")
            row.update(native_file=str(path), native_sha256=digest, saved_file=str(out))
            with adapter.single_project() as pid:
                _check(pid == host["pid"], "unexpected STEP export host")
                row["configuration"] = adapter.capture_trial_step(path, row["part_no"], out)
                adapter.release_project_references(pid)
            _idle(adapter, host, row.setdefault("after", {}))
            _check(_sha256(single._local_file(path)) == digest, "native part changed during STEP export")
            row["saved_sha256"] = _sha256(single._local_file(out))
            data = _bytes(out, _LIMIT, row["saved_sha256"])
            _check(data.lstrip().startswith(b"ISO-10303-21;"), "invalid STEP export header")
            saved = _read(data)
            row.update(saved_volume_mm3=_volume(saved), difference=_difference(_read(nominal), saved))
            if ref := row.get("assembly_reference"):
                _compare_assembly(server.svc().policy, ref, saved, "saved")
            _check(row["difference"]["same_solid"] is True, f"{name}: saved STEP differs from nominal part")
            if row["scope"] == "slotted_angle":
                from cadmcp.learn.folded_angle import check_openings

                row["saved_slots"] = check_openings(saved, row["nominal_slot_plan"])
            elif row["scope"] == "window_plate":
                from cadmcp.learn.trial_plate import check_windows

                check_windows(saved, row["nominal_bore_walls"], row["nominal_cones"])
                row["openings_verified"] = True
            elif row["scope"] == "recessed_plate":
                from cadmcp.learn.recessed_plate import _measure

                # Check the exported walls and both shoulders as well as the
                # untouched solid. Split-face merging is for measurement only.
                nominal_bores = row["nominal_bores"]
                if "nominal_bore_spans_mm" in row:
                    nominal_bores = [[*b, *z] for b, z in zip(nominal_bores, row["nominal_bore_spans_mm"], strict=True)]
                slots, bores, merged = _measure(saved, dict(slots=row["nominal_slots"], bores=nominal_bores),
                                                row["nominal_thickness_mm"], allow_split=True)
                row.update(saved_slots=slots, saved_bores=bores, measurement_faces_merged=merged)
            elif row["scope"] == "counterbore_plate":
                from cadmcp.learn.counterbore_plate import _measure

                row["saved_bores"] = _measure(saved, row["nominal_bores"])["bores"]
            elif row["scope"] == "trial_pin":
                from cadmcp.learn.trial_pin import _measure

                measured = _measure(saved, row["nominal_diameter_mm"], row["nominal_length_mm"])
                row.update({"saved_" + key: value for key, value in measured.items()})
            elif row["scope"] == "trial_flange_pin":
                from cadmcp.learn.trial_flange_pin import _measure

                measured = _measure(saved, row["nominal_diameter_mm"], row["nominal_length_mm"],
                                    row["nominal_flange_diameter_mm"], row["nominal_flange_thickness_mm"])
                row.update({"saved_" + key: value for key, value in measured.items()})
            if ref:
                ref["verified"] = True
            row.update(status="verified", verified=True)
        except Exception as exc:
            row.update(status="failed", reason=str(exc))
            raise
        finally:
            _save(root / "step", f"{name}.receipt", row)
    for row in checks.values():
        if row["verified"]:
            try:
                for key in ("nominal", "saved", "native"):
                    _check(_sha256(single._local_file(Path(row[key + "_file"]))) == row[key + "_sha256"],
                           f"{key} evidence changed during trial project")
                if ref := row.get("assembly_reference"):
                    _source_bytes(server.svc().policy, ref)
            except Exception as exc:
                if row.get("assembly_reference"):
                    row["assembly_reference"]["verified"] = False
                row.update(status="failed", verified=False, reason=str(exc))
                raise


def _execute(root, service, jobs, plan, templates, result):
    host = result["expected_host"]

    def call(name, fn, *args, **kwargs):
        data = fn(*args, **kwargs)
        _save(root, name, data)
        _check(data.get("ok") is True and not data.get("error"), f"{name} failed: {data.get('error')}")
        return data

    _check(not cad_owner.held_here() and cad_owner.acquire("stdio"), "CAD ownership unavailable")
    try:
        single._guard(host["pid"], host["started"])
        _check(single._desktop_lock_state(os.getpid()) == "unlocked", "unlocked client desktop required")
        required = service.drawing_pool.status()["standalone_steps"]["document"]["required_available_mb"]
        require_headroom(required)
        _check(single._identity(host["pid"]) == host, "SW 2024 desktop identity mismatch")
        adapter = _Desktop(host, templates, service.policy.workspace_root, result["files"].values())
        try:
            _idle(adapter, host, result.setdefault("before", {}))
            service.targets[TARGET] = Target(TARGET, adapter, part_drawing_frame_left_mm=25, drawing_frame_left_mm=25)
            service.active_target = TARGET
            call("targets", server.cad_list_targets)
            call("capabilities", server.cad_get_capabilities, target=TARGET)
            call("conventions", server.cad_get_conventions)
            call("workflow", server.cad_plan_workflow,
                 [s for j in plan["jobs"] for s in (j["part"], j["drawing"])], activities=["batch"])
            call("begin", server.cad_change_begin, project=result["project"], target=TARGET)
            session = service._session()
            _check(session.root.resolve(strict=True) == session.root and session.root.is_relative_to(root / "ws")
                   and not any(session.work.iterdir()), "expected fresh trial workspace")
            _idle(adapter, host, result.setdefault("admission", {}))
            require_headroom(required)
            # A hard interruption can leave this marker without a queue return or final result.
            _save(root, "admission", dict(host=host, change_id=session.id, files=result["files"],
                                          uses_sha256=result["uses_sha256"], node_sha256=result["node_sha256"],
                                          required_available_mb=required, state=result["admission"]))
            result["queue_attempted"] = True
            queue = call("queue", server.cad_draw_parallel, jobs, background=False)
            validation = call("validate", server.cad_validate)
            result["verified"] = _verify(service, host, result["project"], result["files"], queue, validation)
            _capture_steps(root, session, adapter, result, required)
            _verify(service, host, result["project"], result["files"], queue, validation)
        finally:
            after = result.setdefault("after", {"idle": False})
            try:
                _idle(adapter, host, after)
            except Exception as exc:
                after["error"] = str(exc)
            _save(root, "after", after)
        _check(after["idle"], "cannot confirm released documents on original desktop")
        result["step_all_verified"] = all(row["verified"] for row in result["step_checks"].values())
    finally:
        cad_owner.release()


def run(args):
    result = dict(ok=False, project=args.project, mode="apply" if args.apply else "offline",
                  queue_attempted=False, step_checks={}, step_all_verified=False,
                  production_release=False, purchase_authorized=False)
    root = None
    try:
        _check(not any(c in args.project for c in '\\/:*?"<>|'), "invalid project name")
        raw = args.uses.read_bytes()
        result["uses_sha256"] = hashlib.sha256(raw).hexdigest()
        uses = TypeAdapter(list[TrialUse]).validate_json(raw)
        if args.node:
            templates, result["node_sha256"] = _templates(args.node)
        if args.apply:
            _check(args.node and args.pid and args.pid > 0 and args.started and args.revision
                   and sw_version_from_revision(args.revision) == "2024",
                   "--apply requires --node, --pid, --started and --revision for SW 2024")
            result["expected_host"] = dict(pid=args.pid, started=args.started, revision=args.revision)
            _check(WORKSPACE.resolve() == WORKSPACE, "redirected trial workspace")
            WORKSPACE.mkdir(parents=True, exist_ok=True)
            root = Path(tempfile.mkdtemp(prefix="trial-", dir=WORKSPACE))
            result["directory"] = str(root)
            (root / "uses.json").write_bytes(raw)
        base = root or WORKSPACE
        policy = Policy(base / "ws", base / "release")
        pairs = getattr(args, "recessed_source", None) or []
        counterbores = getattr(args, "counterbore_source", None) or []
        source_policy = getattr(args, "source_policy", None)
        _check(bool(pairs or counterbores) == bool(source_policy), "external plates require --source-policy and vice versa")
        if source_policy:
            result["source_policy_sha256"] = _sha256(source_policy)
            # Do not adopt external workspaces, publish permissions or CAD settings.
            policy.read_allow = Policy.load(source_policy).read_allow
            _check(_sha256(source_policy) == result["source_policy_sha256"], "source policy changed")
        service = CadService(policy)
        server.init(service)
        plan = server.cad_plan_trial_project(args.project, uses)
        if root:
            _save(root, "preflight", plan)
        _check(plan.get("ok") is True, f"trial preflight failed: {plan.get('error')}")
        check = plan["preflight"]
        result.update(register=plan["register"], errors=check["errors"],
                      files={r[key]: r[key] + ext for r in plan["register"]
                             for key, ext in (("model", ".SLDPRT"), ("drawing", ".SLDDRW"))})
        _check(plan["jobs"] and check["status"] == "compiled" and not check["errors"],
               "trial preflight did not compile successfully")
        jobs = [DrawingJob.model_validate(j) for j in plan["jobs"]]
        references = _source_plan(service.policy, pairs, uses, plan)
        _counterbore_sources(service.policy, counterbores, references)
        _prepare_steps(root, jobs, result["step_checks"], references)
        if root:
            from cadmcp.learn.store import Learned

            service.learned = Learned(root / "learned")
            _save(root, "step_plan", result["step_checks"])
            _execute(root, service, jobs, plan, templates, result)
        result["ok"] = True
    except Exception as exc:
        result["error"] = exc.to_dict()["error"] if isinstance(exc, CadError) else str(exc)
    if root:
        _save(root, "result", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", required=True)
    parser.add_argument("--uses", required=True, type=Path)
    parser.add_argument("--node", type=Path)
    parser.add_argument("--source-policy", type=Path, help="YAML policy granting read_allow for external STEP files")
    parser.add_argument("--recessed-source", action="append", nargs=2, type=Path, metavar=("REQUEST", "REPORT"),
                        help="replay a cad_rebuild_recessed_plate request and final revised report, once per plate")
    parser.add_argument("--counterbore-source", action="append", type=Path, metavar="REGISTRATION",
                        help="JSON with part_no, source {part, pose}, trial_to_assembly for one counterbored plate")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--pid", type=int)
    parser.add_argument("--started")
    parser.add_argument("--revision")
    result = run(parser.parse_args(argv))
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
