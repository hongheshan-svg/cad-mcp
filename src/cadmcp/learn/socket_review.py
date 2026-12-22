"""Measure a socket screw independently, then compare its material against a nominal model."""
import base64
import hashlib
import math

from ..beam_hook import socket_catalog
from .socket_head import catalog_step, socket_head, socket_step
from .step_change import _difference
from .step_pair import _common, _mounted, _read, _volume


def _compare(source, rebuilt):
    try:
        delta = _difference(source, rebuilt)
        reverse = _common(rebuilt, source)
        if not math.isclose(reverse, delta["common_mm3"], rel_tol=1e-8, abs_tol=1e-5):
            raise ValueError("inconsistent reverse intersection")
        return dict(delta, reverse_common_mm3=reverse,
                    status="matched" if delta["same_solid"] else "different")
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        return dict(status="inconclusive", same_solid=None, reason=str(exc),
                    volume_delta_mm3=_volume(rebuilt)-_volume(source))


def _diagnose(source, rebuilt, params):
    """Cut through the straight hex wall, never replace the full-solid verdict."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.gp import gp_Pnt
    from .locator_walls import _items
    from .step_pair import _require_solid

    height = params["head_height"]
    radius = params["head_diameter"]/2+1
    margin = params["key_point"] * (1-math.sqrt(3)/2)
    depth = params["key_depth"]
    if depth <= margin + 1e-5:
        return dict(status="no_station")
    level = height-max(2*depth/3, (depth+margin)/2)

    def region(body, box):
        op = BRepAlgoAPI_Common(body, box)
        if not op.IsDone() or op.Shape().IsNull():
            raise ValueError("cannot isolate socket station")
        solid, = _items(op.Shape(), TopAbs_SOLID, "Solid")
        return _require_solid(solid)

    report = dict(split_z_mm=level, diagnostic_only=True)
    for key, lo, hi in (("bottom_and_shank", -params["length"]-1, level), ("mouth", level, height+1)):
        try:
            box = BRepPrimAPI_MakeBox(gp_Pnt(-radius, -radius, lo), gp_Pnt(radius, radius, hi)).Shape()
            report[key] = _compare(region(source, box), region(rebuilt, box))
        except (ValueError, RuntimeError, ArithmeticError) as exc:
            report[key] = dict(status="inconclusive", reason=str(exc))
    return report


def _candidates(library, params):
    # Only shortlist by diameter and length. A shape match cannot establish grade or thread.
    for code, row in library.items.items():
        if "socket_mm" not in row:
            continue
        item = library.get(code)
        if len(item.threads) == 1:
            start, _, d = item.threads[0]
            if abs(d-params["diameter"]) < 1e-5 and abs(start+params["length"]) < 1e-5:
                yield code


def inspect(data, library, code=None, *, export_step=False, prepared=None):
    from .socket_profile import measure_socket, read_socket

    body, extra = read_socket(data)
    profile = measure_socket(body, extra)
    params = profile["params"]
    local = _mounted(body, profile["to_local"])
    model = socket_head(**params, bottom=profile["bottom"])
    replay = socket_step(model)
    comparison = _compare(local, _read(replay))
    issues = []
    if extra:
        issues.append("auxiliary_geometry")
    if comparison["status"] != "matched":
        issues.append("replay_"+comparison["status"])
        comparison["regions"] = _diagnose(local, _read(replay), params)
    candidates = {}
    for key in ([code] if code is not None else _candidates(library, params)):
        if key in library.items and not library.items[key].get("socket_mm"):
            candidates[key] = dict(status="missing_socket_profile")
            continue
        item, socket = socket_catalog(library, key)
        _, height, head, _ = item.revolve[0]
        start, _, diameter = item.threads[0]
        target = dict(diameter=diameter, length=-start, head_diameter=head, head_height=height,
                      **{k: v for k, v in socket.items() if k != "bottom"})
        delta = {k: target[k]-value for k, value in params.items()}
        same_bottom = profile["bottom"] == socket.get("bottom", "clipped")
        raw = prepared if prepared is not None else catalog_step(item, socket)
        result = _compare(local, _read(raw))
        if not same_bottom or any(abs(d) > 1e-5 for d in delta.values()):
            result["status"] = "profile_mismatch"
        candidates[key] = dict(result, catalog_minus_sample_mm=delta, same_bottom=same_bottom,
                               step_sha256=hashlib.sha256(raw).hexdigest())
    matches = [k for k, r in candidates.items() if r["status"] == "matched"]
    if not matches:
        issues.append("no_catalog_match")
    if len(matches) > 1:
        issues.append("ambiguous_catalog_match")
    report = dict(profile=profile, source_sha256=hashlib.sha256(data).hexdigest(),
                  source_volume_mm3=_volume(local), replay=comparison, candidates=candidates,
                  matched_codes=matches, holds=issues, trial_geometry_ok=not issues,
                  thread_verified=False, purchase_authorized=False, production_release=False,
                  native_verified=False, scope="nominal_solid_only")
    if export_step and not extra and comparison["status"] == "matched":
        report["replay_step"] = dict(sha256=hashlib.sha256(replay).hexdigest(),
                                     step_base64=base64.b64encode(replay).decode("ascii"))
    return report
