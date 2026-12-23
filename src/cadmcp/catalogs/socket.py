"""Read a normalized low-head hex socket family. No web access or supplier approval."""
from datetime import date
from decimal import Decimal
import math
from pathlib import Path
import re

from pydantic import Field

from ..drawing_delivery import Digest, Label
from ..ir.common import Strict
from ..materials import density
from ..slot_layout import Allowance, Length
from ..standards import ext_thread

_COLUMNS = ("code|thread|pitch_mm|length_mm|head_diameter_mm|head_height_mm|across_flats_mm|"
            "socket_depth_mm|thread_length_mm|limit_nm|pack_size|mass_g|pack_price")


class SocketDemand(Strict):
    file: Label = Field(description="带来源与表头的 UTF-8 目录摘录，格式见 station-plan")
    sha256: Digest
    supplier: Label
    family: Label
    currency: str = Field(pattern=r"^[A-Z]{3}$", description="按包计价，须与本次其余成本同币种")
    thread: Label
    catalog_material: Label = Field(max_length=20, description="目录明示的紧固件材质")
    model_material: Label = Field(description="仅用于公称模型与质量估算，须与目录摘录的建模牌号相同")
    driver_flats_mm: Length
    torque_upper_nm: Length = Field(description="拟用工艺的拧紧扭矩上界，含工具和过程误差，不能用目录上限反推")
    reserve_nm: Allowance = Field(description="在工艺上界之外仍须保留的余量")
    basis: Label = Field(description="说明扭矩上界与余量、建模材料映射、计价单位及试算假设")


def _number(value):
    if not re.fullmatch(r"[0-9]{1,7}(?:[.][0-9]{1,9})?", value):
        raise ValueError("expected plain positive catalog number")
    result = Decimal(value)
    if not 0 < result <= 1_000_000:
        raise ValueError("catalog number outside limits")
    return result


def screen_socket_catalog(request, raw):
    """One uniform coarse-thread socket family, prices per pack, dimensions in mm."""
    lines = raw.decode("utf-8-sig").splitlines()
    if not 3 <= len(lines) <= 26 or lines[1] != _COLUMNS:
        raise ValueError("expected socket series header and 1 to 24 rows")
    supplier, family, source, revision, material, model, currency = lines[0].split("|")
    if (any(not s or s.strip() != s for s in lines[0].split("|"))
            or material != request.catalog_material
            or (supplier, family, model, currency) != (request.supplier, request.family,
                                                       request.model_material, request.currency)):
        raise ValueError("socket supplier, family, model material or currency mismatch")
    date.fromisoformat(revision)
    major, pitch, _, explicit_pitch = ext_thread(request.thread)
    if explicit_pitch:
        raise ValueError("socket series requires a coarse designation without pitch")
    rho = density(model)
    target = Decimal(str(request.torque_upper_nm)) + Decimal(str(request.reserve_nm))
    rows, options, seen = [], [], set()
    head = None
    for line in lines[2:]:
        code, thread, p, length, diameter, height, flats, depth, span, limit, pack, mass, price = line.split("|")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,99}", code) or code.casefold() in seen:
            raise ValueError("invalid or duplicate socket code")
        seen.add(code.casefold())
        if thread != request.thread or _number(p) != Decimal(str(pitch)):
            raise ValueError("socket thread or pitch mismatch")
        size = tuple(map(_number, (diameter, height, flats, depth)))
        if head is not None and head != size:
            raise ValueError("split socket families with different head or drive dimensions")
        head = size
        d, h, b, t = map(float, size)
        if d <= major or t >= h or 2*b >= math.sqrt(3)*d:
            raise ValueError("unsupported socket envelope")
        if not re.fullmatch(r"[1-9][0-9]{0,5}|1000000", pack):
            raise ValueError("expected whole pack quantity")
        n = int(pack)
        torque, weight, length, price = map(_number, (limit, mass, length, price))
        issues = []
        if span != "Full Thread":
            if _number(span) > length:
                raise ValueError("thread length exceeds shank")
            issues.append("partial_thread")
        if torque < target:
            issues.append("torque_limit")
        if b != request.driver_flats_mm:
            issues.append("driver_size")
        volume = math.pi/4*(d*d*h + major*major*float(length))
        if float(weight) > volume*rho/1e6:
            issues.append("catalog_mass_above_blank")
        row = dict(code=code, length_mm=float(length), pack_size=n, pack_price=float(price),
                   mass_g=float(weight), limit_nm=float(torque), margin_nm=float(torque-target), issues=issues)
        rows.append(row)
        if not issues:
            options.append(dict(code=code, length_mm=float(length), pack_size=n, unit_cost=float(price/n)))
    return dict(status="screened" if options else "unresolved", supplier=supplier, family=family, source=source,
                as_of=revision, catalog_material=material, currency=currency, sha256=request.sha256,
                basis=request.basis, torque_upper_nm=request.torque_upper_nm, reserve_nm=request.reserve_nm,
                rows=rows, screw_fields=dict(thread=request.thread, head_diameter_mm=d, head_height_mm=h,
                    solid=dict(across_flats_mm=b, depth_mm=t, material=model), options=options) if options else None,
                preload_verified=False, equivalence_verified=False, supply_verified=False,
                purchase_authorized=False, production_release=False)


