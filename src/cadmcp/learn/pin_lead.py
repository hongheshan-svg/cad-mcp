"""Fit a shorter-radius tip inside the measured two-groove pin envelope."""
import math

from ..pin_lead import compare_leads
from ..traverse_trial import _walls
from .lead_pin import export_lead_pin
from .locator_walls import _items
from .pin_retention import _pin
from .step_change import _difference
from .step_pair import _bounds, _mounted, _read, _volume


def baseline(pin, yz, ring):
    from OCP.TopAbs import TopAbs_FACE

    d, left, right, tips = _pin(pin, yz, ring.shoulder_span_mm, ring.groove_mm, ring.root_diameter_mm)
    bands = sorted(_walls(pin, 0, inner=False), key=lambda row: row[3])
    if abs(sum(tips)-left[4]-right[3]) > 1e-5:
        raise ValueError("pin shoulders are not centered on the ends")
    caps = []
    for x in tips:
        cap, = [(a, b) for a, b in (_bounds(face) for face in _items(pin, TopAbs_FACE, "Face"))
                if max(abs(a[0]-x), abs(b[0]-x)) < 1e-5]
        caps.append(cap[1][1]-cap[0][1])
    return dict(length_mm=tips[1]-tips[0], diameter_mm=d, shoulder_span_mm=ring.shoulder_span_mm,
                groove_mm=ring.groove_mm, root_diameter_mm=ring.root_diameter_mm,
                source_lead_mm=max(bands[0][3]-tips[0], tips[1]-bands[-1][4]),
                source_tip_mm=min(caps), ends_mm=tips, volume_mm3=_volume(pin))


def redesign(spec, pin, yz, emit):
    source = baseline(pin, yz, spec.retainer)
    if spec.fits.pin_mm[0] <= source["root_diameter_mm"] or spec.fits.pin_mm[1] > source["diameter_mm"]+1e-6:
        raise ValueError("pin limits leave no retaining shoulder or exceed registered stock")
    tool, = [t for t in spec.tools if t.name == spec.finger_search.tool]
    result = compare_leads(spec, source, tool)
    if not result["eligible"]:
        return result, None
    row = result["rows"][result["eligible"][0]]
    dims = {k: source[k] for k in ("length_mm", "diameter_mm", "shoulder_span_mm", "groove_mm",
                                   "root_diameter_mm")}
    dims.update(lead_mm=row["lead_mm"], tip_diameter_mm=row["tip_diameter_mm"])
    raw, proof = export_lead_pin(**dims)
    y, z = yz
    frame = [[0., 0., 1., source["ends_mm"][0]], [1., 0., 0., y], [0., 1., 0., z]]
    body = _mounted(_read(raw), frame, copy=False)
    measured = baseline(body, yz, spec.retainer)
    if not (math.isclose(measured["source_lead_mm"], dims["lead_mm"], abs_tol=1e-5)
            and math.isclose(measured["source_tip_mm"], dims["tip_diameter_mm"], abs_tol=1e-5)):
        raise ValueError("wrong lead after registration")
    change = _difference(pin, body)
    lo, hi = source["ends_mm"]
    removed = change["removed"]
    if change["added"]["count"] or removed["truncated"] or any(
            not (r["bounds_mm"][1][0] <= lo+row["lead_mm"]+1e-5 or
                 r["bounds_mm"][0][0] >= hi-row["lead_mm"]-1e-5)
            for r in removed["regions"]):
        raise ValueError("pin revision changes material outside the two leads")
    emit("lead-pin.step", raw)
    result.update(file="lead-pin.step", dimensions=dims, proof=proof, frame=frame, change=change,
                  pending=["ring_strength", "root_radii", "contact_force", "wear", "motion_requalification"])
    return result, body
