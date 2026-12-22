"""Stage an inspection-only gripper with translated sliders, never edit its source."""
import math
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from ...changeset import _sha256
from ...jaw_fit import EPS
from .cylinder_poses import _move, _read, _solids, _validate_changed


def _finite(x):
    return type(x) in (float, int) and math.isfinite(x)


def _body_moves(bodies, inventory):
    names = [b["name"] for b in inventory]
    if (len(bodies) != 3 or len(names) != 3 or any(not isinstance(n, str) or not n.strip() for n in names)
            or len(set(names)) != 3):
        raise ValueError("expected three distinct gripper bodies")
    for row in (*bodies, *inventory):
        box = row["box_mm"]
        if len(box) != 6 or not all(map(_finite, box)) or any(box[i] >= box[i+3] for i in range(3)):
            raise ValueError("invalid gripper body bounds")
    moves = {}
    for row in bodies:
        candidates = [b["name"] for b in inventory
                      if all(abs(a-c) <= 1e-5 for a, c in zip(row["box_mm"], b["box_mm"], strict=True))]
        if len(candidates) != 1 or candidates[0] in moves:
            raise ValueError("ambiguous or missing gripper body in native part")
        dy = row["dy_mm"]
        # Both plans use jaw_fit._interface: sliders lie on their own side of Y=0.
        if (not _finite(dy) or (dy < 0 and row["box_mm"][4] > EPS)
                or (dy > 0 and row["box_mm"][1] < -EPS)):
            raise ValueError("expected an outward translation of each gripper slider")
        moves[candidates[0]] = dy
    low, mid, high = sorted(moves.values())
    if mid != 0 or not 0 < high == -low:
        raise ValueError("expected symmetric slider translations and one stationary body")
    return moves


def build_contact_drive(adapter, source, destination, plan):
    """Internal use with a newly computed drive_copy plan and local staged siblings."""
    config = plan["configuration"]
    digest = plan["source_sha256"]
    if (source.parent.resolve() != destination.parent.resolve() or source.suffix.lower() != ".sldprt"
            or destination.name != "ContactDrive.SLDPRT" or _sha256(source) != digest):
        raise ValueError("gripper source or staging location mismatch")
    if os.path.lexists(destination):
        raise FileExistsError(destination)
    with TemporaryDirectory(dir=destination.parent, prefix=".jaw-") as folder:
        staged = Path(folder) / destination.name
        result = _stage(adapter, source, staged, config, digest, plan["bodies"])
        # Publish only the verified bytes, with exclusive creation even on a race.
        if os.name == "nt":
            staged.rename(destination)  # Windows rename fails if the target exists.
        else:
            os.link(staged, destination)
        return result


def _clean(ex):
    if ex.model.GetSaveFlag() is not False:
        raise ValueError("unexpected unsaved gripper changes")


def _stage(adapter, source, destination, config, digest, bodies):
    with source.open("rb") as src, destination.open("xb") as dest:
        shutil.copyfileobj(src, dest)
    if _sha256(destination) != digest:
        raise ValueError("gripper copy mismatch")
    with adapter._close_opened_documents(), adapter._native_document(
            destination, readonly=False, configuration=config) as ex:
        before = previous = _read(ex, _solids(ex, config))
        moves = _body_moves(bodies, before)
        shifts = {name: [0., dy, 0.] for name, dy in moves.items() if dy}
        _validate_changed(before, before, set(), [0., 0., 0.])
        for name, vector in shifts.items():
            _move(ex, _solids(ex, config), {name}, vector)
            rows = _read(ex, _solids(ex, config))
            _validate_changed(previous, rows, {name}, vector)
            previous = rows
        if _sha256(source) != digest or Path(ex.model.GetPathName()).resolve() != destination.resolve():
            raise ValueError("gripper source or working path changed before save")
        ex.op_save_document()
        _clean(ex)
    saved = _sha256(destination)
    if saved == digest:
        raise ValueError("gripper translations were not saved")
    with adapter._close_opened_documents(), adapter._native_document(
            destination, readonly=True, configuration=config) as ex:
        after = _read(ex, _solids(ex, config))
        _validate_changed(previous, after, set(), [0., 0., 0.])
        # Do not accumulate the per-feature tolerances across moves and reopen.
        _validate_changed(before, after, set(shifts), [0., 0., 0.], shifts=shifts)
        _clean(ex)
    if _sha256(source) != digest or _sha256(destination) != saved:
        raise ValueError("gripper source or saved copy changed during readback")
    return dict(before=before, after=after, moves=moves, sha256=saved,
                production_release=False, motion_authorized=False)
