"""Infer a trial gauge for a coaxial double-hex coupler from oriented samples."""
import math

_EPS = 1e-4


def _circle(pts):
    angles = sorted(math.atan2(y, x) for x, y, z in pts)
    return len(angles) >= 12 and max(b-a for a, b in zip(angles, angles[1:]+[angles[0]+math.tau])) < .7


def _radii(pts):
    return [math.hypot(x, y) for x, y, z in pts]


def _neck(pts, normals):
    r = math.hypot(*pts[0][:2])
    if r <= _EPS or any(math.dist(pt[:2], [r*u, r*v]) > _EPS or abs(w) > 1e-5
                        for pt, (u, v, w) in zip(pts, normals, strict=True)):
        return None
    lo, hi = min(p[2] for p in pts), max(p[2] for p in pts)
    if hi-lo <= _EPS or not all(_circle([p for p in pts if abs(p[2]-z) <= _EPS]) for z in (lo, hi)):
        return None
    return r, lo, hi


def _land(pts, normals, z, sign, neck):
    if (any(abs(p[2]-z) > _EPS for p in pts)
            or any(math.dist(n, (0, 0, sign)) > 1e-5 for n in normals)):
        return None
    radii = _radii(pts)
    outer = max(radii)
    if outer-neck <= _EPS or any(min(abs(r-neck), abs(r-outer)) > _EPS for r in radii):
        return None
    if all(_circle([p for p, r in zip(pts, radii) if abs(r-limit) <= _EPS]) for limit in (neck, outer)):
        return outer


def _band(faces, neck, z, sign, end):
    lands = [r for pts, ns in faces if (r := _land(pts, ns, z, sign, neck)) is not None]
    if len(lands) != 1 or (z-end)*sign <= _EPS:
        raise ValueError("missing or ambiguous inward-facing shoulder annulus")
    flat, = lands
    radius = flat/math.cos(math.pi/6)
    angles = []
    for pts, ns in faces:
        u, v, w = ns[0]
        if (abs(w) > 1e-5 or any(math.dist(n, ns[0]) > 1e-5 for n in ns)
                or any(abs(x*u+y*v-flat) > _EPS for x, y, _ in pts)):
            continue
        zs = [p[2] for p in pts]
        if min(abs(a-z) for a in zs) > _EPS or min(abs(a-end) for a in zs) > _EPS:
            continue
        if abs(max(_radii(pts))-radius) > _EPS:
            raise ValueError("unconfirmed hex corner")
        angles.append(math.atan2(v, u))
    angles.sort()
    if len(angles) != 6 or any(abs(b-a-math.pi/3) > 1e-5
                               for a, b in zip(angles, angles[1:]+[angles[0]+math.tau])):
        raise ValueError("expected six matching shoulder flats")
    for pts, _ in faces:
        for x, y, a in pts:
            if (a-z)*sign <= _EPS and any(x*math.cos(t)+y*math.sin(t) > flat+_EPS for t in angles):
                raise ValueError("sample outside shoulder hexagon")
    return dict(thickness_mm=round(abs(z-end), 5), land_diameter_mm=round(2*flat, 5),
                diameter_mm=math.ceil(2*radius*1000)/1000)


def coupler_profile(faces, joint=None):
    """Only the local +Z model convention. Geometry is a hypothesis pending native checks."""
    necks = [r for pts, ns in faces if (r := _neck(pts, ns)) is not None]
    if len(necks) != 1:
        raise ValueError("expected one coaxial external neck")
    r, lo, hi = necks[0]
    zs = [p[2] for pts, _ in faces for p in pts]
    if any(lo+_EPS < z < hi-_EPS and math.hypot(x, y) > r+_EPS
           for pts, _ in faces for x, y, z in pts):
        raise ValueError("display intrusion into neck window")
    profile = dict(neck_diameter_mm=round(2*r, 5), window_mm=[round(lo, 5), round(hi, 5)],
                   lower=_band(faces, r, lo, 1, min(zs)), upper=_band(faces, r, hi, -1, max(zs)))
    result = dict(scope="display_samples_local_z_trial_only", trial=profile, face_samples=len(faces),
                  configuration_verified=False, native_geometry_verified=False,
                  purchase_authorized=False, production_release=False, motion_authorized=False)
    if joint:
        issues = []
        if joint.neck_diameter_mm+_EPS < profile["neck_diameter_mm"]:
            issues.append("neck_diameter_mm")
        if joint.window_mm[0] < lo-_EPS or joint.window_mm[1] > hi+_EPS:
            issues.append("window_mm")
        if not joint.shoulders:
            issues.append("shoulders_missing")
        else:
            for name in ("lower", "upper"):
                band = getattr(joint.shoulders, name)
                for field in ("diameter_mm", "thickness_mm", "land_diameter_mm"):
                    delta = getattr(band, field)-profile[name][field]
                    if (delta if field == "land_diameter_mm" else -delta) > _EPS:
                        issues.append(name+"."+field)
        result.update(underestimated_risks=issues, identity=joint.identity.review() if joint.identity else None)
    return result
