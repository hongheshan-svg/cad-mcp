"""Digest-bound read-only pitch review with a compact default response."""
import json

from ..errors import CadError, SPEC_INVALID
from ..trunnion import Trunnion
from .station_input import _bytes
from .step_change import _load
from .thread_review import _source_path


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def summary(result):
    hits = result["witnesses"]
    worst = sorted(hits, key=lambda r: (-r["overlap_mm3"], r["gap_mm"]))[:4]
    slots, bolts = result["slots"], result["bolts"]
    return {k: v for k, v in result.items() if k not in {"pairs", "witnesses", "slots", "bolts"}} | dict(
        witness_count=len(hits), witnesses=worst, summary=True,
        slots={k: slots[k] for k in ("slot_width_mm", "slots_deg", "holes_deg", "pilot_mm")},
        bolts={k: bolts.get(k) for k in ("issues", "common_pattern_deg", "residual_mm")})


def check(policy, file, digest, detail):
    raw = _bytes(_source_path(policy, file, (".json",)), 2 << 20, digest)
    try:
        q = Trunnion.model_validate(json.loads(raw, object_pairs_hook=_unique))
        from ..learn.trunnion import screen
        result = screen(q, _load(policy, q.scene), {k: _load(policy, v.part) for k, v in q.attached.items()})
    except (ValueError, RecursionError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, f"invalid trunnion review: {str(exc)[:400]}") from exc
    result.update(request_sha256=digest, summary=False)
    return result if detail else summary(result)
