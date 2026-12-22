"""Read-only STEP scene checks with a disposable geometry process."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

from ..errors import (CAD_TIMEOUT, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, DOC_NOT_FOUND,
                      NATIVE_ERROR, SPEC_INVALID, CadError)
from ..learn.step_scene import Scene, check_scene
from ..learn.revision_zone import RevisionZone, check_revision_zone
from ..learn.through_seat import ThroughSeat, check_through_seat
from ..learn.step_driver import DriverAccess, check_driver_access
from ..learn.pin_access import PinAccess, check_pin_access
from ..learn.stack_fit import StackStudy, fit_stack
from ..learn.step_shoulders import _LIMIT


def _summary(report):
    scene = report["scene"]
    threads = report["thread_checks"]
    nearest = {}
    for row in threads:
        if row["status"] not in ("measured", "measured_with_shoulder"):
            continue
        for section, sample in row["surface_distances"].items():
            if sample["segment"] != "inside_sample_no_crossing":
                continue
            part = row["part"]
            if part not in nearest or sample["distance_mm"] < nearest[part]["distance_mm"]:
                nearest[part] = dict(site=row["site"], section=section, **sample)
    result = {k: v for k, v in report.items()
              if k not in {"scene", "pairs", "rim_checks", "wall_checks", "thread_checks"}}
    result.update(
        counts=dict(instances=len(scene["parts"]), sites=len(scene["sites"]), pairs=report["pair_screening"]["total"],
                    rims=len(report["rim_checks"]), walls=len(report["wall_checks"]),
                    threads=dict(Counter(t["status"] for t in threads))),
        moving=scene["moving"], withdrawal_mm=scene["withdrawal_mm"],
        overlaps=[p for p in report["pairs"] if p["common_mm3"]],
        rim_issues=[r for r in report["rim_checks"] if r["matches"] != 1 or r.get("reused")],
        wall_issues=[w for w in report["wall_checks"] if w["status"] != "matched"],
        axial_stock=[dict(part=w["part"], site=w["site"], **w["axial_stock"])
                     for w in report["wall_checks"] if "axial_stock" in w],
        nearest_measured_thread_samples=nearest)
    return result


def _request(policy, manifest, expected_sha256, full):
    path = Path(manifest)
    if not path.is_absolute() or path.suffix.lower() != ".json" or not re.fullmatch("[a-fA-F0-9]{64}", expected_sha256):
        raise CadError(SPEC_INVALID, "expected an absolute scene JSON path and its SHA-256")
    path = path.resolve()
    policy.check_read(path)
    if not path.is_file() or path.suffix.lower() != ".json":
        raise CadError(DOC_NOT_FOUND, "expected an existing scene JSON")
    with path.open("rb") as stream:
        raw = stream.read(_LIMIT+1)
    if len(raw) > _LIMIT:
        raise CadError(SPEC_INVALID, "scene JSON exceeds the STEP input size limit")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256.lower():
        raise CadError(CHECKS_NOT_PASSED, "scene manifest SHA-256 mismatch")
    text = raw.decode("utf-8-sig")
    payload = json.loads(text)
    kind = payload.get("kind") if isinstance(payload, dict) else None
    models = {"revision_zone": RevisionZone, "driver_access": DriverAccess,
              "pin_access": PinAccess, "stack_fit": StackStudy, "through_seat": ThroughSeat}
    model = models.get(kind, Scene) if isinstance(kind, str) else Scene
    scene = model.model_validate_json(text)
    allowed = {}
    sources = list(scene.parts)
    if isinstance(scene, Scene) and scene.pilot_readback:
        sources.append(scene.pilot_readback)
    for part in sources:
        source = (path.parent / part.file).resolve()
        policy.check_read(source)
        if source.parent != path.parent or source.suffix.lower() not in (".step", ".stp"):
            raise CadError(SPEC_INVALID, "expected STEP files next to the scene JSON")
        if source not in allowed:
            if not source.is_file():
                raise CadError(DOC_NOT_FOUND, f"missing STEP for {part.id}")
            if source.stat().st_size > _LIMIT:
                raise CadError(SPEC_INVALID, f"STEP too large for {part.id}")
            with source.open("rb") as stream:
                allowed[source] = hashlib.file_digest(stream, "sha256").hexdigest()
        if allowed[source] != part.sha256:
            raise CadError(CHECKS_NOT_PASSED, f"STEP digest mismatch for {part.id}")
    return dict(root=str(path.parent), allowed=list(map(str, allowed)), scene=scene.model_dump(mode="json"),
                manifest_sha256=digest, full=full)


def review(policy, manifest, expected_sha256, full=False):
    try:
        request = _request(policy, manifest, expected_sha256, full)
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read scene or referenced STEP") from exc
    except (ValueError, OverflowError) as exc:
        raise CadError(SPEC_INVALID, f"invalid STEP scene: {exc}") from exc
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP scene checks require a Python MCP node")
    try:
        run = subprocess.run(
            [sys.executable, "-P", "-m", "cadmcp.gateway.step_review"],
            input=json.dumps(request).encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise CadError(CAD_TIMEOUT, "STEP geometry worker exceeded 180 seconds",
                       hint="按相邻零件分组检查，保留跨组安装关系。") from exc
    except OSError as exc:
        raise CadError(NATIVE_ERROR, "cannot start STEP geometry worker") from exc
    if run.returncode:
        raise CadError(NATIVE_ERROR, f"STEP geometry worker exited with code {run.returncode}")
    try:
        result = json.loads(run.stdout)
    except ValueError as exc:
        raise CadError(NATIVE_ERROR, "invalid geometry worker response") from exc
    if not isinstance(result, dict) or result.get("manifest_sha256") != request["manifest_sha256"]:
        raise CadError(NATIVE_ERROR, "geometry response does not match scene")
    return result


def _worker(request):
    try:
        if request["scene"].get("kind") == "through_seat":
            study = ThroughSeat.model_validate(request["scene"])
            report = check_through_seat(Path(request["root"]), study, {Path(p) for p in request["allowed"]})
            return dict(ok=True, native_executed=False, **report)
        if request["scene"].get("kind") == "revision_zone":
            study = RevisionZone.model_validate(request["scene"])
            report = check_revision_zone(Path(request["root"]), study, {Path(p) for p in request["allowed"]})
            return dict(ok=True, native_executed=False, **report)
        if request["scene"].get("kind") == "driver_access":
            study = DriverAccess.model_validate(request["scene"])
            report = check_driver_access(Path(request["root"]), study, {Path(p) for p in request["allowed"]})
            return dict(ok=True, native_executed=False, **report)
        if request["scene"].get("kind") == "pin_access":
            study = PinAccess.model_validate(request["scene"])
            report = check_pin_access(Path(request["root"]), study, {Path(p) for p in request["allowed"]})
            return dict(ok=True, native_executed=False, **report)
        if request["scene"].get("kind") == "stack_fit":
            study = StackStudy.model_validate(request["scene"])
            report = fit_stack(Path(request["root"]), study, {Path(p) for p in request["allowed"]})
            if not request["full"]:
                for solution in report["solutions"]:
                    solution.pop("poses")
                    solution.pop("envelope_pairs")
                    solution.pop("access_checks", None)
            return dict(ok=True, native_executed=False, **report)
        scene = Scene.model_validate(request["scene"])
        report = check_scene(Path(request["root"]), scene, compact=not request["full"],
                             allowed_files={Path(p) for p in request["allowed"]})
        return dict(ok=True, native_executed=False, **(report if request["full"] else _summary(report)))
    except ImportError as exc:
        return CadError(CAPABILITY_UNSUPPORTED, f"STEP geometry dependency unavailable: {exc}",
                        hint="启用安装了 cadquery-ocp-novtk 的 Python 节点。").to_dict()
    except (ValueError, IndexError, KeyError, OverflowError) as exc:
        return CadError(SPEC_INVALID, f"invalid STEP geometry: {exc}").to_dict()
    except OSError:
        return CadError(DOC_NOT_FOUND, "cannot reopen approved STEP source").to_dict()


if __name__ == "__main__":
    payload = json.load(sys.stdin.buffer)
    reply = _worker(payload)
    reply["manifest_sha256"] = payload["manifest_sha256"]
    sys.stdout.buffer.write(json.dumps(reply, allow_nan=False).encode())
