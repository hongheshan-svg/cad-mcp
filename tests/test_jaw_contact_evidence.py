"""Contact loads must use the correct final files and interference pose."""
from copy import deepcopy

import pytest

from cadmcp.jaw_contact import verify_contact
from test_jaw_contact import fixture
from test_jaw_fit import drive
from test_jaw_load import _run, _setup


def test_swapped_native_and_mass_roles_cannot_pass_on_a_matching_file_set(drive):
    args, loads = _setup(drive)
    capture = args[0].contact.readback
    product, finger = capture.product, capture.finger
    product.native, finger.native = finger.native, product.native
    product.native_sha256, finger.native_sha256 = finger.native_sha256, product.native_sha256
    loads["product"]["sha256"] = product.native_sha256
    loads["finger"]["sha256"] = finger.native_sha256
    with pytest.raises(ValueError, match="registered contact files"):
        _run(args, loads)
    assert "grip_review" not in args[1]


def test_original_gripper_cannot_also_claim_the_shifted_step_and_mass(drive):
    args, loads = _setup(drive)
    original = args[0].drive.native_sha256
    args[0].contact.readback.drive.native_sha256 = original
    loads["drive"]["sha256"] = original
    for record in args[-1].values():
        record["native_sha256"]["ContactDrive.SLDPRT"] = original
    with pytest.raises(ValueError, match="distinct original drive"):
        _run(args, loads)
    assert "grip_review" not in args[1]


def test_workspace_bom_update_can_use_a_fresh_native_revision_and_step(drive):
    args, loads = _setup(drive)
    product = args[0].contact.readback.product
    product.native = "work/part.SLDPRT"
    product.native_sha256 = loads["product"]["sha256"] = "e"*64
    product.sha256 = "f"*64
    for record in args[-1].values():
        record["native_sha256"]["part.SLDPRT"] = product.native_sha256
    assert _run(args, loads)["selected"] == "a"


def _with_pose(drive):
    args = fixture(drive)
    structure, check = args[-1]["structure"], args[-1]["interference"]
    occurrences, parts, frames = {}, {}, {}
    for row in structure["locations"]:
        name, = row["path"]
        file, config = row["definition"].rsplit("|", 1)
        occurrences[name] = dict(file=file, configuration=config)
        parts[name] = dict(sha256=structure["native_sha256"][file], configuration=config)
        frames[name] = deepcopy(row["matrix_mm"])
    check.update(assembly_configuration=structure["configuration"], occurrences=occurrences,
                 slot_observation=dict(name="trial", method="exact", parts=parts, transforms_mm=frames,
                                       count=0, hits=[], unconfirmed_count=0))
    return args


def test_same_interference_pose_accepted(drive):
    args = _with_pose(drive)
    verify_contact(*args)
    assert args[1]["contact_readback"]["matched"]


@pytest.mark.parametrize("fault", ["partial", "configuration", "identity", "position"])
def test_zero_interferences_cannot_mask_another_capture(drive, fault):
    args = _with_pose(drive)
    check = args[-1]["interference"]
    if fault == "partial":
        del check["slot_observation"]
    elif fault == "configuration":
        check["assembly_configuration"] = "Parked"
    elif fault == "identity":
        check["slot_observation"]["parts"]["Product"]["sha256"] = "b"*64
    else:
        check["slot_observation"]["transforms_mm"]["Minus"][1][3] -= .1
    with pytest.raises(ValueError, match="interference"):
        verify_contact(*args)
