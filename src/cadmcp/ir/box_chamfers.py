"""Equal 45° edge cuts made together on rectangular stock."""
from collections import defaultdict
from itertools import combinations, product
import math


def edge_keys(limits, points):
    keys = set()
    for point in points:
        edge = tuple((i, side) for i, ends in enumerate(limits)
                     for side, x in enumerate(ends) if abs(point[i]-x) < 1e-7)
        if len(edge) != 2 or edge in keys:
            raise ValueError("ambiguous box edge")
        free = 3-sum(i for i, _ in edge)
        if abs(point[free]-sum(limits[free])/2) > 1e-7:
            raise ValueError("expected box edge midpoint")
        keys.add(edge)
    return keys


def box_chamfers(limits, edges, c):
    """Return the clipped face polygons and union volume of the removed wedges."""
    if not edges or not 0 < 2*c < min(b-a for a, b in limits)-1e-6:
        raise ValueError("chamfers must stay inside their respective half-spans")
    removed = sum((limits[k][1]-limits[k][0])*c*c/2
                  for (i, _), (j, _) in edges for k in [3-i-j])
    faces = defaultdict(list)
    for corner in product((0, 1), repeat=3):
        sides = tuple(enumerate(corner))
        cuts = [e for e in combinations(sides, 2) if e in edges]
        # Each pair of wedges shares integral_0^c (c-x)^2 dx. The three-way
        # intersection x+y,y+z,z+x <= c has volume c^3/4.
        removed -= math.comb(len(cuts), 2)*c**3/3
        if len(cuts) == 3:
            removed += c**3/4
        # Extreme points of x_i+x_j >= c in inward corner coordinates.
        # Binary solutions are vertices only when every moved axis is tight.
        offsets = list(product((0., c), repeat=3))
        if len(cuts) == 3:
            offsets.append((c/2,)*3)
        for d in offsets:
            if any(d[i]+d[j] < c for (i, _), (j, _) in cuts):
                continue
            tight = [e for e in cuts if d[e[0][0]]+d[e[1][0]] == c]
            if any(d[i] and not any(s in e for e in tight) for i, s in enumerate(sides)):
                continue
            point = tuple(limits[i][v]+(1-2*v)*d[i] for i, v in sides)
            for side in sides:
                if d[side[0]] == 0:
                    faces[(side,)].append(point)
            for edge in tight:
                faces[edge].append(point)
    for face, points in faces.items():
        # Drop one coordinate with nonzero normal, then sort the convex polygon.
        i, j = sorted({0, 1, 2}-{face[0][0]})
        x, y = (sum(p[k] for p in points)/len(points) for k in (i, j))
        points.sort(key=lambda p: math.atan2(p[j]-y, p[i]-x))
    return faces, removed
