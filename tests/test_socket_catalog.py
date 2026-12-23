from hashlib import sha256

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway.handoff_trial import read_socket_catalog
from cadmcp.catalogs.socket import SocketDemand, bind_sockets, catalog_lot, review_socket, screen_socket_catalog
from cadmcp.post_screws import PostScrews
from test_row_tray_mount import _mount


def sample():
    return """vendor|recess|test sheet|2026-11-12|X|SUS304|USD
code|thread|pitch_mm|length_mm|head_diameter_mm|head_height_mm|across_flats_mm|socket_depth_mm|thread_length_mm|limit_nm|pack_size|mass_g|pack_price
A8|M3|0.5|8|5.5|2|2|1.5|Full Thread|0.6|50|0.62|25.01
A10|M3|0.5|10|5.5|2|2|1.5|Full Thread|0.6|50|0.7|26.59
A20|M3|0.5|20|5.5|2|2|1.5|12|0.6|50|1.2|31.84
"""


def demand(**changes):
    data = dict(file="unused", sha256=sha256(sample().encode()).hexdigest(), supplier="vendor", family="recess",
                currency="USD", thread="M3", catalog_material="X", model_material="SUS304",
                driver_flats_mm=2, torque_upper_nm=.55, reserve_nm=.05, basis="test")
    return SocketDemand(**{**data, **changes})


def test_socket_filters_and_packs_before_comparing():
    report = screen_socket_catalog(demand(), sample().encode())
    assert report["rows"][2]["issues"] == ["partial_thread"]
    assert report["rows"][0]["margin_nm"] == 0
    assert not report["preload_verified"] and not report["purchase_authorized"]
    fields = report["screw_fields"]
    assert [o["code"] for o in fields["options"]] == ["A8", "A10"]
    assert fields["options"][1]["unit_cost"] == .5318
    for change, reason in [(dict(reserve_nm=.050001), "torque_limit"), (dict(driver_flats_mm=2.5), "driver_size")]:
        r = screen_socket_catalog(demand(**change), sample().encode())
        assert r["status"] == "unresolved" and r["screw_fields"] is None
        assert all(reason in row["issues"] for row in r["rows"])
    r = screen_socket_catalog(demand(), sample().replace("|0.7|", "|7|").encode())
    assert r["rows"][1]["issues"] == ["catalog_mass_above_blank"]


@pytest.mark.parametrize("before,after", [
    ("A10", "a8"), ("USD", "CNY"), ("vendor", "other"), ("|X|", "|Y|"), ("|SUS304|", "|S45C|"),
    ("M3|0.5", "M3|0.35"), ("8|5.5", "8|5.4"), ("|1.5|", "|2|"), ("|0.7|", "|nan|"),
    ("|50|", "|1.2|"), ("mass_g", "mass_kg"), ("|12|", "|21|"), ("26.59", "-1"),
])
def test_socket_rejects_mixed_or_malformed_evidence(before, after):
    with pytest.raises(ValueError):
        screen_socket_catalog(demand(), sample().replace(before, after).encode())


def test_digest_and_access_policy(tmp_path):
    from types import SimpleNamespace
    path = tmp_path/"source.txt"
    path.write_bytes(sample().encode())
    calls = []
    policy = SimpleNamespace(check_read=calls.append)
    request = demand(file=str(path))
    assert read_socket_catalog(policy, request)["status"] == "screened" and calls == [path.resolve()]
    path.write_bytes(sample().replace("A8", "B8").encode())
    with pytest.raises(CadError, match="digest"):
        read_socket_catalog(policy, request)


