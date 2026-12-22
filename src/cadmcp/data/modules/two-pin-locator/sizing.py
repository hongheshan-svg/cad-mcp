"""一面两销定位座的尺寸：销、支承钉、底板和装配组件。坐标原点在底板中心（夹具坐标）。"""
import math

from cadmcp import standards
from cadmcp.errors import CHECKS_NOT_PASSED, SPEC_INVALID, CadError
from cadmcp.fixture_calc import two_pin

PRESS_MM = (6, 8, 10, 12, 16, 20, 25, 30)  # 压入段直径系列
PLATE_T = (20, 25, 30, 40, 50)
BUTTON = dict(press=8, head=12, height=10)  # 自制支承钉
COLLAR_H = 4
EDGE = 14  # 固定孔中心到板边


def _stop(message, code=CHECKS_NOT_PASSED):
    return CadError(code, message, details={"reasons": [message]})


def _inside(point, polygon):
    """点是否落在支承点凸包内。"""
    pts = sorted(set(polygon))

    def half(rows):
        out = []
        for p in rows:
            while len(out) > 1 and ((out[-1][0] - out[-2][0]) * (p[1] - out[-2][1])
                                    - (out[-1][1] - out[-2][1]) * (p[0] - out[-2][0])) <= 0:
                out.pop()
            out.append(p)
        return out[:-1]

    hull = half(pts) + half(pts[::-1])
    area = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(hull, hull[1:] + hull[:1])) / 2
    inside = all((b[0] - a[0]) * (point[1] - a[1]) - (b[1] - a[1]) * (point[0] - a[0]) >= -1e-9
                 for a, b in zip(hull, hull[1:] + hull[:1]))
    return area, inside


