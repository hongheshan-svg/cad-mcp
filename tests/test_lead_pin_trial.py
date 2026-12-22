import hashlib
import json
from types import SimpleNamespace as NS

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway import lead_pin_trial as trial
from cadmcp.gateway.pitch_design import _encoded
from cadmcp.lead_pin_native import compile_lead_pin


def example():
    dims = dict(length_mm=53., diameter_mm=12., shoulder_span_mm=42., groove_mm=1.1,
                root_diameter_mm=11.5, lead_mm=2.1, tip_diameter_mm=9.8)
    native = compile_lead_pin(**dims, part_no="TEST-PIN-01", material="45", material_density_kg_m3=7850.)
    case = dict(row=0, drive="test", issues=[], throat=dict(passed=True), routes=[dict(index=2, issues=[])])
    return dict(pin_lead=dict(native=native, dimensions=dims, issues=[], proof=dict(same_solid=True, readback=True)),
                issues=["hold"], finger=dict(transition=dict(screened=True, selected=[0, "test", 2], results=[case]),
                                             issues=[], eligible=[0], rows=[dict(routes=[2])],
                                             entry=dict(gauge=dict(row=0, drive="test", readback=True))))


def test_dwell_and_measurement_required():
    data = example()
    q = trial.queue_for(data, "a"*64)
    assert q["plan_sha256"] != trial.queue_for(data, "b"*64)["plan_sha256"]
    req = trial._validate(json.loads(_encoded(q)), "pin", True)
    assert req.rehearse and not req.dry_run and len(req.steps) == 2
    q["steps"][0]["expect"]["volume_tol_mm3"] = 999.
    with pytest.raises(CadError, match="digest"):
        trial._validate(q, "pin", True)
    q.pop("plan_sha256")
    q["plan_sha256"] = hashlib.sha256(_encoded(q)).hexdigest()
    with pytest.raises(CadError, match="steps"):
        trial._validate(q, "pin", True)
    data["finger"]["entry"]["gauge"]["drive"] = "different"
    with pytest.raises(CadError, match="incomplete"):
        trial.queue_for(data, "a"*64)
    data["finger"]["transition"]["screened"] = False
    assert trial.queue_for(data, "a"*64) is None


def test_drawing_needs_same_saved_pdf(tmp_path):
    pytest.importorskip("pypdfium2")
    from test_lead_pin_print import _sheet

    q = trial.queue_for(example(), "a"*64)
    native = q["native"]
    part, sheet = trial._validate(q, "test", True).steps
    master = NS(spec=part.spec)
    drawing = NS(file=tmp_path/"trial.slddrw", spec=sheet.spec, extra={},
                 resolved=NS(notes=native["drawing_preflight"]["notes"]))
    pdf = drawing.file.with_suffix(".pdf")
    raw = _sheet(native)
    pdf.write_bytes(raw)
    inspection = dict(file=str(pdf), sha256=hashlib.sha256(raw).hexdigest())
    result = dict(drawing_pdf=str(pdf), drawing_pdf_inspection=inspection)
    assert trial._drawing(drawing, master, result, native)["pin_print_verified"]
    inspection["sha256"] = "b"*64
    with pytest.raises(CadError, match="changed"):
        trial._drawing(drawing, master, result, native)
    pdf.write_bytes(_sheet(native, fault="tip"))
    inspection["sha256"] = hashlib.sha256(pdf.read_bytes()).hexdigest()
    with pytest.raises(CadError, match="print check"):
        trial._drawing(drawing, master, result, native)


def test_export_saved_pin_requires_the_complete_solid(tmp_path):
    pytest.importorskip("OCP")
    from cadmcp.learn.lead_pin import export_lead_pin

    q = trial.queue_for(example(), "a"*64)
    dims = q["dimensions"].copy()
    path = tmp_path/"trial.sldprt"
    path.write_bytes(b"mock")
    taper = dict(length_mm=2.1, end_diameter_mm=9.8)
    result = dict(file=str(path), measured=dict(saved_part_sha256=hashlib.sha256(b"mock").hexdigest(),
                  shaft_end_tapers=dict(start=taper, end=taper), bbox_bounds_mm=[-6., 6., -6., 6., 0., 53.]))

    def export(saved, kind, destination):
        assert saved == path and kind == "step"
        destination.write_bytes(export_lead_pin(**dims)[0])
        return destination

    adapter = NS(export=export)
    assert trial._part(adapter, None, result, q)["complete_solid_verified"]
    dims["shoulder_span_mm"] = 41.
    with pytest.raises(CadError, match="mismatch"):
        trial._part(adapter, None, result, q)
    taper["end_diameter_mm"] = 9.9
    with pytest.raises(CadError, match="tapers"):
        trial._part(adapter, None, result, q)
