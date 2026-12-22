"""Cut and independently recover two exterior notches in a single carrier."""
from hashlib import sha256
import math

from ..stepped_joint import _numbers
from .bench_export import _roundtrip
from .channel_export import _solid
from .pad_support import _area, _boolean
from .slot_bridge import _box
from .step_change import _cut_shape, _cut_solids, _describe, _difference
from .step_pair import _common, _overlap, _read, _require_solid, _volume


def _boxes(boxes):
    if not isinstance(boxes, (tuple, list)) or len(boxes) != 2:
        raise ValueError("expected exactly two pocket boxes")
    pairs = []
    for box in boxes:
        if not isinstance(box, (tuple, list)) or len(box) != 2:
            raise ValueError("expected lower and upper pocket corners")
        lo, hi = (tuple(_numbers(p, 3)) for p in box)
        if any(a >= b for a, b in zip(lo, hi)):
            raise ValueError("expected positive pocket dimensions")
        pairs.append((lo, hi))
    (a, b), (c, d) = pairs
    if not any(b[i] < c[i] or d[i] < a[i] for i in range(3)):
        raise ValueError("pocket boxes must be disjoint")
    return pairs


def _balance(actual, target):
    if not (actual > 0 and target > 0 and math.isclose(actual, target, abs_tol=1e-6, rel_tol=1e-8)):
        raise ValueError("inconsistent pocket material balance")


def _trial(carrier, boxes):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepClass3d import BRepClass3d
    from OCP.TopoDS import TopoDS

    original = _volume(_require_solid(carrier))
    shell = BRepClass3d.OuterShell_s(TopoDS.Solid(carrier))
    if shell.IsNull():
        raise ValueError("cannot identify exterior of carrier")
    body, before = carrier, original
    pockets, targets = [], []
    for i, (lo, hi) in enumerate(_boxes(boxes), 1):
        tool = _box(*(v for pair in zip(lo, hi) for v in pair))
        # Register the intended chip against the untouched stock. Outer-shell
        # area establishes an actual opening, including on a recessed face.
        volume, region = _overlap(carrier, tool)
        if not volume:
            raise ValueError(f"pocket {i} removes no material")
        chip = _solid(region)
        opening = _area(_boolean(BRepAlgoAPI_Common(shell, chip)))
        if not opening:
            raise ValueError(f"pocket {i} does not open to the exterior")
        body = _solid(_cut_shape(body, tool))
        after = _volume(body)
        _balance(before-after, volume)
        pockets.append(dict(index=i, box_mm=[lo, hi], exterior_area_mm2=opening,
                            before_mm3=before, after_mm3=after, **_describe(chip)))
        targets.append((tool, chip))
        before = after

    _, raw = _roundtrip({"Carrier": body}, max_bytes=8 << 20)
    saved = _read(raw)
    if not _difference(body, saved)["same_solid"]:
        raise ValueError("carrier STEP changed on readback")
    if _cut_solids(saved, carrier):
        raise ValueError("carrier STEP contains added material")
    losses = _cut_solids(carrier, saved)
    if len(losses) != 2:
        raise ValueError("expected two connected, separate removed solids")
    for row, (tool, chip) in zip(pockets, targets, strict=True):
        if _common(saved, tool):
            raise ValueError(f"incomplete cut in pocket {row['index']}")
        # The STEP Boolean traversal has no side order. Bind by material in
        # the original coordinates, including for equal-volume opposite cuts.
        for j, loss in enumerate(losses):
            if _difference(chip, loss)["same_solid"]:
                measured = _volume(losses.pop(j))
                _balance(measured, row["volume_mm3"])
                row.update(removed_mm3=measured, connected=True, same_solid=True)
                break
        else:
            raise ValueError(f"unexpected removed material in pocket {row['index']}")
    removed = math.fsum(p["removed_mm3"] for p in pockets)
    final = _volume(saved)
    _balance(original-final, removed)
    return saved, raw, dict(passed=True, sha256=sha256(raw).hexdigest(), solid_count=1, pockets=pockets,
                            original_mm3=original, removed_mm3=removed, volume_mm3=final,
                            balance_error_mm3=original-final-removed, roundtrip_same_solid=True,
                            native_verified=False, production_release=False, motion_authorized=False)


def pocket_trial(carrier, boxes) -> tuple[object, bytes, dict]:
    """The supplied solid and the two axis-aligned boxes use the same frame, in mm."""
    try:
        return _trial(carrier, boxes)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"cannot verify carrier pocket trial: {type(exc).__name__}") from exc
