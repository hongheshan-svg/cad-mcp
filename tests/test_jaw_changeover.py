"""Cross-substitution of two seated tools with the same drive opening."""
import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.jaw_fit import _expected_finger, design_jaws
from cadmcp.jaw_pickup import _q
from test_jaw_fit import drive
from test_jaw_land import ribbed, setup
from test_jaw_pickup import box, study


def inputs():
    trials = []
    for name, spec, digest in [("flat", study(), "2"), ("narrow", setup(), "3")]:
        ref = dict(spec.drive.model_dump(), native="StepJaw.SLDPRT", native_sha256=digest*64)
        record = dict(finger=ref, structure="s.json", structure_sha256="b"*64,
                      interference="i.json", interference_sha256="c"*64,
                      configuration="Main", assembly_sha256="a"*64)
        trials.append(dict(spec.model_dump(), part_no=name, readback=record))
    return dict(basis="two tools", trials=trials, position_error_mm=.01, length_error_mm=.1)


def loaded(req, drive, work):
    report = design_jaws(req, drive, products={"case": work})
    root = dict(path=[], definition="trial.SLDASM|Main")
    digests = {"trial.SLDASM": "a"*64, "driver.SLDPRT": "0"*64,
               "StepJaw.SLDPRT": req.readback.finger.native_sha256}
    rows, locations = [root], []
    for item in report["trial"]["assembly"]["components"]:
        place = item["place"]
        pose = matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))
        file = "driver.SLDPRT" if item["id"] == "Drive" else "StepJaw.SLDPRT"
        row = dict(path=[item["id"]], definition=file+"|Default")
        rows.append(row)
        locations.append(dict(row, matrix_mm=pose))
    snapshot = dict(ok=True, suppressed=[], configuration="Main", native=rows,
                    locations=locations, native_sha256=digests)
    check = dict(ok=True, file="trial.SLDASM", native_sha256=digests, method="exact",
                 references=["StepJaw.SLDPRT", "driver.SLDPRT"], count=0, interferences=[],
                 unconfirmed_interferences=[])
    finger = _expected_finger(report["parameters"])
    return drive, finger, work, dict(structure=snapshot, interference=check)
