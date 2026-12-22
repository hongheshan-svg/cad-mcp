import hashlib
import json
import sys

import pytest

from cadmcp.learn.step_face_fit import compare_faces, main, measure_face
from test_step_shoulders import sample


def test_selected_step_face_and_identity(tmp_path, monkeypatch, capsys):
    data = sample(plate=True, bore=True)
    path = tmp_path / "test.step"
    path.write_bytes(data)
    monkeypatch.setattr(sys, "argv", ["step_face_fit", str(path), "150", str(path), "180"])
    main()
    result = json.loads(capsys.readouterr().out)
    assert result["receiver"]["sha256"] == hashlib.sha256(data).hexdigest()
    assert result["receiver"]["diameters_mm"] == [10, 3.2]
    assert result["insert"]["diameters_mm"] == [5.5, 3.2]
    assert result["pitch_mm"] == 15 and result["cases"][0]["status"] == "contact"
    assert not result["production_release"]


def test_outward_normal_follows_selected_face_sense():
    data = sample(plate=True, bore=True)
    face = next(s for s in data.split(b";") if s.startswith(b"#150=ADVANCED_FACE"))
    assert measure_face(data, 150)["outward"] == [0, 0, 1]
    flipped = data.replace(face, face.replace(b".T.", b".F."))
    assert measure_face(flipped, 150)["outward"] == [0, 0, -1]
    with pytest.raises(ValueError, match="orientation"):
        measure_face(data.replace(face, face.replace(b".T.", b".U.")), 150)


def test_cross_axis_pair_uses_both_possible_orders():
    floor = dict(axis="x", centers_mm=[[11, -34, 9], [29, -34, 9]], limits_mm=[6.8, 43.2])
    seat = dict(axis="z", centers_mm=[[-24, -5, 14], [-24, -5, 32]], limits_mm=[0, 36])
    direct, reverse = compare_faces(floor, seat)["cases"]
    assert direct["status"] == "overrun" and direct["gaps_mm"] == pytest.approx([-9.8, 10.2])
    assert reverse["sign"] == -1 and reverse["offset_mm"] == 43
    assert reverse["projected_mm"] == [7, 43] and reverse["gaps_mm"] == pytest.approx([.2, .2])
    assert reverse["status"] == "clear"
    seat["centers_mm"][1][2] += .01
    with pytest.raises(ValueError, match="pitches"):
        compare_faces(floor, seat)


def test_unknown_unit_face_and_rim_outside_outline():
    data = sample(plate=True, bore=True)
    with pytest.raises(ValueError, match="millimetre"):
        measure_face(data.replace(b".MILLI.", b".CENTI."), 150)
    with pytest.raises(ValueError, match="selected face"):
        measure_face(data, 10000)
    with pytest.raises(ValueError, match="rim crosses outline"):
        measure_face(data.replace(b"(35,", b"(16,"), 150)
