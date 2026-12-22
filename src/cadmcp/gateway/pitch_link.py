"""Read-only link review, with separate as-registered and hypothetical results."""
import json

from ..errors import CadError, SPEC_INVALID
from ..pitch_link import PitchLink
from ..trunnion import Trunnion
from .station_input import _bytes
from .step_change import _load
from .thread_review import _source_path
from .trunnion import _unique


def _brief(branch):
    reach = branch["reach"]
    rows = branch["samples"]
    hits = sorted((r for r in rows if r["collisions"]), key=lambda r: abs(r["angle_deg"]))
    near = []
    for sign in (0, -1, 1):
        row = next((r for r in hits if (r["angle_deg"] == 0 if sign == 0 else r["angle_deg"]*sign > 0)), None)
        if row:
            near.append(dict(angle_deg=row["angle_deg"], collisions=row["collisions"][:3],
                             pair_count=len(row["collisions"])))
    core = next((r for r in hits if r["all_phases_seat_lower_mm3"] > 1e-5), None)
    zero = next(r for r in rows if r["angle_deg"] == 0)
    return dict(issues=branch["issues"], shift_mm=branch["shift_mm"], samples=len(rows),
                blocked_samples=len(hits), nearest_sample_hits=near, zero_span_mm=zero["span_mm"],
                zero_overlay_mm3=zero["sleeve_rod_overlay_mm3"],
                all_phases_witness={k: core[k] for k in ("angle_deg", "all_phases_seat_lower_mm3")} if core else None,
                extra_rod_band_mm=reach["extra_rod_band_mm"], short_span_deficit_mm=reach["short_span_deficit_mm"],
                **{k: reach[k] for k in ("span_range_mm", "dead_centres_deg", "engagement_from_zero_deg")})


def check(policy, file, digest, detail):
    def parse(model, path, expected):
        data = _bytes(_source_path(policy, path, (".json",)), 2 << 20, expected)
        return model.model_validate(json.loads(data, object_pairs_hook=_unique))

    try:
        q = parse(PitchLink, file, digest)
        base = parse(Trunnion, q.mechanism.file, q.mechanism.sha256)
        from ..learn.pitch_link import ROLES, check_link
        result = check_link(q, base, _load(policy, base.scene),
                            {k: _load(policy, v.part) for k, v in base.attached.items()},
                            {k: _load(policy, getattr(q, k).part) for k in ROLES})
    except (ValueError, RecursionError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, f"invalid pitch link: {str(exc)[:400]}") from exc
    if not detail:
        result["scenarios"] = {k: _brief(v) for k, v in result["scenarios"].items()}
    return dict(result, request_sha256=digest, summary=not detail)