def test_catalog_binding_preserves_project_limits():
    report = screen_socket_catalog(demand(), sample().encode())
    data = _mount()["screws"]
    fields = report["screw_fields"]
    data.update(fields)
    data["options"] = [dict(**o, length_error_mm=.1, full_start_mm=1, tip_loss_mm=.5, root_mm=3.1)
                       for o in fields["options"]]
    screws = PostScrews(**data)
    bind_sockets(report, screws)
    for k, v in (("unit_cost", .2), ("pack_size", 2), ("length_mm", 9), ("code", "wrong")):
        other = screws.model_copy(deep=True)
        setattr(other.options[0], k, v)
        with pytest.raises(ValueError, match="differs"):
            bind_sockets(report, other)
    screws.solid.depth_mm = 1.2
    with pytest.raises(ValueError, match="geometry"):
        bind_sockets(report, screws)
    screws.solid.depth_mm = 1.5
    screws.options.pop()
    with pytest.raises(ValueError, match="coverage"):
        bind_sockets(report, screws)


def test_socket_readback_binds_bom_transform_sources_and_density():
    report = screen_socket_catalog(demand(), sample().encode())
    asm, drawing, screw = "ReceiverBridge.SLDASM", "bridge.SLDDRW", "TrayScrew.SLDPRT"
    native = {asm: "assembly", screw: "part"}
    hashes = {**native, drawing: "print"}
    part = dict(name="TrayScrew", part_no="A10", material="SUS304", title="Trial")
    balance = dict(grade="SUS304", spec_density_kg_m3=7930, native_material="304",
                   cad_mass_kg=.000904, cad_volume_mm3=113., effective_density_kg_m3=8000.)
    line = dict(file=screw, title="Trial", material="SUS304", qty=2, part_no="A10")
    view = dict(file=drawing, sha256="print", rows=[line])
    bom = dict(native_sha256=native.copy(), source="cad", configuration="one", status="verified",
               drawing=drawing, drawing_bom_verification=view)
    model = dict(file=screw, kind="part", name="TrayScrew", errors=0, regen="ok", mass_balance=balance)
    drw = dict(native_sha256=hashes, status="verified", dangling=0)
    evidence = dict(assemblies=[dict(file=asm, name="ReceiverBridge", boms=[bom])], models=[model],
                    drawings=[dict(file=drawing, native=drw)])

    def run():
        return review_socket(report, evidence, native, "one", part, 113.)

    got = run()
    assert got["cad_g"] == pytest.approx(.904) and got["catalog_g"] == .7
    assert got["density_effect_g"] == pytest.approx(.00791)
    assert got["bom_matched"] and not got["mass_verified"] and not got["material_verified"]
    for target, key, replacement in (
            (line, "qty", 3), (line, "part_no", "A8"), (line, "material", "X"),
            (balance, "cad_mass_kg", .0007), (balance, "cad_volume_mm3", 112.),
            (balance, "effective_density_kg_m3", float("nan")), (balance, "grade", "Q235"),
            (hashes, screw, "other"), (view, "sha256", "old"), (bom, "configuration", "two"),
            (drw, "dangling", 1), (model, "file", asm)):
        old, target[key] = target[key], replacement
        with pytest.raises(ValueError):
            run()
        target[key] = old
    view["rows"].append({**line, "file": "other"})
    with pytest.raises(ValueError):
        run()


def test_readback_rechecks_installed_quantity_price_and_mass():
    data = sample().replace("M3|", "M3x0.5|")
    with pytest.raises(ValueError, match="coarse"):
        screen_socket_catalog(demand(thread="M3x0.5"), data.encode())
    report = screen_socket_catalog(demand(), sample().encode())
    supply = dict(code="A10", length_mm=10, packs=2, quantity=100, required=52, surplus=48, cost=53.18)
    selected = dict(code="A10", supply=supply, nominal_blank_kg=.0019)
    lot = catalog_lot(report, selected, "A10", 26, 2, cad_g=.91)
    assert lot["required"] == 52 and lot["surplus"] == 48 and lot["cad_mass_checked"]
    assert lot["catalog_installed_g"] == pytest.approx(36.4)
    with pytest.raises(ValueError, match="mass allowance"):
        catalog_lot(report, selected, "A10", 26, 2, cad_g=.96)
    with pytest.raises(ValueError, match="station count"):
        catalog_lot(report, selected, "A10", 25, 2)
    supply["cost"] = 26.59
    with pytest.raises(ValueError, match="pack price"):
        catalog_lot(report, selected, "A10", 26, 2)