def locator(library, *, hole1_mm, hole1_upper, hole1_lower, hole2_mm, hole2_upper, hole2_lower, x1, y1, x2, y2,
            pitch_pm_mm, fixture_pm_mm, land_mm, round_fit, hole_depth_mm, supports, prefix, cg_x=None,
            cg_y=None):
    pitch = math.hypot(x2 - x1, y2 - y1)
    if pitch < 30:
        raise _stop(f"两销中心距 {pitch:g} mm 小于 30，超出本模板范围", SPEC_INVALID)
    calc = two_pin(hole1_mm=hole1_mm, hole1_upper=hole1_upper, hole1_lower=hole1_lower, hole2_mm=hole2_mm,
                   hole2_upper=hole2_upper, hole2_lower=hole2_lower, pitch_mm=pitch, pitch_pm_mm=pitch_pm_mm,
                   fixture_pm_mm=fixture_pm_mm, land_mm=land_mm, round_fit=round_fit)
    press = [next(d for d in PRESS_MM if d >= h - 0.5) for h in (hole1_mm, hole2_mm)]
    collar = [max(p, math.ceil(h)) + 4 for p, h in zip(press, (hole1_mm, hole2_mm))]
    plate_t = next(t for t in PLATE_T if t - 1 >= 1.2 * max(press))
    # 圆销高出支承面的量：先进孔；削边销低 2 mm，装件时逐个对准
    h1 = min(hole_depth_mm - 0.5, max(6, math.ceil(0.8 * hole1_mm)))
    h2 = min(h1 - 2, max(4, math.ceil(0.6 * hole2_mm)))
    pins = [(x1, y1), (x2, y2)]
    points = [(s["x"], s["y"]) for s in supports]
    reasons = []
    for i, p in enumerate(points):
        for j, pin in enumerate(pins):
            gap = math.dist(p, pin) - (BUTTON["head"] + collar[j]) / 2
            if gap < 1:
                reasons.append(f"supports[{i}] 与销 {j + 1} 净距 {gap:.1f} mm，需 1 mm")
        for k in range(i):
            if math.dist(p, points[k]) - BUTTON["head"] < 1:
                reasons.append(f"supports[{k}] 与 supports[{i}] 净距不足 1 mm")
    area, _ = _inside(points[0], points)
    if abs(area) < 100:
        reasons.append(f"支承点接近共线（包围面积 {abs(area):.0f} mm²，需 ≥100），不能确定定位平面")
    cg_checked = cg_x is not None and cg_y is not None
    if (cg_x is None) != (cg_y is None):
        reasons.append("cg_x 与 cg_y 须同时给出")
    elif cg_checked and not _inside((cg_x, cg_y), points)[1]:
        reasons.append(f"工件重心 ({cg_x:g}, {cg_y:g}) 落在支承多边形之外，放件会倾翻")
    if reasons:
        raise CadError(CHECKS_NOT_PASSED, "定位布置不通过：" + "；".join(reasons), details={"reasons": reasons})

    xs, ys = [p[0] for p in pins + points], [p[1] for p in pins + points]
    margin = max(collar) / 2 + 22
    length = 10 * math.ceil(2 * (max(map(abs, xs)) + margin) / 10)
    width = 10 * math.ceil(2 * (max(map(abs, ys)) + margin) / 10)
    names = ["Round", "Diamond"]
    fits = []  # 各压入直径的配合极限偏差
    for d in sorted({*press, BUTTON["press"]}):
        hole, pin = standards.limit_deviations(d, "H7"), standards.limit_deviations(d, "p6")
        fits.append(f"压装配合 Φ{d}H7({standards.fmt_deviation(hole[0])}/{standards.fmt_deviation(hole[1])})/"
                    f"p6({standards.fmt_deviation(pin[0])}/{standards.fmt_deviation(pin[1])})。")
    features = [dict(feature="hole", name=f"{n}Bore", type="simple", size=press[i], tolerance="H7",
                     chamfer=0.5, positions=[list(pins[i])]) for i, n in enumerate(names)]
    features.append(dict(feature="hole", name="ButtonBore", type="simple", size=BUTTON["press"], tolerance="H7",
                         chamfer=0.5, positions=[list(p) for p in points]))
    ex, ey = length / 2 - EDGE, width / 2 - EDGE
    features.append(dict(feature="hole", name="Fix", type="counterbore", size="M8",
                         positions=[[sx * ex, sy * ey] for sx in (-1, 1) for sy in (-1, 1)]))
    angle = round(math.degrees(math.atan2(y2 - y1, x2 - x1)), 4)
    components = [dict(id="plate", source=f"part:{prefix}_Plate")]
    for i, part in enumerate(("RoundPin", "DiamondPin")):
        place = dict(to="plate.CS_Origin", offset=[*pins[i], 1])
        if part == "DiamondPin":  # 销的削平面法向是自身 X，转到两销连线方向
            place["rotate"] = [0, 0, angle]
        components.append(dict(id=f"pin{i + 1}", source=f"part:{prefix}_{part}", place=place))
    components += [dict(id=f"rest{i + 1}", source=f"part:{prefix}_Rest",
                        place=dict(to="plate.CS_Origin", offset=[*p, 1])) for i, p in enumerate(points)]
    cg_note = ("已按给出的重心核对支承多边形" if cg_checked else "未给工件重心，未校核放件是否倾翻")
    return dict(
        **calc, pitch=round(pitch, 4), press1=press[0], press2=press[1], collar1=collar[0], collar2=collar[1],
        plate_t=plate_t, length=length, width=width, shank=plate_t - 1,
        work1=BUTTON["height"] - COLLAR_H + h1, work2=BUTTON["height"] - COLLAR_H + h2, above1=h1, above2=h2,
        rest_d=BUTTON["press"], rest_head=BUTTON["head"], rest_h=BUTTON["height"], collar_h=COLLAR_H,
        support_count=str(len(points)),
        plate_sheet="A1" if max(length, width) > 250 else "auto",  # 大板在小图幅上孔的公差框格会压到外形尺寸线
        fits=fits,
        height=plate_t + BUTTON["height"] + max(0, h1), fix_x=2 * ex, fix_y=2 * ey, features=features, components=components, cg_note=cg_note)
