"""Cold-open checks using compiled plate operations and synthetic native faces."""
import hashlib
import math
from types import SimpleNamespace as Obj

import pytest

from cadmcp.adapters.native import NativeOp
from cadmcp.adapters.solidworks import arc_mate_readback as reader
from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.ir.part import PartSpec
from cadmcp.ir.resolve import resolve_part


def compiled_plate():
    spec = PartSpec(name="ArcMateReview_"+"a"*16, title="Plate", part_no="Test", material="S45C",
                    surface_treatment="zinc", parameters=dict(Width=96, Height=32, Thick=10, Passage=12),
                    base=dict(type="extrude", profile=dict(shape="rect", width="Width", height="Height"),
                              thickness="Thick"),
                    features=[dict(feature="hole", name="Pass", type="simple", size="Passage", positions=[[0, 0]]),
                              dict(feature="hole", name="Fasten", type="tapped", size="M6",
                                   positions=[[-36, 0], [35, 1]])],
                    references=[dict(name="CS_Pivot", origin=[0, 0, 0])])
    part = resolve_part(spec)
    ops = compile_part(spec, part)
    extra = dict(DesignedBy="AI", CADMCP_REVIEW="hold", CADMCP_SOURCE_SHA256="b"*64, CADMCP_SPEC_SHA256="a"*64)
    ops.insert(-1, NativeOp("set_custom_properties", dict(properties=extra)))
    props = {k: v for o in ops if o.op == "set_custom_properties" for k, v in o.args["properties"].items()}
    return part, ops, props


def cylinder(name, x, y, r, *, depth=10, fraction=1., dz=1.):
    def rim(z):
        curve = Obj(IsCircle=lambda: True, CircleParams=(x/1000, y/1000, z/1000, 0, 0, 1, r/1000))
        return Obj(GetCurve=lambda: curve)

    surface = Obj(IsCylinder=lambda: True, CylinderParams=(x/1000, y/1000, 0, 0, 0, dz, r/1000))
    return Obj(GetSurface=lambda: surface, GetFeature=lambda: Obj(Name=name),
               GetEdges=lambda: [rim(depth), rim(0)],
               GetArea=lambda: 2*math.pi*r*depth*fraction/1e6)


def stock(fault):
    plane = Obj(GetSurface=lambda: Obj(IsPlane=lambda: True, IsCylinder=lambda: False))
    faces = [plane]*6 + [cylinder("Pass", 0, 0, 6)]
    # Equal and opposite offsets preserve volume and all three centroid coordinates.
    delta = .05 if fault == "spacing" else 0.
    faces += [cylinder("Fasten", 35+delta, 1, 2.5, fraction=.5, dz=-1.)]*2
    faces.append(cylinder("Other" if fault == "owner" else "Fasten", -36-delta, 0,
                          3. if fault == "major" else 2.5, depth=8 if fault == "blind" else 10,
                          fraction=.98 if fault == "area" else 1., dz=.7 if fault == "axis" else 1.))
    if fault == "extra":
        faces.append(cylinder("Other", 8, 5, 1))
    if fault == "step":
        faces.append(plane)
    bounds = [-48, -16, 0, 48, 16, 10]
    if fault == "bounds":
        bounds[0] -= .1
    area = 96*32 - math.pi*(36+2*2.5**2)
    dx = math.pi*2.5**2/area
    center = [dx, -dx, 5]
    if fault == "center":
        center[0] = 0
    volume = 10*area + int(fault == "volume")
    return Obj(GetFaces=lambda: faces,
               GetExtremePoint=lambda *args: (True, *[bounds[i+3*(v > 0)]/1000 for i, v in enumerate(args[:3])]),
               GetMassProperties=lambda _: (*(c/1000 for c in center), volume/1e9))


