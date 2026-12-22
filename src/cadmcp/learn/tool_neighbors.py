"""Screen each installed driver against registered external solids in stack coordinates."""
from decimal import Decimal

from ..slot_layout import _d
from ..socket_sweep import swept_profile
from .stack_access import _hit
from .step_access import _cylinder
from .step_scene import EPS, _enclosing_box, _near


def _continuation(bands, reach):
    """Translate the whole profile outwards. A wider band can cover a narrower one."""
    widest = 0
    for index, band in enumerate(bands):
        diameter = band["diameter_mm"]
        if diameter <= widest:
            continue
        widest = diameter
        # Fill any neck traversed by the head before it reaches the handle's
        # swept region. Extending only the final segment would miss this.
        stop = min((b["start_mm"] for b in bands[index+1:] if b["diameter_mm"] > diameter),
                   default=reach)
        if band["end_mm"] < min(stop, reach):
            yield index, band["end_mm"], min(stop, reach)


def _test_bands(sites, bands, shapes, bounds, planes=None):
    hits = []
    exact = pairs = 0
    for i, site in enumerate(sites):
        sign = -site.inward[2]
        if abs(sign) != 1 or any(site.inward[:2]):
            raise ValueError("expected stack normals along ±Z")
        x, y, z = site.entry_mm
        origin = (x, y, z+sign*site.web_mm)
        if planes is None:
            spans = ((j, b["start_mm"], b["end_mm"]) for j, b in enumerate(bands))
        else:
            spans = _continuation(bands, (planes[site.plate]-origin[2])*sign)
        for index, start, end in spans:
            probe = _cylinder(origin, (0, 0, sign), bands[index]["diameter_mm"]/2, start, end)
            box = _enclosing_box(probe)
            pairs += len(bounds)
            for name, other in bounds.items():
                if not _near(box, other):
                    continue
                exact += 1
                hit = _hit(probe, shapes[name], origin[2], sign)
                if hit["status"] != "separated":
                    hits.append(dict(site=i, plate=site.plate, tap=site.tap, shoulder_mm=origin,
                                     band=index, neighbor=name, **hit))
    return dict(hits=hits, exact_checks=exact, pairs_checked=pairs, sites_checked=len(sites))


def screen_neighbors(scene, shapes, request, screws, sites, candidates):
    if shapes is None or set(shapes.sources) != {n.id for n in scene.neighbors}:
        raise ValueError("missing registered tool neighbors")
    if screws.head_height_mm <= screws.recess_allowance_mm:
        raise ValueError("head position uncertainty exceeds head height")
    # Load and verify every source even when no driver survives the seat.
    bounds = {name: _enclosing_box(shapes[name]) for name in shapes.sources}
    error = _d(scene.position_error_mm)
    radial = _d(screws.radial_allowance_mm) + _d(request.centering_mm) + error
    axial = _d(request.passage_gap_mm) + error
    planes = {"Lower": min(b[0][2] for b in bounds.values())-float(axial)-4*EPS,
              "Upper": max(b[1][2] for b in bounds.values())+float(axial)+4*EPS}
    trials = []
    for driver in request.drivers:
        if driver.code not in candidates:
            continue
        profile = swept_profile(request, driver, head_height_mm=screws.head_height_mm,
                                face_error_mm=screws.recess_allowance_mm, offset_mm=radial)
        if not profile:
            raise ValueError("empty removal sweep")
        # Pad both ends of each band, including internal changes in diameter.
        bands = []
        start = Decimal(0)
        for end, diameter in profile:
            bands.append(dict(start_mm=float(start-axial), end_mm=float(end+axial),
                              diameter_mm=float(diameter)))
            start = end
        stroke = _test_bands(sites, bands, shapes, bounds)
        extra = None if stroke["hits"] else _test_bands(sites, bands, shapes, bounds, planes)
        trials.append(dict(code=driver.code, clear=extra is not None and not extra["hits"],
                           bands=bands, stroke_clear=not stroke["hits"], **stroke, continuation=extra))
    return dict(trials=trials, neighbor_count=len(bounds), exit_planes_z_mm=planes, geometry_only=True,
                coverage_verified=False, production_release=False, purchase_authorized=False)
