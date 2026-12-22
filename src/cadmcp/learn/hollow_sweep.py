"""Continuous axial sweep of a connected annular section with a linear-piece bore."""
from .port_body import _cut, _turned
from .step_pair import _common

EPS = 1e-7


def swept_core(bore, shift):
    """Minimum bore radius seen at every station over the whole translation."""
    if not shift:
        return list(bore)
    # On each interval between original and shifted vertices, the minimum
    # is attained at either window endpoint or at an interior bore station.
    lo, hi = min(0., shift), max(0., shift)
    breaks = sorted({x+d for x, _ in bore for d in (lo, hi)})
    result = []
    for a, b in zip(breaks, breaks[1:]):
        mid = (a+b)/2
        lines = []
        for d in (lo, hi):
            for (x, r), (y, s) in zip(bore, bore[1:]):
                if x+d < mid < y+d:
                    slope = (s-r)/(y-x)
                    lines.append((r+(a-x-d)*slope, slope))
        interior = [r for x, r in bore if x+lo <= mid <= x+hi]
        if interior:
            lines.append((min(interior), 0.))
        if not lines:
            raise ValueError("empty_hollow_sweep_window")
        cuts = [a, b]
        for i, (u, m) in enumerate(lines):
            for v, n in lines[:i]:
                if m != n:
                    x = a+(v-u)/(m-n)
                    if a < x < b:
                        cuts.append(x)
        for x in sorted(cuts):
            r = min(u+(x-a)*m for u, m in lines)
            if result and abs(result[-1][0]-x) <= 1e-10:
                if abs(result[-1][1]-r) > 1e-8:
                    raise ValueError("discontinuous_hollow_sweep")
                continue
            result.append((x, r))
    return result


def sweep_solid(od, bore, shift):
    core = _turned((0, 0, 0), (1, 0, 0), swept_core(bore, shift))
    return _cut(od, core)


def check_path(od, bore, shift, neighbor, host, envelope_overlap, final):
    shape = sweep_solid(od, bore, shift)
    swept = _common(neighbor, shape)
    if swept > envelope_overlap+EPS or swept+EPS < final:
        raise ValueError("inconsistent_hollow_sweep")
    return dict(swept_hollow_overlap_mm3=swept, host_swept_hollow_overlap_mm3=_common(host, shape),
                envelope_false_positive=envelope_overlap > EPS and swept <= EPS)
