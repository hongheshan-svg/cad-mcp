from types import SimpleNamespace

import pytest

from cadmcp.detailing import Dim
from cadmcp.drawing_quality import (
    native_drawing_lengths,
    planned_drawing_lengths,
    verify_drawing_length_bindings,
    verify_drawing_length_measurements,
    verify_relocated_dimension_evidence,
)


def _plan(ref="overall_x", **extra):
    dim = Dim("front", "linear", ref[-1], 30, "30", ref, extra={"deviations": (-.02, 0.0), **extra})
    return planned_drawing_lengths(SimpleNamespace(dims=[dim]))


def _native(**changes):
    return {**dict(name="D1@V", native_id=7, view="V", kind="linear", nominal=True,
                   associative=True, value_mm=30, deviations_mm=[-.02, 0.0]), **changes}


def _read(plan, row):
    bindings = {ref: dict(view="V", role="front", id=7) for ref in plan}
    return native_drawing_lengths(plan, [row], overall_bindings=bindings)


@pytest.mark.parametrize("ref", ["overall_x", "overall_y", "overall_z"])
def test_signed_extents_are_bound_to_native_readback(ref):
    plan = _plan(ref)
    assert plan == {ref: dict(view="front", value_mm=30, deviations_mm=[-.02, 0.0])}
    native = _native()
    measurements = _read(plan, native)
    assert measurements[0]["native_id"] == 7
    assert measurements[0]["deviations_mm"] == [-.02, 0.0]
    assert measurements[0]["deviations_mm"] is not plan[ref]["deviations_mm"]
    native["deviations_mm"][1] = .04
    verify_drawing_length_measurements(plan, measurements)
    with pytest.raises(ValueError, match="binding"):
        verify_drawing_length_bindings(plan, measurements, [dict(measurements[0], native_id=8)])


@pytest.mark.parametrize("bad", [None, [], [-.02], [-.02, 0.0, .01], (-.02, 0.0), [0.0, -.02],
                                 [0.0, 0.0], [-.02, False], [-.02, 0], [-.02, "0"], [-.02, float("nan")],
                                 [-float("inf"), 0.0], [-.02, float("inf")], [-.02, .001]])
def test_reject_bad_or_altered_deviations_in_readback_and_archive(bad):
    plan = _plan()
    measurement, = _read(plan, _native())
    with pytest.raises(ValueError):
        _read(plan, _native(deviations_mm=bad))
    with pytest.raises(ValueError):
        verify_drawing_length_measurements(plan, [dict(measurement, deviations_mm=bad)])
    plan["overall_x"]["deviations_mm"] = bad
    with pytest.raises(ValueError):
        _read(plan, _native())
    with pytest.raises(ValueError):
        verify_drawing_length_measurements(plan, [measurement])


@pytest.mark.parametrize("missing", ["native_id", "deviations_mm"])
def test_required_extent_evidence(missing):
    plan = _plan()
    native = _native(ref="overall_x")
    measurement, = native_drawing_lengths(plan, [native])
    del native[missing], measurement[missing]
    with pytest.raises(ValueError):
        native_drawing_lengths(plan, [native])
    with pytest.raises(ValueError):
        verify_drawing_length_measurements(plan, [measurement])


def test_deviation_scope_and_conflicting_tolerances():
    assert "deviations_mm" not in _plan("step1_len")["step1_len"]
    with pytest.raises(ValueError):
        _plan(plus_minus_mm=.02)
    with pytest.raises(ValueError):
        _read(_plan(), _native(plus_minus_mm=.02))
    with pytest.raises(ValueError):
        _read({"overall_x": dict(view="front", value_mm=30)}, _native())
    with pytest.raises(ValueError):
        native_drawing_lengths({"step1_len": _plan()["overall_x"]}, [_native(ref="step1_len")])


@pytest.mark.parametrize("limits", [(-30.0, 0.0), (-.0200001, 0.0), (-.02, False), (0.0, 0.0)])
def test_invalid_limits_cannot_be_accepted_even_if_readback_matches(limits):
    with pytest.raises(ValueError):
        _plan(deviations=limits)
    plan = _plan()
    plan["overall_x"]["deviations_mm"] = list(limits)
    with pytest.raises(ValueError):
        _read(plan, _native(deviations_mm=list(limits)))


def test_relocated_plan_must_not_replace_zero_deviation_with_false():
    proof = dict(planned_lengths=_plan(), measurements=_read(_plan(), _native()), pdf_sha256="pdf",
                 spec_sha256="spec", external_native_sha256={}, native_sha256={})
    altered = dict(proof, planned_lengths=_plan())
    altered["planned_lengths"]["overall_x"]["deviations_mm"][1] = False
    with pytest.raises(ValueError):
        verify_relocated_dimension_evidence({"part": proof}, {"part": altered}, {})
