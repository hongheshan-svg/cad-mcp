"""An assembly's placed SW bodies must agree with the local exports used for transfer."""
import pytest

from cadmcp.ir.assembly_resolve import invert_rigid, matmul, rotate_xyz, translate
from cadmcp.jaw_contact import verify_contact
from cadmcp.jaw_fit import design_jaws
from cadmcp.jaw_route import JawRoute
from cadmcp.learn.step_pair import _bounds, _mounted
from test_jaw_contact import fixture, records
from test_jaw_fit import drive
from test_jaw_pickup import box
from test_jaw_route import route


def _capture(drive, *, rotated=False):
    args = fixture(drive)
    req = args[0]
    req.contact.route = JawRoute(**route())
    if rotated:
        pose = matmul(translate(-41, 0, 2), rotate_xyz(0, 0, -90))
        req.pickup.products["case"].drive_from_product_mm = tuple(map(tuple, pose))
        part = _mounted(args[5], invert_rigid(pose)[:3])
        args[1] = design_jaws(req, drive, products={"case": part})
        args[5] = args[6] = part
        args[-1] = records(args[1])
    structure = args[-1]["structure"]
    geometry = dict(Drive=args[3][::-1], Minus=[args[4]], Plus=[args[4]], Product=[args[5]])
    bounds = structure["part_bounds_mm"] = {}
    for row in structure["locations"]:
        key, = row["path"]
        bounds[key] = [list(sum(_bounds(_mounted(s, row["matrix_mm"][:3])), ())) for s in geometry[key]]
    return args


def _review(args):
    verify_contact(*args, obstacles={"stop": box(0, 0, 0, 2, 2, 2)})


def test_rotated_product_and_reordered_drive_match_by_placed_solid(drive):
    args = _capture(drive, rotated=True)
    structure = args[-1]["structure"]
    # SW occurrence names need not be the proposal's role identifiers.
    for row in [*structure["locations"], *structure["native"]]:
        if row["path"]:
            row["path"] = [row["path"][0]+"-1"]
    structure["part_bounds_mm"] = {k+"-1": v for k, v in structure["part_bounds_mm"].items()}
    _review(args)
    assert args[1]["contact_readback"]["matched"]
    assert args[1]["route_review"]["clear_indices"] == [3, 4]


@pytest.mark.parametrize("fault", ["slider", "swapped", "product", "missing", "duplicate", "nan", "dirty", "part_root"])
def test_inconsistent_saved_contact_cannot_clear_a_loaded_path(drive, fault):
    args = _capture(drive)
    structure = args[-1]["structure"]
    bounds = structure["part_bounds_mm"]
    if fault == "slider":
        for i in (1, 4):
            bounds["Drive"][0][i] -= .5
    elif fault == "swapped":
        bounds["Minus"], bounds["Plus"] = bounds["Plus"], bounds["Minus"]
    elif fault == "product":
        bounds["Product"][0][0] -= 2.
    elif fault == "missing":
        del bounds["Product"]
    elif fault == "duplicate":
        bounds["Drive"][2] = bounds["Drive"][0]
    elif fault == "nan":
        bounds["Minus"][0][0] = float("nan")
    elif fault == "dirty":
        structure["subassembly_save_flags"] = [["Drive"]]
    else:
        structure["native"][0]["definition"] = "trial.SLDPRT|Main"
        hashes = structure["native_sha256"]
        hashes["trial.SLDPRT"] = hashes.pop("trial.SLDASM")
        args[-1]["interference"]["file"] = "trial.SLDPRT"
    with pytest.raises(ValueError, match="bounds|body|assembly"):
        _review(args)
    assert "route_review" not in args[1] and "contact_readback" not in args[1]
