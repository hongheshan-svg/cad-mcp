import pytest


def settings(**updates):
    drive = dict(basis="test", axis="X", extends_toward="+", rail_mm=[-25., 140.],
                 carriage_mm=[48.4, 99.7], retracted_tip_mm=0., mating_face_mm=26.75,
                 projection_mm=11., stroke_mm=44., required_offsets_mm=[-1.5, 0.])
    data = dict(basis="geometry trial", drive=drive, seat_mm=[72.6, 86.6],
                rear_nut_mm=[76., 81.], front_nut_mm=[93., 98.], collar_mm=[98., 116.],
                free_tip_mm=124., stop_face_mm=119., rear_adjustment_mm=[-2.5, 2.5],
                compression_mm=[1.5, 5.], min_collar_gap_mm=.8, end_reserve_mm=.75, error_mm=.25,
                gauge=dict(part_no="Test-B", material="45#", width_mm=30., thickness_mm=4.))
    return dict(data, **updates)
