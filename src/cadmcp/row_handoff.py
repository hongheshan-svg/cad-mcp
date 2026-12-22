"""Register the station stack, three-point seats and occupied neighbors in transfer coordinates."""
import math

from .learn.step_pair import _bounds, _mounted


def _shares(points, xy):
    # Barycentric coordinates are vertical reaction fractions for a rigid part
    # supported at the three pad centers under gravity alone.
    shares = []
    for i, (x, y) in enumerate(points):
        a, b = points[i-1], points[i-2]

        def area(u, v):
            return (b[0]-a[0])*(v-a[1])-(b[1]-a[1])*(u-a[0])

        shares.append(area(*xy)/area(x, y))
    return shares


def _reactions(board, report, seat):
    row = board.product_row
    masses = report["drive"]["payload"]["products"]
    centers = {v["name"]: v["centroid_mm"] for v in report["product_row"]["measured"]}
    loads = {}
    g = board.drive.moments.gravity_m_s2
    ox, oy = row.datum_xy_mm
    for variant in row.variants:
        reactions = [0., 0., 0.]
        for item in [variant, *row.shared]:
            x, y, _ = centers[item.name]
            fractions = _shares(seat["support"]["plate_xy_mm"], (x-ox, y-oy))
            for i, share in enumerate(fractions):
                reactions[i] += share*g*masses[item.name]["upper_kg"]
        loads[variant.name] = reactions
    return loads


def check_handoff(board, report, direction, stations, datum, fixed, parts, jaws, grips, obstacles, check):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from .learn.step_access import _cylinder
    from .learn.step_scene import EPS
    from .row_rest import _reference
    from .row_transfer import _shift

    row, spec = board.product_row, board.drive.transfer
    layout, = [v for v in report["product_row"]["options"] if v["process_x_along"] == direction]
    seat, rest = layout["rest"], row.rest
    drop = spec.lift.drop_mm
    x, y, z = datum
    low, high = stations[0], stations[-1]
    span = high-low
    # A station's process datum is at world Z=-drop on release. The stack
    # coordinate origin is the lower board underside, not the contact plane.
    base = -drop-seat["process_z_offset_mm"]
    deck = base+board.stack.height_mm
    length, width = layout["length_mm"], layout["width_mm"]
    frame = BRepPrimAPI_MakeBox(gp_Pnt(-length/2, -width/2, base), length, width, board.stack.height_mm).Solid()
    c, s = (0, 1) if direction == "Y" else (1, 0)
    pose = [[c, -s, 0, 0], [s, c, 0, 0], [0, 0, 1, deck]]
    support = _mounted(_reference(rest, seat), pose)
    seated = {"occupied/"+k: _shift(v, -x, -y, -z-drop) for k, v in parts.items()}
    adjacent = {}
    # All relative station separations, in both directions. Identical stations
    # make one check per offset sufficient even with a mix of product variants.
    for i, sx in enumerate(stations[1:], 1):
        for sign in (-1, 1):
            for name, body in [("rest", support), *seated.items()]:
                adjacent[f"{name}@{sign*i:+d}"] = _shift(body, sign*(sx-low))

    # Rests are fixed independent solids, so check the closest pair too.
    check("rest", support, "rest@+1", adjacent["rest@+1"], phase="installation")
    for key, obstacle in obstacles:
        check(key, obstacle, "stack_keepout", frame, phase="installation")
        for sx in stations:
            check(key, obstacle, "rest", _shift(support, sx), phase="installation", station_x_mm=sx)

    def traverse(label, body):
        placed = _shift(body, -x, -y, -z)
        check(label, placed, "stack_keepout", frame, low, high, phase="index", obstacle_in_world=True)
        for name, solid in [("rest", support), *seated.items()]:
            check(label, placed, name, solid, -span, span, phase="index")

    def at_nest(label, placed, a, b, axis, phase, *, intended=False):
        # Contact with the three end faces is intentional. plan_rest verifies
        # the common bottom plane, backed contact areas and zero solid overlap.
        # All non-guide material lies at or below that plane throughout descent.
        if not intended:
            check(label, placed, "rest", support, a, b, axis=axis, phase=phase)
        elif rest.guides:
            for i, point in enumerate(seat["guides"]["guide_xy_mm"]):
                height = rest.guides.projection_above_support_mm
                post = _cylinder((*point, rest.base_thickness_mm+rest.pad_height_mm),
                                 (0, 0, 1), rest.guides.guide_diameter_mm/2, 0, height)
                check(label, placed, f"guide/{i+1}", _mounted(post, pose), a, b, axis=axis, phase=phase)
        for name, solid in adjacent.items():
            check(label, placed, name, solid, a, b, axis=axis, phase=phase)
        for sx in stations:
            check(label, _shift(placed, sx), "stack_keepout", frame, a, b, axis=axis, phase=phase,
                  station_x_mm=sx, obstacle_in_world=True)

    for key, body in fixed.items():
        traverse(key, body)
    for key, body in parts.items():
        at_nest("product/"+key, _shift(body, -x, -y, -z), -drop, 0., 2, "landing",
                intended=key in seat["contact_parts"])
    # screen_lift always ends the exchange empty and open. Do not infer
    # clearance for carrying a part across an occupied row.
    for i, jaw in enumerate(jaws):
        label = "jaw/"+(spec.jaws.negative if not i else spec.jaws.positive).name
        traverse(label, jaw)
        placed = _shift(jaw, -x, -y, -z)
        shifts = {(1-2*i)*v["stroke_mm"][i] for v in grips.values() if not v["issues"]} | {0.}
        for dx in sorted(shifts):
            at_nest(label, _shift(placed, dx), -drop, 0., 2, "closed" if dx else "open")
        for name, solid in seated.items():
            check(label, placed, name, solid, min(shifts), max(shifts), phase="upper_closure")
        for level, phase in ((0., "upper_closure"), (-drop, "nest_closure")):
            at_nest(label, _shift(placed, 0., 0., level), min(shifts), max(shifts), 0, phase)

    high_part = max(_bounds(part)[1][2] for part in seated.values())
    jaw_bottom = min(_bounds(jaw)[0][2] for jaw in jaws)-z
    gap = jaw_bottom-high_part
    return dict(deck_z_mm=deck, stack_base_z_mm=base, station_x_mm=stations,
                contact_z_mm=seat["process_contact_z_mm"]-drop, occupied_top_z_mm=high_part,
                open_jaw_bottom_z_mm=jaw_bottom, overhead_gap_mm=gap,
                sufficient_drop_for_open_jaws_mm=max(0, math.floor(drop+spec.gap_mm+EPS-gap)+1),
                gravity_reactions_at_pad_centers_n=_reactions(board, report, seat),
                pad_centers_local_mm=seat["support"]["plate_xy_mm"], contact_parts=seat["contact_parts"],
                scope="empty_open_index_with_occupied_neighbors", stack_is_keepout=True,
                load_verified=False, production_release=False)