@pytest.mark.parametrize("fault", [
    "ok", "foreign", "dirty", "moved", "wrong_product", "wrong_name", "outside", "partial", "ct_error",
    "locked", "low_memory", "host_changed", "kept", "swapped", "writable", "wrong_config", "dirty_open",
    "spec", "source", "linked", "cached", "part_no", "ct_missing", "ct_size", "ct_dia", "ct_suppressed",
    "count", "spacing", "owner", "major", "blind", "area", "axis", "extra", "step", "bounds",
    "center", "volume", "after_open", "ct_invalid", "ct_conical", "ct_shallow", "ct_end",
    "through", "localized", "untyped", "multiple", "material", "catalog", "missing_catalog",
    "mass_override", "com_override", "pre_override", "native_volume", "density", "non_si", "nan_mass",
    "wrong_catalog_density",
])
def test_only_generated_plate_is_reopened_and_measured(tmp_path, fault):
    part, ops, props = compiled_plate()
    path = tmp_path/(part.name+".SLDPRT")
    path.write_bytes(b"plate")
    calls, resident = [], {}
    ex = SwExecutor.__new__(SwExecutor)
    ex._k = lambda key, default: default
    ex._qi = lambda obj, key: getattr(obj, "interface", obj) if key == "Feature" else obj
    ex.pythoncom = Obj()
    ex.saved_path = path
    ex.out_dir = tmp_path.parent if fault == "outside" else tmp_path
    ex.readback = dict(cosmetic_threads=1 if fault == "partial" else 2,
                       cosmetic_thread_errors=["missing"] if fault == "ct_error" else [])
    mapped = "AISI 1045 Steel, cold drawn" if fault == "localized" else "S45C"
    ex.material_map = {part.material: ("catalog.sldmat", mapped)}
    if fault == "wrong_name":
        ops[-1].args["name"] = "Other"

    def thread(name):
        if name not in {"Fasten_CT1", "Fasten_CT2"} or (fault == "ct_missing" and name.endswith("2")):
            return None
        data = Obj(ThreadCallout="M5-6H" if fault == "ct_size" else "M6-6H",
                   Diameter=.005 if fault == "ct_dia" else .006, DiameterType=1 if fault == "ct_conical" else 2,
                   EndCondition={"ct_end": 1, "through": 2}.get(fault, 0))
        if fault != "through":
            data.BlindDepth = .001 if fault == "ct_shallow" else .010
        feat = Obj(Name=name, GetDefinition=lambda: data, IsSuppressed2=lambda *_: [fault == "ct_suppressed"],
                   GetErrorCode2=lambda: (int(fault == "ct_invalid"), False))
        return Obj(interface=feat) if fault == "untyped" else feat

    def document(reopened):
        def get(key, cached):
            value = props[key]
            if not reopened:
                return 2, value, "wrong" if fault == "wrong_product" else value, True, False
            if key == dict(source="CADMCP_SOURCE_SHA256", spec="CADMCP_SPEC_SHA256", part_no="PartNo").get(fault):
                value = "other"
            return 0 if fault == "cached" else 2, value, value, True, fault == "linked"

        config = "unknown" if reopened and fault == "wrong_config" else "built"

        def material(configuration, database):
            assert configuration == ("built" if reopened and fault == "multiple" else "")
            if not reopened:
                return mapped, r"C:\materials\catalog.sldmat"
            name = {"material": "AISI 1020", "localized": "AISI 1045 钢，冷拔"}.get(fault, mapped)
            return name, {"catalog": "other", "missing_catalog": ""}.get(fault, "Catalog")

        def mass():
            volume = part.volume_mm3/1e9
            density = 2700. if fault == "wrong_catalog_density" else 7850.
            if reopened:
                volume *= 1.2 if fault == "native_volume" else 1.
                density = {"density": 1000., "nan_mass": math.nan}.get(fault, density)
            return Obj(Volume=volume, Mass=density*volume, UseSystemUnits=fault != "non_si",
                       OverrideMass=fault == ("mass_override" if reopened else "pre_override"),
                       OverrideCenterOfMass=fault == "com_override")

        return Obj(GetTitle=lambda: path.name, GetPathName=lambda: str(tmp_path/"other" if fault == "moved" else path),
                   GetSaveFlag=lambda: fault == ("dirty_open" if reopened else "dirty"),
                   ConfigurationManager=Obj(ActiveConfiguration=Obj(Name=config)),
                   GetConfigurationCount=lambda: 2 if fault == "multiple" else 1,
                   GetMaterialPropertyName2=material, GetPartBox=lambda _: None,
                   Extension=Obj(CustomPropertyManager=lambda _: Obj(Get6=get), CreateMassProperty=mass),
                   IsOpenedReadOnly=lambda: reopened and fault != "writable", FeatureByName=thread,
                   GetBodies2=lambda *_: [stock(fault)]*(2 if fault == "count" else 1))

    def guard():
        if fault in {"locked", "low_memory"} or (calls and fault == "host_changed"):
            raise ValueError("desktop unavailable")
        if fault == "after_open" and calls[-1:] == ["open"]:
            path.write_bytes(b"changed")

    def unload(paths):
        assert paths == [path] and ex.model is None
        calls.append("unload")
        if fault != "kept":
            resident.pop(path)
        if fault == "swapped":
            path.write_bytes(b"changed")

    def open_part(filename, readonly, configuration):
        assert not resident and ex.model is None
        assert filename == str(path) and readonly is True and configuration == "built"
        calls.append("open")
        ex.model = resident[path] = document(True)

    ex.op_open_document = open_part
    ex.model = resident[path] = document(False)
    ex.op_measure_mass(**next(o.args for o in ops if o.op == "measure_mass"))
    if fault == "foreign":
        resident[tmp_path/"user"] = Obj()
    adapter = Obj(sw=Obj(GetDocumentCount=lambda: len(resident)), _open_documents=lambda: resident,
                  unload_generated=unload)
    args = adapter, ex, path, ops, guard
    if fault in {"ok", "through", "localized", "multiple", "untyped"}:
        proof = reader.reopen(*args, part=part)
        assert calls == ["unload", "open"] and proof["status"] == "verified"
        assert proof["part_sha256"] == hashlib.sha256(b"plate").hexdigest()
        assert [h["center_mm"] for h in proof["holes"]] == [[0, 0], [-36, 0], [35, 1]]
        assert [h["radius_mm"] for h in proof["holes"]] == [6., 2.5, 2.5]
        assert [ct["diameter_mm"] for ct in proof["cosmetic_threads"]] == [6., 6.]
        assert [ct["depth_mm"] for ct in proof["cosmetic_threads"]] == [10., 10.]
        source = "through_pilot" if fault == "through" else "BlindDepth"
        assert all(ct["depth_source"] == source for ct in proof["cosmetic_threads"])
        assert proof["native_material"]["density_kg_m3"] == pytest.approx(7850.)
        assert proof["native_material"]["material"] == ("AISI 1045 钢，冷拔" if fault == "localized" else "S45C")
        assert proof["native_material"]["mass_kg"] == pytest.approx(part.volume_mm3*7850/1e9)
        assert not proof["thread_edges_verified"]
        assert proof["volume_mm3"] == pytest.approx(part.volume_mm3)
        reader.check_current(adapter, ex, path, proof)
        path.write_bytes(b"changed")
        with pytest.raises(ValueError, match="changed"):
            reader.check_current(adapter, ex, path, proof)
        return
    with pytest.raises((OpFailed, ValueError)):
        reader.reopen(*args, part=part)
    if fault in {"foreign", "dirty", "moved", "wrong_product", "wrong_name", "outside",
                 "partial", "ct_error", "locked", "low_memory"}:
        assert not calls
    elif fault in {"host_changed", "kept", "swapped"}:
        assert calls == ["unload"]
    else:
        assert calls == ["unload", "open"]