def bind_sockets(report, screws):
    """The downstream spec supplies only project allowances, not alternate catalogue values."""
    fields = report["screw_fields"]
    if not fields:
        raise ValueError("no applicable catalog socket")
    if (screws.thread != fields["thread"] or screws.head_height_mm != fields["head_height_mm"]
            or screws.head_diameter_mm != fields["head_diameter_mm"]
            or not screws.solid or screws.solid.model_dump() != fields["solid"]):
        raise ValueError("catalog socket geometry differs from model")
    expected = {o["code"]: o for o in fields["options"]}
    if len(screws.options) != len(expected):
        raise ValueError("catalog option coverage mismatch")
    for option in screws.options:
        if (option.code not in expected
                or any(getattr(option, k) != v for k, v in expected[option.code].items())):
            raise ValueError("socket code, length, pack or price differs from catalog")


def catalog_lot(report, selected, code, stations, per_station, *, cad_g=None):
    """Independently recompute the pack count and mass allowance per installation."""
    item, = [r for r in report["rows"] if r["code"] == code and not r["issues"]]
    required = stations*per_station
    size = item["pack_size"]
    packs = (required+size-1)//size
    amount = Decimal(str(item["pack_price"]))*packs
    expected = dict(code=code, length_mm=item["length_mm"], required=required, packs=packs,
                    quantity=packs*size, surplus=packs*size-required)
    supply = selected["supply"]
    if (selected["code"] != code or any(supply[k] != v for k, v in expected.items())
            or not math.isclose(supply["cost"], float(amount), rel_tol=1e-12)):
        raise ValueError("socket purchase lot differs from the station count or catalog pack price")
    allowance = selected["nominal_blank_kg"]*1000
    peak = max(item["mass_g"], cad_g or 0)*per_station
    if not math.isfinite(allowance) or peak > allowance+1e-8:
        raise ValueError("socket pair exceeds the trial mass allowance")
    return dict(**expected, stations=stations, per_station=per_station, currency=report["currency"],
                pack_price=item["pack_price"], cost=float(amount), catalog_installed_g=required*item["mass_g"],
                mass_allowance_per_station_g=allowance, cad_mass_checked=cad_g is not None,
                purchase_authorized=False)


def review_socket(report, evidence, native, configuration, part, volume_mm3):
    """Cross-check the verified native BOM, material mapping and the STEP volume."""
    assembly, = [a for a in evidence["assemblies"] if a["name"] == "ReceiverBridge"]
    bom, = assembly["boms"]
    view = bom["drawing_bom_verification"]
    drawing, = [v for v in evidence["drawings"] if v["file"] == view["file"]]
    hashes = {**native, view["file"]: view["sha256"]}
    if (assembly["file"] not in native or bom["native_sha256"] != native or bom["configuration"] != configuration
            or bom["status"] != "verified" or bom["source"] != "cad" or bom["drawing"] != view["file"]
            or drawing["native"]["status"] != "verified" or drawing["native"]["native_sha256"] != hashes
            or drawing["native"]["dangling"] != 0):
        raise ValueError("socket review does not match the assembly and drawing")
    model, = [m for m in evidence["models"] if m["name"] == part["name"]]
    code = part["part_no"]
    row, = [r for r in view["rows"] if r["file"] == model["file"] or r["part_no"].casefold() == code.casefold()]
    if (model["file"] not in native or Path(model["file"]) != Path(assembly["file"]).with_name(part["name"]+".SLDPRT")
            or Path(assembly["file"]).name != "ReceiverBridge.SLDASM"
            or model["regen"] != "ok" or model["errors"] or model["kind"] != "part"
            or row["part_no"] != code or row["file"] != model["file"] or row["qty"] != 2
            or row["material"] != part["material"] or row["title"] != part["title"]):
        raise ValueError("socket model, number, material or quantity differs from BOM")
    item, = [r for r in report["rows"] if r["code"] == code and not r["issues"]]
    balance = model["mass_balance"]
    rho = balance["effective_density_kg_m3"]
    weight = balance["cad_mass_kg"]
    grade = part["material"]
    if (balance["grade"] != grade or balance["spec_density_kg_m3"] != density(grade)
            or not balance["native_material"] or not math.isfinite(rho) or rho <= 0
            or not math.isfinite(weight) or weight <= 0
            or not math.isclose(volume_mm3, balance["cad_volume_mm3"], abs_tol=1e-6, rel_tol=1e-7)
            or not math.isclose(volume_mm3*rho/1e9, weight, rel_tol=1e-6)):
        raise ValueError("socket mass balance and STEP geometry disagree")
    native_g = weight*1000
    nominal_g = volume_mm3*density(grade)/1e6
    return dict(code=code, quantity=row["qty"], catalog_g=item["mass_g"], model_g=nominal_g,
                cad_g=native_g, cad_minus_catalog_g=native_g-item["mass_g"],
                density_effect_g=native_g-nominal_g, catalog_material=report["catalog_material"],
                model_grade=grade, native_material=balance["native_material"], density_kg_m3=rho,
                drawing=view["file"], drawing_sha256=view["sha256"], bom_matched=True,
                mass_verified=False, material_verified=False, production_release=False)
