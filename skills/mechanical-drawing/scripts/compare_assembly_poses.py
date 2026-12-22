"""Compare two saved assembly poses using native rigid transforms in mm."""

import argparse
import json
import math
from pathlib import Path

from cadmcp.ir.assembly_resolve import apply, invert_rigid, matmul


def vector(raw, length, name):
    if not isinstance(raw, list) or len(raw) != length or any(type(v) not in (int, float) or not math.isfinite(v) for v in raw):
        raise ValueError(f'{name} must contain {length} finite numbers')
    return tuple(raw)


def rigid(raw, name):
    if not isinstance(raw, list) or len(raw) != 4:
        raise ValueError(f'{name} must be a 4×4 transform')
    rows = [vector(row, 4, name) for row in raw]
    if rows[3] != (0, 0, 0, 1):
        raise ValueError(f'{name} has an invalid homogeneous row')
    axes = [row[:3] for row in rows[:3]]
    for i, axis in enumerate(axes):
        for j, other in enumerate(axes):
            if not math.isclose(math.sumprod(axis, other), float(i == j), rel_tol=0, abs_tol=1e-6):
                raise ValueError(f'{name} must have orthonormal axes')
    a, b, c = axes
    cross = (b[1] * c[2] - b[2] * c[1], b[2] * c[0] - b[0] * c[2], b[0] * c[1] - b[1] * c[0])
    if not math.isclose(math.sumprod(a, cross), 1, abs_tol=1e-6):
        raise ValueError(f'{name} must have right-handed axes')
    return [list(row) for row in rows]


def relative(data, name):
    configuration = data['configuration']
    if not isinstance(configuration, str) or not configuration.strip():
        raise ValueError(f'{name} configuration is required')
    moving = rigid(data['moving_transform_mm'], f'{name} moving transform')
    reference = rigid(data['reference_transform_mm'], f'{name} reference transform')
    return configuration, matmul(invert_rigid(reference), moving)


def compare(data):
    start, a = relative(data['start'], 'start')
    end, b = relative(data['end'], 'end')
    if start.casefold() == end.casefold():
        raise ValueError('Use two distinct saved configurations')
    axis = vector(data['reference_axis'], 3, 'reference axis')
    length = math.hypot(*axis)
    if length == 0:
        raise ValueError('Reference axis must have a direction')
    axis = tuple(value / length for value in axis)
    point = vector(data['moving_work_point_mm'], 3, 'moving local work point')
    first, last = apply(a, point), apply(b, point)
    delta = tuple(y - x for x, y in zip(first, last, strict=True))
    axial = math.sumprod(delta, axis)
    lateral = math.hypot(*(d - axial * u for d, u in zip(delta, axis, strict=True)))
    trace = sum(a[i][j] * b[i][j] for i in range(3) for j in range(3))
    rotation = math.degrees(math.acos(max(-1, min(1, (trace - 1) / 2))))
    return {'start_configuration': start, 'end_configuration': end, 'work_point_start_mm': first,
            'work_point_end_mm': last, 'axial_travel_mm': axial, 'lateral_travel_mm': lateral,
            'relative_rotation_deg': rotation, 'coincident_work_point': math.dist(first, last) <= 1e-6}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('poses', type=Path, help='JSON measured from two configurations of the same assembly')
    source = parser.parse_args().poses
    try:
        proof = compare(json.loads(source.read_text(encoding='utf-8-sig')))
    except (KeyError, ValueError, TypeError, OverflowError) as exc:
        parser.error(str(exc))
    print(json.dumps(proof, ensure_ascii=True, indent=2))
