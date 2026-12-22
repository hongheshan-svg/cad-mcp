from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.executor import SwExecutor
from cadmcp.learn.records import from_native


def inspect(case):
    config = NS(Name="State")
    selections = iter([int(case == "selected"), int(case == "late_selection")])

    class Mass:
        Mass = 0.0 if case == "zero" else 12.34567
        OverrideMass = case == "override"
        OverrideCenterOfMass = case == "override_center"
        UseSystemUnits = case != "units"

        @property
        def CenterOfMass(self):
            if case == "changed":
                config.Name = "Other"
            if case == "error":
                raise RuntimeError("COM failed")
            if case == "invalid":
                return [0, 0, float("nan")]
            return [-.123, 0, 1.5]

    ex = SwExecutor.__new__(SwExecutor)
    ex.c = NS(swDocPART=1, swDocASSEMBLY=2, swDocDRAWING=3)
    ex.readback = {}
    ex.model = NS(GetType=lambda: 2, GetComponents=lambda _: [], FirstFeature=lambda: None,
                  GetEquationMgr=lambda: NS(GetCount=lambda: 0),
                  SelectionManager=NS(GetSelectedObjectCount2=lambda _: next(selections)),
                  ConfigurationManager=NS(ActiveConfiguration=config),
                  Extension=NS(CustomPropertyManager=lambda _: NS(GetNames=lambda: []),
                               CreateMassProperty=Mass))
    ex.op_inspect()
    return ex.readback["inspect"][0]


@pytest.mark.parametrize("refs,status", [([], "none_reported"), (["missing"], "unresolved"), (None, "unchecked")])
def test_center_in_document_frame(refs, status):
    info = inspect("ok")
    assert info["mass_kg"] == 12.3457
    row = from_native(dict(kind="assembly", properties={}, texts=[]), info,
                      {} if refs is None else dict(unresolved_references=refs), {})
    center = row["assembly_center"]
    assert center["status"] == "observed" and center["configuration"] == "State"
    assert center["xyz_mm"] == [-123., 0., 1500.]
    assert center["reference_status"] == status
    assert not center["references_verified"] and not center["production_release"]


@pytest.mark.parametrize("case", ["changed", "selected", "late_selection", "override", "override_center",
                                  "error", "units", "invalid", "zero"])
def test_no_center_on_uncertain_observation(case):
    info = inspect(case)
    assert "mass_kg" in info
    center = info["assembly_center"]
    assert center["status"] == "unavailable" and "xyz_mm" not in center


def test_reference_summary_never_guesses_ambiguous_suppression():
    from cadmcp.learn.records import assembly_reference_summary

    rows = [dict(name="frame", suppressed=True), dict(name="motor", suppressed=False),
            dict(name="other"), dict(name="pin", suppressed=True), dict(name="pin", suppressed=False)]
    scope = assembly_reference_summary(rows, ["motor", "frame", "other", "pin", "unknown"])
    assert scope["active_unresolved"] == ["motor"]
    assert scope["suppressed_unresolved"] == ["frame"]
    assert scope["unclassified_unresolved"] == ["other", "pin", "unknown"]
    assert scope["reference_status"] == "unresolved"
    assert (scope["active_count"], scope["suppressed_count"], scope["unknown_count"]) == (2, 2, 1)
