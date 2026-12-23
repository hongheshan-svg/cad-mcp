

from test_indexed_joint import case


def samples(length=40., od=11., pad=.9, height=3.9):
    cap = dict(length_mm=length, shank_mm=5., tip_chamfer_mm=.3, head_height_mm=5., head_diameter_mm=8.5)
    washer = dict(outer_mm=od, inner_mm=5.4, height_mm=pad)
    nut = dict(role="nut", bore_mm=5., envelope_mm=9.3,
               lands=[dict(center_mm=[z, 0., 0.], outer_mm=8.4, inner_mm=5.5) for z in (0., height)])
    return cap, washer, nut


def catalog():
    def washer(d, source):
        return dict(basis=source, land_min_mm=12.9, od_max_mm=13.1, bore_min_mm=d-.1, bore_max_mm=d+.1,
                    relief_max_mm=5.6, runout_mm=.06, thickness_mm=1.2, thickness_error_mm=.12)

    end = dict(case()["fastening"]["nut"], height_mm=4.9)
    return dict(nominal_diameter_mm=5., pitch_mm=.8, basis="provisional family",
                washers={"A": washer(5.4, "first"), "B": washer(5.22, "second"), "C": washer(5.4, "copy")},
                nuts={"H": dict(nominal_diameter_mm=5., pitch_mm=.8, basis="high", end=end, thread_loss_mm=.8)})
