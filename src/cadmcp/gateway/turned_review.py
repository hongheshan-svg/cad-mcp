"""One-shot CLI. Recompile from source inputs, never deserialize caller-supplied native operations."""
import json
from pathlib import Path
from tempfile import mkdtemp

from pydantic import validate_call

from ..errors import CadError
from ..licensing import require
from . import cad_owner


def run_review(request: Path, workspace: Path, component: str, execute: bool):
    from ..adapters.solidworks.review_run import compile_stages, execute_stages
    from . import server

    result = dict(ok=False, component=component, executed=False, production_release=False, stage="compile")
    owned = False
    try:
        require()
        service = server.CadService.from_config(None, None, str(workspace.resolve()))
        service.policy.check_read(request.resolve())
        args = json.loads(request.read_text("utf-8-sig"))
        server.init(service)
        arc = None
        if component == "arc-mate":
            from ..adapters.solidworks.arc_mate_review import compile_review
            from ..arc_mate import ArcMate

            q = ArcMate.model_validate(args)
            report = server.cad_design_arc_mate(q)
            if report.get("ok"):
                result.update(purchase_authorized=False, motion_authorized=False,
                              geometric_candidates=report["geometric_candidates"],
                              issues={key: row["issues"] for key, row in report["candidates"].items()})
                if not report.get("trial"):
                    return dict(result, stage="design_withheld", reason=report.get("reason"))
                arc = compile_review(q, report)
                result["plan"] = arc.manifest
                report.pop("trial")
        elif component == "access":
            import base64

            from ..access_revision import AccessRevision
            from .thread_review import _source

            q = AccessRevision.model_validate(args)
            report = server.cad_revise_pivot_access(q, solidworks_plan=True)
            if report.get("ok"):
                result.update(purchase_authorized=False, motion_authorized=False, rework_authorized=False,
                              service=q.service, issues=report["issues"], diameters=report.get("diameters", []))
                if not report.get("plate"):
                    return dict(result, stage="design_withheld")
                ref = q.joint.installation.plate.part
                source = _source(service.policy, ref.file, (".step", ".stp"), ref.sha256)
                expected = base64.b64decode(report["plate"]["step_base64"], validate=True)
                result.update(source_sha256=ref.sha256, change=report["change"], after=report["after"],
                              spec_sha256=report["solidworks"]["spec_sha256"])
        elif component == "pivot":
            from ..pivot_joint import PivotJoint

            report = server.cad_design_pivot_joint(PivotJoint.model_validate(args), solidworks_plan=True)
            if report.get("ok"):
                result.update(purchase_authorized=False, motion_authorized=False,
                              sizing={k: report[k] for k in ("guide", "window", "recorded_screw", "candidates",
                                                            "geometric_candidates", "trial_key", "pending")})
                if "installation" in report:
                    result["installation"] = report["installation"]
                if not report.get("trial"):
                    return dict(result, stage="design_withheld", reason=report.get("reason"))
                if "changes" in report:
                    result["changes"] = report["changes"]
                result.update(spec_sha256=report["solidworks"]["spec_sha256"], source_sha256=report["source_sha256"],
                              replay_difference=report["replay_difference"])
        elif component == "bend":
            from ..bend_guide import BendGuide

            report = server.cad_trial_bend_guide(BendGuide.model_validate(args), solidworks_plan=True)
            if report.get("ok"):
                plan = report["solidworks"]
                result.update(trial_index=report.get("trial_index"), product_sha256=report["product_sha256"],
                              sector=report.get("trial", {}).get("sector"), reasons=plan.get("reasons", []))
                if plan["status"] != "offline_replayed":
                    return dict(result, stage="design_withheld")
                result.update(spec_sha256=plan["spec_sha256"], arc_sha256=plan["arc_sha256"])
        elif component == "design":
            from ..insert_design import InsertDesign

            report = server.cad_design_hollow_insert(InsertDesign.model_validate(args))
            if report.get("ok"):
                result["sizing"] = {key: report[key] for key in (
                    "trial_bore_mm", "worst_radial_gap_mm", "radial_wall_by_band_mm",
                    "required_outer_diameter_by_band_mm", "outer_selection", "pilot_selection", "end_review", "stack_review", "issues") if key in report}
                if "seat_review" in report:
                    result["sizing"]["seat_review"] = {k: v for k, v in report["seat_review"].items() if k != "preview_svg"}
                if report["issues"] or not report.get("solidworks"):
                    return dict(result, stage="design_withheld")
        else:
            if not isinstance(args, dict) or not args.get("drawing"):
                raise ValueError("expected shaft extraction arguments including drawing")
            report = validate_call(server.cad_extract_shaft_envelope)(**dict(args, solidworks_plan=True))
        if not report.get("ok"):
            return dict(result, error=report.get("error"))
        if component == "access":
            plan = report["solidworks"]
            stages, names = [plan["operations"], plan["drawing"]["operations"]], plan["files"]
        elif arc is not None:
            stages, names = arc.stages, list(arc.manifest["files"])
        else:
            plan = report["solidworks"]
            if component == "insert":
                plan = plan.get("insert_part")
            stages, names = compile_stages(plan)
        result.update(stage="offline_planned", files=names, operations=[len(ops) for ops in stages])
        if not execute:
            return dict(result, ok=True)
        result.update(stage="ownership")
        if cad_owner.held_here() or not cad_owner.acquire("stdio"):
            raise ValueError("CAD ownership unavailable")
        owned = True
        from ..adapters.solidworks.parallel import probe_existing

        result.update(stage="existing_desktop")
        if arc is not None or component in ("pivot", "access"):
            from ..adapters.solidworks.memory import cad_processes, require_headroom
            from ..adapters.solidworks.parallel import _desktop_lock_state

            pids = [pid for pid, image in cad_processes().items() if image == "sldworks.exe"]
            if len(pids) != 1 or _desktop_lock_state(pids[0]) != "unlocked":
                return dict(result, error="one unlocked existing SW desktop required")
            require_headroom(4096)
        probe = probe_existing("2024")
        if (arc is not None or component in ("pivot", "access")) and probe.get("pid") != pids[0]:
            return dict(result, desktop=probe, error="SW desktop changed during the probe")
        if (not probe["ok"] or probe["documents"] or probe["command_in_progress"]
                or probe.get("desktop_lock") != "unlocked"):
            return dict(result, desktop=probe)
        identity = {key: probe[key] for key in ("pid", "started", "revision")}
        root = service.policy.workspace_root
        service.policy.check_write(root)
        out = Path(mkdtemp(prefix="SWReview_", dir=root))
        result.update(output=str(out), stage="attach")
        if component == "access":
            from ..adapters.solidworks.access_review import execute_access_review

            execute_access_review(plan, source, expected, identity, out, result)
        elif arc is not None:
            execute_stages(stages, names, identity, out, result, arc=arc)
        elif component == "pivot":
            execute_stages(stages, names, identity, out, result, pivot=plan)
        else:
            execute_stages(stages, names, identity, out, result)
        result.update(executed=True, stage="preview")
        cad_owner.release()
        owned = False
        from ..drawing_review import render_verified_pdf

        pdf = out / names[-1 if component == "access" else 2]
        result["sheet_previews"] = render_verified_pdf(pdf, pdf.stem, result["pdf_sha256"], 1)
        return dict(result, ok=True, stage="review_saved")
    except CadError as exc:
        return dict(result, error=exc.to_dict()["error"])
    except Exception as exc:
        return dict(result, error=str(exc))
    finally:
        if owned:
            cad_owner.release()
