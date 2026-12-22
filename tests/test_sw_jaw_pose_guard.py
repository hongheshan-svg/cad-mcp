"""Offline native translation, save and cold readback failure cases."""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks import jaw_poses as jaw


def inventory():
    return [dict(name=name, box_mm=[0., y-1, 0., 2., y+1, 2.], center_mm=[1., y, 1.],
                 volume_mm3=8., area_mm2=24.) for name, y in (("L", -4.), ("Base", 0.), ("R", 4.))]


def plan(rows, shifts=(-1., 0., 1.)):
    return [dict(box_mm=row["box_mm"][:], dy_mm=dy) for row, dy in zip(rows, shifts, strict=True)]


@pytest.mark.parametrize("shifts", [(1, 0, -1), (-1, 1, 0), (-1, False, True), (-1, 0, float("nan"))])
def test_reject_wrong_side_housing_and_non_numeric_travel(shifts):
    rows = inventory()
    with pytest.raises(ValueError, match="outward"):
        jaw._body_moves(plan(rows, shifts), rows)


def test_matching_but_degenerate_boxes_are_not_bodies():
    rows = inventory()
    rows[1]["box_mm"][3] = 0.
    with pytest.raises(ValueError, match="bounds"):
        jaw._body_moves(plan(rows), rows)


@pytest.fixture
def trial(monkeypatch, tmp_path):
    source = tmp_path / "Drive.SLDPRT"
    source.write_bytes(b"original")
    dest = tmp_path / "ContactDrive.SLDPRT"
    rows = inventory()
    request = dict(configuration="A", source_sha256=jaw._sha256(source), bodies=plan(rows))
    state = SimpleNamespace(fault="", opens=[], saves=0, moves=0, dest=dest)

    @contextmanager
    def document(path, *, readonly, configuration):
        assert path != source and not dest.exists() and configuration == "A"
        state.opens.append(readonly)

        def save():
            assert not readonly
            state.saves += 1
            if state.fault != "noop":
                path.write_bytes(b"saved")

        model = SimpleNamespace(GetSaveFlag=lambda: readonly and state.fault == "dirty",
                                GetPathName=lambda: str(source if state.fault == "path" else path))
        yield SimpleNamespace(op_save_document=save, model=model)
        if readonly and state.fault == "changed":
            path.write_bytes(b"changed")
        if readonly and state.fault == "race":
            dest.write_bytes(b"someone else's file")

    def move(ex, solids, moving, vector):
        state.moves += 1
        if state.fault == "partial" and state.moves == 2:
            raise ValueError("second rebuild")
        for b in solids:
            if b["name"] in moving:
                b["name"] += "-moved"
                b["box_mm"][1] += vector[1]
                b["box_mm"][4] += vector[1]
                b["center_mm"][1] += vector[1]
                if state.fault == "deformed":
                    b["area_mm2"] += 1.
            if state.fault == "drift" and b["name"] == "Base":
                b["center_mm"][0] += 6e-6
        solids.reverse()

    monkeypatch.setattr(jaw, "_solids", lambda ex, config: rows)
    monkeypatch.setattr(jaw, "_move", move)
    monkeypatch.setattr(jaw, "_read", lambda ex, solids: deepcopy(solids))
    adapter = SimpleNamespace(_close_opened_documents=nullcontext, _native_document=document)
    state.run = lambda: jaw.build_contact_drive(adapter, source, dest, request)
    yield state
    assert source.read_bytes() == b"original"
    assert not list(tmp_path.glob(".jaw-*"))


def test_publishes_only_after_readback_allowing_renames_and_reordering(trial):
    result = trial.run()
    assert trial.opens == [False, True] and trial.saves == 1
    assert result["moves"] == {"L": -1., "R": 1., "Base": 0.}
    assert result["sha256"] == jaw._sha256(trial.dest)
    assert not result["motion_authorized"] and not result["production_release"]
    with pytest.raises(FileExistsError):
        trial.run()
    assert trial.dest.read_bytes() == b"saved" and trial.opens == [False, True]


@pytest.mark.parametrize("fault,reason", [
    ("partial", "second rebuild"), ("path", "working path"), ("noop", "not saved"),
    ("dirty", "unsaved"), ("changed", "during readback"),
    ("drift", "translation for Base"), ("deformed", "translation for L"),
])
def test_failure_never_publishes_a_partial_or_invalid_copy(trial, fault, reason):
    trial.fault = fault
    with pytest.raises(ValueError, match=reason):
        trial.run()
    assert not trial.dest.exists()
    if fault in ("path", "partial", "deformed"):
        assert not trial.saves


def test_concurrently_created_file_is_not_overwritten(trial):
    trial.fault = "race"
    with pytest.raises(FileExistsError):
        trial.run()
    assert trial.dest.read_bytes() == b"someone else's file"
