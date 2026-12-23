"""外购件条目：关键尺寸抽查、安装接口能展开、能在 mock 装配里引用、能搜到。"""
import pytest

from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.ir import AssemblySpec, PartSpec
from cadmcp.ir.resolve import expand_mount, resolve_part
from cadmcp.ir.part import Mount
from cadmcp.library import Library

LIB = Library.default()
PREFIXES = ("HG", "SFU", "BK1", "BF1", "FK", "CYL-C21287", "CYL-MGPM", "GRP-", "SHK-", "SRV-ECMA", "PRF-3030",
            "PRF-4080", "BF10", "FF1", "CPL-", "CYL-MKB", "ROT-", "GBX-", "SEN-")
CODES = [c for c in LIB.items if c.startswith(PREFIXES) or (c.startswith("BRG-") and "status" in LIB.items[c])]


@pytest.mark.parametrize("code", CODES)
def test_entry_is_complete(code):
    item, part = LIB.items[code], LIB.get(code)
    assert item["status"] in ("verified", "draft")
    assert part.mass_kg > 0 and part.references
    assert all(lo < hi for lo, hi in ((part.bbox.xmin, part.bbox.xmax), (part.bbox.ymin, part.bbox.ymax),
                                      (part.bbox.zmin, part.bbox.zmax)))
    if "mount" in item:
        holes, info = expand_mount(Mount(feature="mount", name="M", item=code), float)
        assert holes[0].positions or holes[0].pattern
        assert info["frame"] in part.references


@pytest.mark.parametrize("code,dims", [
    ("BRG-6002", (15, 32, 9)), ("BRG-6208", (40, 80, 18)), ("BRG-6307", (35, 80, 21)),
])
def test_bearing_dimensions(code, dims):
    d, D, B = dims
    part = LIB.get(code)
    assert (part.bbox.xmax * 2, part.bbox.zmax) == (D, B)
    assert [f["d"] for f in part.fits] == [d, D]


def test_key_interface_dimensions():
    def positions(ref):
        return expand_mount(Mount(feature="mount", name="M", item=ref), float)[0][0]

    assert sorted({abs(x) for x, _ in positions("HGH25CA").positions}) == [17.5]  # C=35, B=35
    rail = positions("HGR20R?L=400")
    assert [p[0] for p in rail.positions] == [20, 80, 140, 200, 260, 320, 380]
    short = positions("HGR25R?L=220").positions
    assert [p[0] for p in short] == [20, 80, 140, 200]
    assert positions("SRV-ECMA-C0807").pattern.radius == 45
    assert positions("FK15").pattern.radius == 25
    assert sorted(abs(y) for _, y in positions("BRG-UCP205").positions) == [52.5, 52.5]
    nut = LIB.get("SFU2005")
    assert (nut.bbox.ymax * 2, nut.bbox.xmax * 2, nut.bbox.zmin, nut.bbox.zmax) == (58, 44, -41, 10)
    cyl = LIB.get("CYL-C21287-32?S=50")
    assert cyl.references["CS_RodEnd"].origin == (0, 0, -7) and cyl.bbox.zmax == 94


def test_compact_cylinders_are_not_auto_selected():
    assert all(LIB.items[c].get("design_role") != "pneumatic_cylinder"
               for c in LIB.items if c.startswith(("CYL-C21287", "CYL-MGPM")))


def test_parts_mount_on_plate_and_join_mock_assembly(svc):
    codes = ["HGH20CA", "SFU1605", "FK12", "CYL-C21287-40", "SRV-ECMA-C0604"]
    svc.change_begin("L")
    for i, code in enumerate(codes):
        plate = PartSpec.model_validate(dict(
            name=f"P{i}", part_no=f"P-{i}", title="安装板", material="AL6061-T6", surface_treatment="无",
            base={"type": "extrude", "profile": {"shape": "rect", "width": 150, "height": 130}, "thickness": 16},
            features=[{"feature": "mount", "name": "Item", "item": code}]))
        assert resolve_part(plate).holes
        svc.build(plate)
        result = svc.build(AssemblySpec.model_validate({
            "name": f"A{i}", "part_no": f"A-{i}", "title": "组件", "components": [
                {"id": "plate", "source": f"part:P{i}"},
                {"id": "bought", "source": f"lib:{code}",
                 "place": {"align": LIB.items[code]["mount"]["frame"], "to": "plate.CS_Item"}}]}))
        assert not [f for f in result["rules"]["findings"] if f["rule"] in ("A003", "A004", "A013")], code


@pytest.mark.parametrize("query,code", [("HGH20", "HGH20CA"), ("丝杠螺母", "SFU1605"), ("紧凑气缸", "CYL-C21287-20"),
                                        ("带座轴承", "BRG-UCP204"), ("缓冲器", "SHK-RB0806"), ("台达", "SRV-ECMA-C0604")])
def test_search(svc, query, code):
    assert code in [row["code"] for row in svc.search_library(query)["items"]]


def test_compact_cylinder_is_parametric():
    part = LIB.get("CYL-C21287-32?S=80")
    assert part.mass_kg == pytest.approx(0.239 + 0.00444 * 80) and part.model == "ISO21287-32x80"
    assert part.properties["规格"] == "Φ32×80" and part.references["CS_RodEndExt"].origin == (0, 0, -87)
    assert LIB.get("CYL-C21287-32").mass_kg == pytest.approx(0.350)
    with pytest.raises(CadError):
        LIB.get("CYL-C21287-32?S=200")


# 加状态字段之前就有的条目
UNMARKED = {"PRF-4040", "LGR-15", "BRK-4040"}


def test_purchased_entries_are_checked_or_draft():
    bad = [c for c, it in LIB.items.items() if it["category"] == "purchased" and c not in UNMARKED
           and it.get("status") not in ("draft", "example")
           and not (it.get("status") == "verified" and "尺寸核对" in it.get("properties", {}))]
    assert not bad


def test_cad_find_lists_library_parts():
    found = server.cad_find("丝杠螺母")
    row = next(r for r in found["library_items"] if r["code"] == "SFU1605")
    assert row["kind"] == "library" and row["status"] == "verified" and row["ref"] == "lib:SFU1605"
    assert "cad_search_library" in found["library_hint"]
    assert server.cad_find("CYL-C21287-32")["library_items"][0]["ref"] == "lib:CYL-C21287-32?S=25"
    assert [r["code"] for r in server.cad_find("紧凑气缸 缸径40")["library_items"]] == ["CYL-C21287-40"]
    assert "library_items" not in server.cad_find("丝杠螺母", kind="method")
    assert "library_items" not in server.cad_find()


def test_second_batch_interfaces():
    def pts(code):
        return expand_mount(Mount(feature="mount", name="M", item=code), float)[0][0].positions

    assert sorted(pts("GRP-MHZ2-16D")) == [(-7.5, -11), (7.5, 11)]
    assert LIB.get("CYL-MGPM20-50").references["CS_Base"].origin == (0, -18, -55)
    assert LIB.get("CPL-554-33?B1=8&B2=14").properties["规格"] == "孔Φ8/Φ14"
    with pytest.raises(CadError):
        LIB.get("CPL-554-20?B1=14")
    assert {LIB.items[c]["status"] for c in ("BK10", "BF10", "FK10", "FF10", "FF12", "FF15")} == {"verified"}
