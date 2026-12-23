"""Digest-bound pitch alternatives and a separate two-hole SW inspection coupon."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..changeset import _sha256
from ..errors import CadError, CAPABILITY_UNSUPPORTED, SPEC_INVALID
from ..ir import PartSpec
from ..ir.resolve import resolve_part
from ..link_gauge import link_gauge_job
from ..pitch_design import PitchDesign
from ..pitch_link import PitchLink
from ..trunnion import Trunnion
from .drawing_pool import DrawingJob
from .station_input import _bytes, _check
from .step_change import _load
from .sw_preflight import preflight
from .thread_review import _source_path
from .trunnion import _unique


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def _inputs(policy, file, digest):
    from ..learn.pitch_link import ROLES

    def read(model, name, expected):
        raw = _bytes(_source_path(policy, name, (".json",)), 2 << 20, expected)
        return model.model_validate(json.loads(raw, object_pairs_hook=_unique))

    spec = read(PitchDesign, file, digest)
    q = read(PitchLink, spec.link.file, spec.link.sha256)
    base = read(Trunnion, q.mechanism.file, q.mechanism.sha256)
    return (spec, q, base, _load(policy, base.scene),
            {k: _load(policy, v.part) for k, v in base.attached.items()},
            {k: _load(policy, getattr(q, k).part) for k in ROLES})


def _gauge(service, spec, data, digest):
    if not any(row.get("file") for row in data["rows"]):
        return None
    row = next(row for row in data["rows"] if row.get("file"))
    first, second = row["mount"]["rows"]
    for k in ("grip_mm", "clearance_bore_mm", "head_bore_mm", "recess_mm"):
        _check(abs(first[k]-second[k]) < 1e-5, "asymmetric seat not supported by coupon")
    lo, hi = data["anchor_bounds_mm"]
    x, y, _ = row["mount"]["shift_mm"]
    u, v = first["anchor_xy_mm"], second["anchor_xy_mm"]
    _check(abs(u[0]+v[0]-lo[0]-hi[0]-2*x) < 1e-5 and abs(u[1]+v[1]-lo[1]-hi[1]-2*y) < 1e-5,
           "coupon requires a centred pair")
    def clean(value):
        return round(value, 6)

    job = link_gauge_job(part_no=spec.gauge_number, material=spec.gauge_material,
                         length_mm=clean(hi[0]-lo[0]), width_mm=clean(hi[1]-lo[1]),
                         thickness_mm=clean(first["grip_mm"]+first["recess_mm"]),
                         pitch_mm=clean(abs(u[0]-v[0])), bore_mm=clean(first["clearance_bore_mm"]),
                         counterbore_mm=clean(first["head_bore_mm"]), depth_mm=clean(first["recess_mm"]))
    report = preflight(service, [DrawingJob(part=job["part"], drawing=job["drawing"])], None, None, 25.)
    _check(report["status"] == "compiled" and not report["errors"], "SW 2024 coupon preflight failed")
    drawings = [d["operations"] for d in report["documents"] if d["kind"] == "drawing"]
    _check(len(drawings) == 1 and all(drawings[0].get(k) == 1 for k in ("hole_table", "section_cut", "export")),
           "expected one full section and one hole table")
    return dict(source_sha256=digest, steps=job["steps"], preflight=report, margins=job["margins"],
                volume_mm3=job["volume_mm3"], production_release=False)


def _run(service, file, digest, emit):
    try:
        from ..learn.pitch_design import coupon_check, design

        spec, *inputs = _inputs(service.policy, file, digest)
        data = design(spec, *inputs, emit)
        queue = _gauge(service, spec, data, digest)
        if queue:
            part = resolve_part(PartSpec.model_validate(queue["steps"][0]["spec"]))
            walls = queue["margins"]
            margin = min(walls["side_mm"], walls["end_mm"], walls["between_mm"]/2)
            data["coupon"] = coupon_check(inputs[0], inputs[-1]["anchor"], part, margin, emit)
        return data, queue
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "offline STEP support required") from exc
    except (ValueError, RuntimeError, ArithmeticError, RecursionError) as exc:
        raise CadError(SPEC_INVALID, f"invalid pitch design: {str(exc)[:400]}") from exc


def _brief(row):
    sizing = row["sizing"]
    summary = dict(row_y_mm=row["row_y_mm"], anchor_yz_mm=row["anchor_yz_mm"],
                   contact_area_mm2=row["mount"]["contact_area_mm2"], issues=row["issues"],
                   dead_centres_deg=sizing["original"]["dead_centres_deg"],
                   required_extension_mm=sizing["required_extension_mm"], extension_mm=sizing["extension_mm"])
    if "motion" in row:
        access = row["access"]
        hits = [v for v in row["motion"]["samples"] if v["collisions"]]
        summary.update(seat_clearance=row["seat_clearance"], length_mm=row["rod"]["length_mm"],
                       sampled_hits=len(hits), neutral_access=access["at_neutral_clear"],
                       before_link_access=access["before_link_clear"],
                       neutral_obstructions=sorted({x["member"] for p in access["paths"] for x in p["blocked"]}))
        if hits:
            hit = min(hits, key=lambda v: abs(v["angle_deg"]))
            summary["witness"] = dict(angle_deg=hit["angle_deg"], collisions=hit["collisions"][:3])
    if "file" in row:
        summary.update(file=row["file"], sha256=row["rod"]["sha256"])
    return summary


def plan(service, file, digest):
    root = service.policy.workspace_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    destination = root/("pitch-review-"+uuid4().hex)
    with TemporaryDirectory(dir=root, prefix=".pitch-") as folder:
        stage = Path(folder)
        hashes = {}

        def emit(name, content):
            with (stage/name).open("xb") as stream:
                stream.write(content)
            hashes[name] = sha256(content).hexdigest()

        data, queue = _run(service, file, digest, emit)
        result = dict({k: v for k, v in data.items() if k != "coupon"},
                      rows=[_brief(row) for row in data["rows"]], status="hold",
                      source_sha256=digest, native_executed=False, next_tool="cad_run", next_method="method/option-compare")
        emit("review.json", _encoded(data))
        if queue:
            emit("queue.json", _encoded(queue))
            result.update(plan_sha256=hashes["queue.json"], gauge_only=True, trial_tool="cad_build_link_gauge",
                          gauge_step_sha256=hashes["gauge.step"], patches=data["coupon"]["patches"],
                          warnings=[item for doc in queue["preflight"]["documents"] for item in doc["findings"]
                                    if item["severity"] == "warning"])
        emit("manifest.json", _encoded(dict(summary=result, files=hashes)))
        _inputs(service.policy, file, digest)
        _check({f.name for f in stage.iterdir()} == hashes.keys()
               and all(not (stage/k).is_symlink() and (stage/k).is_file() and _sha256(stage/k) == v
                       for k, v in hashes.items()), "pitch review files changed before publication")
        stage.rename(destination)
        return dict(result, folder=str(destination))


def build(service, file, digest, plan_sha256, change_id, pid, rehearse):
    from .link_gauge import build as execute

    def verify():
        _inputs(service.policy, file, digest)

    def prepare():
        _, queue = _run(service, file, digest, lambda name, data: None)
        _check(queue is not None and sha256(_encoded(queue)).hexdigest() == plan_sha256,
               "gauge plan changed or withheld")
        verify()
        return dict(queue, plan_sha256=plan_sha256)

    return execute(service, change_id, pid, rehearse, prepare, verify)
