"""Metric fastener hole standards used to expand hole callouts.

Clearance: ISO 273 medium. Counterbore: for ISO 4762 / GB/T 70.1 socket head cap screws.
Tap drill: coarse thread unless a supported fine pitch is explicitly specified.
"""
from __future__ import annotations

from .errors import SPEC_INVALID, CadError

# size: (tap_drill, clearance_medium, cbore_dia, cbore_depth, csink_dia)
# 沉孔两列取 GB/T 152.3-1988 表 1（适用于 GB/T 70 内六角圆柱头螺钉）的 d2×t，公差带 H13。两来源逐格一致：
# https://www.164580.com/info_26231.html （M1.6–M36）；https://www.jlcfa.com/mcbook/5-1-43.htm （M4 起）。未核标准原文。
METRIC = {
    "M3": (2.5, 3.4, 6.0, 3.4, 6.3),
    "M4": (3.3, 4.5, 8.0, 4.6, 8.4),
    "M5": (4.2, 5.5, 10.0, 5.7, 10.4),
    "M6": (5.0, 6.6, 11.0, 6.8, 12.6),
    "M8": (6.8, 9.0, 15.0, 9.0, 17.3),
    "M10": (8.5, 11.0, 18.0, 11.0, 20.0),
    "M12": (10.2, 13.5, 20.0, 13.0, 24.0),
    "M16": (14.0, 17.5, 26.0, 17.5, 32.0),
    "M20": (17.5, 22.0, 33.0, 21.5, 40.0),
}


def _row(size: str):
    key = size.upper()
    if key not in METRIC:
        raise CadError(SPEC_INVALID, f"未知公制规格 {size!r}", hint=f"支持：{sorted(METRIC)}")
    return METRIC[key]


# 细牙内螺纹：规格 → (公称直径, 钻头直径, 标注)。未列出的细牙一律报不支持，不套粗牙。
# M8×1.0 钻 7.0，D1 范围 6.918–7.153（TD1 0.236）。
# 其余三档（气缸杆端螺纹）底孔取常用钻头，6H 小径范围 D1min–D1max（D1min = D − 1.0825P，GB/T 196；
# 公差 TD1 见 GB/T 197 / ISO 965-1，P1.25 为 0.265、P1.5 为 0.300）：
#   M10×1.25  钻 8.8   8.647–8.912
#   M12×1.25  钻 10.8  10.647–10.912
#   M16×1.5   钻 14.5  14.376–14.676
# 钻头直径与 D1min：https://www.slideshare.net/ghosh1975/metric-thread-finepdf （Maryland Metrics 表），
# 钻头另核 https://miniwebtool.com/zh-cn/%E6%94%BB%E4%B8%9D%E5%BA%95%E5%AD%94%E5%B0%BA%E5%AF%B8%E8%A1%A8/ 。
# D1 范围：https://amesweb.info/Screws/metric-internal-thread-dimensions-chart.aspx ，
# M10/M12 另核 https://es.scribd.com/document/249117787/METRICS-Thread-Dimensions （经搜索摘要）；
# M16×1.5 上限的第二来源是按 https://www.machiningdoctor.com/threadinfo/?tid=2031 的 6G 值 14.408–14.708
# 扣除基本偏差 0.032 反推（间接）。未核对标准原文。
FINE_TAP = {
    "M8×1.0": (8.0, 7.0, "M8×1.0"),
    "M10×1.25": (10.0, 8.8, "M10×1.25"),
    "M12×1.25": (12.0, 10.8, "M12×1.25"),
    "M16×1.5": (16.0, 14.5, "M16×1.5"),
}


def tapped_size(size: str) -> tuple[float, float, str]:
    """Nominal diameter, pilot and label. Validate the entire size before parsing."""
    key = size.upper().replace("X", "×")
    if fine := FINE_TAP.get("M8×1.0" if key == "M8×1" else key):
        return fine
    # M14×2 cut tap only. Clearance and head recesses need their own data.
    # https://guhring.com/Catalogs/CatalogPDF/d7e5c785-9387-4f7f-8b74-1027acf57ff2#page=4
    drill = 12.0 if key == "M14" else _row(size)[0]
    return float(key[1:]), drill, key


def tap_drill(size: str) -> float:
    return tapped_size(size)[1]


# 内六角圆柱头螺钉 (头径 dk, 头高 k, 内六角对边 s)，ISO 4762 / GB/T 70.1；光面头径公称值。
# 核对：fasten.it DIN EN ISO 4762 表与 royasutton.github.io/omdl 的 ISO 4762 数据表，两处一致。未核对标准原文。
SOCKET_HEAD = {"M3": (5.5, 3, 2.5), "M4": (7, 4, 3), "M5": (8.5, 5, 4), "M6": (10, 6, 5), "M8": (13, 8, 6),
               "M10": (16, 10, 8), "M12": (18, 12, 10), "M16": (24, 16, 14), "M20": (30, 20, 17)}
# 内六角扳手 对边 s → (对角 e 最大值, 短臂长 l2)，ISO 2936:2001 表 1。
# 核对：ISO 2936:2001 官方预览页表 1 与 fasten.it DIN ISO 2936 表，短臂长一致（2014 版未核对）。
HEX_KEY = {2.5: (2.82, 20.5), 3: (3.39, 23), 4: (4.53, 29), 5: (5.67, 33), 6: (6.81, 38), 8: (9.09, 44),
           10: (11.37, 50), 14: (15.93, 70), 17: (19.35, 80)}


def clearance(size: str) -> float:
    return _row(size)[1]


def counterbore(size: str) -> tuple[float, float]:
    r = _row(size)
    return r[2], r[3]


def countersink(size: str) -> float:
    return _row(size)[4]


def is_metric(size: str) -> bool:
    return size.upper() in METRIC


# ---------- 轴类 ----------
# GB/T 1095-2003 普通平键键槽：轴径 (d_min, d_max] → (键宽 b, 键高 h, 轴槽深 t1)
KEYWAY = [
    (6, 8, 2, 2, 1.2), (8, 10, 3, 3, 1.8), (10, 12, 4, 4, 2.5), (12, 17, 5, 5, 3.0), (17, 22, 6, 6, 3.5),
    (22, 30, 8, 7, 4.0), (30, 38, 10, 8, 5.0), (38, 44, 12, 8, 5.0), (44, 50, 14, 9, 5.5), (50, 58, 16, 10, 6.0),
    (58, 65, 18, 11, 7.0), (65, 75, 20, 12, 7.5), (75, 85, 22, 14, 9.0), (85, 95, 25, 14, 9.0),
    (95, 110, 28, 16, 10.0),
]
# GB/T 1096 平键长度系列
KEY_LENGTHS = [6, 8, 10, 12, 14, 16, 18, 20, 22, 25, 28, 32, 36, 40, 45, 50, 56, 63, 70, 80, 90, 100, 110, 125,
               140, 160, 180, 200, 220, 250]
# GB/T 894 轴用弹性挡圈沟槽：轴径 d → (槽底径 d2, 槽宽 m)。沟槽尺寸与 DIN 471 普通型一致；
# 24/26/36/38/42/48/52/56/58/62/63/68/72/78 按 DIN 471（2011）普通型表补录（来源：fasten.it 转载表，
# 已有各行与该表逐一相符）。3–9/11/13/19/21/29/34/82/85/88/90/95/100 按两个独立来源补录：fasten.it DIN 471（2011）
# 转载表与 Westfield Fasteners DIN 471 规格表逐值一致；唯 Φ90 fasten.it 印 85.5、Westfield 印 86.5，取 86.5
# （槽深 t = 1.75 自洽：90 − 2×1.75）。Φ92 只见于一个来源，不录。23/27/31/33/37/39/41/43/44/46/47 等不在 DIN 471 系列。
CIRCLIP_GROOVE = {
    3: (2.8, 0.5), 4: (3.8, 0.5), 5: (4.8, 0.7), 6: (5.7, 0.8), 7: (6.7, 0.9), 8: (7.6, 0.9), 9: (8.6, 1.1),
    11: (10.5, 1.1), 13: (12.4, 1.1), 19: (18.0, 1.3), 21: (20.0, 1.3), 29: (27.6, 1.6), 34: (32.3, 1.6),
    82: (78.5, 2.65), 85: (81.5, 3.15), 88: (84.5, 3.15), 90: (86.5, 3.15), 95: (91.5, 3.15), 100: (96.5, 3.15),
    10: (9.6, 1.1), 12: (11.5, 1.1), 14: (13.4, 1.1), 15: (14.3, 1.1), 16: (15.2, 1.1), 17: (16.2, 1.1),
    18: (17.0, 1.3), 20: (19.0, 1.3), 22: (21.0, 1.3), 24: (22.9, 1.3), 25: (23.9, 1.3), 26: (24.9, 1.3),
    28: (26.6, 1.6), 30: (28.6, 1.6), 32: (30.3, 1.6), 35: (33.0, 1.6), 36: (34.0, 1.85), 38: (36.0, 1.85),
    40: (37.5, 1.85), 42: (39.5, 1.85), 45: (42.5, 1.85), 48: (45.5, 1.85), 50: (47.0, 2.15), 52: (49.0, 2.15),
    55: (52.0, 2.15), 56: (53.0, 2.15), 58: (55.0, 2.15), 60: (57.0, 2.15), 62: (59.0, 2.15), 63: (60.0, 2.15),
    65: (62.0, 2.65), 68: (65.0, 2.65), 70: (67.0, 2.65), 72: (69.0, 2.65), 75: (72.0, 2.65), 78: (75.0, 2.65),
    80: (76.5, 2.65),
}
CIRCLIP_GROOVE = dict(sorted(CIRCLIP_GROOVE.items()))


# GB/T 1095 轮毂槽深 t2（按键宽 b）
HUB_T2 = {2: 1.0, 3: 1.4, 4: 1.8, 5: 2.3, 6: 2.8, 8: 3.3, 10: 3.3, 12: 3.3, 14: 3.8, 16: 4.3, 18: 4.4, 20: 4.9,
          22: 5.4, 25: 5.4, 28: 6.4}


def hub_keyway(d: float, width: float | None = None) -> tuple[float, float]:
    """孔径 d 的轮毂键槽 (b, t2)：b 缺省按 GB/T 1095 查表。"""
    b = width if width is not None else keyway(d)[0]
    if b not in HUB_T2:
        raise CadError(SPEC_INVALID, f"键宽 {b:g} 不在 GB/T 1095 系列 {sorted(HUB_T2)}")
    return float(b), HUB_T2[b]


# GB/T 6403.5 回转面砂轮越程槽（磨外圆）：轴径上限 → (b1, h, r)。TODO(核对原文)：按常用手册值录入
GRINDING_UNDERCUT = [(10, 1.0, 0.2, 0.5), (50, 3.0, 0.4, 1.0), (100, 5.0, 0.8, 2.0), (1e9, 8.0, 1.2, 3.0)]


def grinding_undercut(d: float) -> tuple[float, float, float]:
    """轴径 d 的砂轮越程槽 (b, h, r)。"""
    return next((b, h, r) for hi, b, h, r in GRINDING_UNDERCUT if d <= hi)


def keyway(d: float) -> tuple[float, float, float]:
    for lo, hi, b, h, t1 in KEYWAY:
        if lo < d <= hi:
            return float(b), float(h), t1
    raise CadError(SPEC_INVALID, f"GB/T 1095 无轴径 Φ{d:g} 的平键键槽", hint="轴径范围 6–110；或显式给出 width/depth")


def circlip_groove(d: float) -> tuple[float, float]:
    key = round(d)
    if abs(d - key) > 1e-6 or key not in CIRCLIP_GROOVE:
        near = sorted(CIRCLIP_GROOVE, key=lambda k: abs(k - d))[:2]
        raise CadError(SPEC_INVALID, f"GB/T 894 无轴径 Φ{d:g} 的挡圈槽",
                       hint=f"表中最近的轴径：{sorted(near)}；或在 groove 里同时给出 width/depth（按所选挡圈的槽宽、槽深）")
    return CIRCLIP_GROOVE[key]


# GB/T 193 普通螺纹粗牙螺距；GB/T 196 基本小径 d1 = d − 1.0825·P
COARSE_PITCH = {3: 0.5, 4: 0.7, 5: 0.8, 6: 1.0, 8: 1.25, 10: 1.5, 12: 1.75, 14: 2.0, 16: 2.0, 18: 2.5, 20: 2.5,
                22: 2.5, 24: 3.0, 27: 3.0, 30: 3.5, 33: 3.5, 36: 4.0, 39: 4.0, 42: 4.5, 45: 4.5, 48: 5.0,
                52: 5.0, 56: 5.5, 60: 5.5, 64: 6.0}


def ext_thread(size: str) -> tuple[float, float, float, bool]:
    """M20 / M20x1.5 → (公称直径 d, 螺距 P, 小径 d1, 是否细牙)。"""
    import re
    m = re.fullmatch(r"\s*M\s*(\d+(?:\.\d+)?)\s*(?:[x×X*]\s*(\d+(?:\.\d+)?))?\s*", size)
    if not m:
        raise CadError(SPEC_INVALID, f"螺纹规格 {size!r} 格式不对，应如 M20 或 M20x1.5")
    d = float(m.group(1))
    if m.group(2):
        pitch, fine = float(m.group(2)), True
    else:
        if d not in COARSE_PITCH:
            raise CadError(SPEC_INVALID, f"螺纹 {size}：M{d:g} 无粗牙螺距数据", hint="写明螺距，如 M{d:g}x1.5")
        pitch, fine = COARSE_PITCH[d], False
    return d, pitch, round(d - 1.0825 * pitch, 3), fine


# ---------------- GB/T 1800.1/1800.2（ISO 286）极限与配合 ----------------
# 公称尺寸分段（mm，上限，含）：≤3、>3–6、…、>400–500
_SIZE_STEPS = (3, 6, 10, 18, 30, 50, 80, 120, 180, 250, 315, 400, 500)
# 标准公差 IT5–IT11（µm）
_IT = {
    5: (4, 5, 6, 8, 9, 11, 13, 15, 18, 20, 23, 25, 27),
    6: (6, 8, 9, 11, 13, 16, 19, 22, 25, 29, 32, 36, 40),
    7: (10, 12, 15, 18, 21, 25, 30, 35, 40, 46, 52, 57, 63),
    8: (14, 18, 22, 27, 33, 39, 46, 54, 63, 72, 81, 89, 97),
    9: (25, 30, 36, 43, 52, 62, 74, 87, 100, 115, 130, 140, 155),
    10: (40, 48, 58, 70, 84, 100, 120, 140, 160, 185, 210, 230, 250),
    11: (60, 75, 90, 110, 130, 160, 190, 220, 250, 290, 320, 360, 400),
}
# 轴的基本偏差（µm）：d–h 为上偏差 es，k–p 为下偏差 ei（k 取 IT4–IT7 的值）
_SHAFT_ES = {
    "d": (-20, -30, -40, -50, -65, -80, -100, -120, -145, -170, -190, -210, -230),
    "e": (-14, -20, -25, -32, -40, -50, -60, -72, -85, -100, -110, -125, -135),
    "f": (-6, -10, -13, -16, -20, -25, -30, -36, -43, -50, -56, -62, -68),
    "g": (-2, -4, -5, -6, -7, -9, -10, -12, -14, -15, -17, -18, -20),
    "h": (0,) * 13,
}
_SHAFT_EI = {
    "k": (0, 1, 1, 1, 2, 2, 2, 3, 3, 4, 4, 4, 5),
    "m": (2, 4, 6, 7, 8, 9, 11, 13, 15, 17, 20, 21, 23),
    "n": (4, 8, 10, 12, 15, 17, 20, 23, 27, 31, 34, 37, 40),
    "p": (6, 12, 15, 18, 22, 26, 32, 37, 43, 50, 56, 62, 68),
}


# 轴 a 的基本偏差 es（µm，GB/T 1800.1 表 8，按细分尺寸段：上限, es）
_SHAFT_A = ((3, -270), (6, -270), (10, -280), (18, -290), (30, -300), (40, -310), (50, -320), (65, -340),
            (80, -360), (100, -380), (120, -410), (140, -460), (160, -520), (180, -580))


def _size_index(d: float) -> int:
    if d <= 0 or d > 500:
        raise ValueError(f"公称尺寸 {d:g} 超出 GB/T 1800 表格范围（0–500 mm）")
    return next(i for i, hi in enumerate(_SIZE_STEPS) if d <= hi + 1e-9)


def limit_deviations(d: float, code: str) -> tuple[float, float] | None:
    """公差带代号（如 H7、k6、JS7、g6）→ (上极限偏差, 下极限偏差)，单位 mm（GB/T 1800.2）。
    支持轴 d e f g h js k m n p、孔 D E F G H JS K M N P，标准公差等级 IT5–IT11；表外返回 None。"""
    import re as _re
    m = _re.fullmatch(r"([A-Za-z]{1,2})(\d{1,2})", code.strip())
    if not m:
        return None
    letter, grade = m.group(1), int(m.group(2))
    if grade not in _IT:
        return None
    try:
        i = _size_index(d)
    except ValueError:
        return None
    it = _IT[grade][i]
    lo = letter.lower()
    hole = letter[0].isupper()
    if lo == "a" and not hole:  # 轴 a（矩形花键大径 a11 用）：基本偏差按细分尺寸段
        es = next(v for hi, v in _SHAFT_A if d <= hi + 1e-9) if d <= _SHAFT_A[-1][0] else None
        if es is None:
            return None
        return es / 1000.0, (es - it) / 1000.0
    if lo == "js":
        half = (it - 1) / 2 if it % 2 and grade >= 7 else it / 2  # IT7–IT11 且 IT 为奇数时取 (IT−1)/2（GB/T 1800.1）
        es, ei = half, -half
    elif lo in _SHAFT_ES:
        es = _SHAFT_ES[lo][i]
        ei = es - it
        if hole:  # A–H：EI = −es
            es, ei = -ei, -es
    elif lo in _SHAFT_EI:
        ei = _SHAFT_EI[lo][i] if not (lo == "k" and (grade > 7 or grade < 4)) else 0
        es = ei + it
        if hole and ((lo in ("k", "m", "n") and grade > 8) or (lo == "p" and grade > 7)):
            # 高于 IT8 的 K、N：ES = 0；M：ES = −m；高于 IT7 的 P：ES = −p（无 Δ）
            up = 0 if lo in ("k", "n") else -_SHAFT_EI[lo][i]
            return up / 1000.0, (up - it) / 1000.0
        if hole:  # K/M/N ≤ IT8、P ≤ IT7：ES = −ei + Δ，Δ = ITn − IT(n−1)（≤3 mm 时 Δ = 0）
            delta = 0 if i == 0 or grade - 1 not in _IT else it - _IT[grade - 1][i]
            if lo == "k" and grade <= 3:
                delta = 0
            up = -_SHAFT_EI[lo][i] + delta
            if lo == "k" and i == 0:
                up = 0
            es, ei = up, up - it
    else:
        return None
    return es / 1000.0, ei / 1000.0


def fmt_deviation(v: float) -> str:
    """极限偏差文字：零写 0，其余带符号保留三位小数（GB/T 4458.5）。"""
    if abs(v) < 5e-7:
        return "0"
    t = f"{v:+.4f}"
    return t[:-1] if t.endswith("0") else t  # 一般三位小数；js5/js6 的半微米保留第四位


def tol_text(v: float, code: str) -> str:
    """无 Φ 的配合尺寸（键槽宽等）：6N9 → 6N9(0/-0.030)；表外只写代号。"""
    lim = limit_deviations(v, code)
    return f"{v:g}{code}" + (f"({fmt_deviation(lim[0])}/{fmt_deviation(lim[1])})" if lim else "")


def fit_text(d: float, code: str | None) -> str:
    """Φ20k6 → Φ20k6(+0.015/+0.002)；无公差带或表外时只写代号。"""
    if not code:
        return f"Φ{d:g}"
    lim = limit_deviations(d, code)
    if lim is None:
        return f"Φ{d:g}{code}"
    return f"Φ{d:g}{code}({fmt_deviation(lim[0])}/{fmt_deviation(lim[1])})"


# 中心孔（GB/T 145-2001，等同 ISO 866）：d → (A 型 D, A 型 l1, B 型 D2, B 型 l1)，mm
# A 型 D 与 B 型 D2 已对照 IS 2473:1975（等同 ISO 866）表 2.1/2.2 核实；l1 未核实（出图不用）
CENTER_HOLES = {1.0: (2.12, 0.97, 3.15, 1.27), 1.6: (3.35, 1.52, 5.0, 1.99), 2.0: (4.25, 1.95, 6.3, 2.54),
                2.5: (5.3, 2.42, 8.0, 3.2), 3.15: (6.7, 3.07, 10.0, 4.03), 4.0: (8.5, 3.9, 12.5, 5.05),
                6.3: (13.2, 5.98, 18.0, 7.36), 10.0: (21.2, 9.7, 28.0, 11.66)}
# 按轴端直径推荐中心孔 d（常用经验，选用参考）
_CH_BY_DIA = ((8, 1.0), (12, 1.6), (18, 2.0), (30, 2.5), (50, 3.15), (80, 4.0), (120, 6.3))


# C 型带螺纹中心孔（GB/T 145-2001 表 3，等同 DIN 332-2）：螺纹 → (D1, D2, D3, l, t 参考)，mm
# 两个独立来源（易紧通 GB/T 145-2001 全文页、mechtool.cn 60°中心孔表）60 个数值逐一一致；
# 按锥角自洽：t = (D2 − D1)/2 / tan30°（60° 锥深；唯 M24 表列 8.0、按锥角算 7.1，照录。t 为参考值，出图不用），D3 为 120° 护锥口径（GB/T 4459.5 标记 CM10L30/16.3 中的 16.3）
CENTER_HOLES_C = {"M3": (3.2, 5.3, 5.8, 2.6, 1.8), "M4": (4.3, 6.7, 7.4, 3.2, 2.1), "M5": (5.3, 8.1, 8.8, 4.0, 2.4),
                  "M6": (6.4, 9.6, 10.5, 5.0, 2.8), "M8": (8.4, 12.2, 13.2, 6.0, 3.3), "M10": (10.5, 14.9, 16.3, 7.5, 3.8),
                  "M12": (13.0, 18.1, 19.8, 9.5, 4.4), "M16": (17.0, 23.0, 25.3, 12.0, 5.2),
                  "M20": (21.0, 28.4, 31.3, 15.0, 6.4), "M24": (26.0, 34.2, 38.0, 18.0, 8.0)}


def center_hole_c(thread: str, length: float) -> dict:
    """C 型中心孔：返回 {type, thread, d（螺纹公称）, D（=D3 护锥口径）, D1, D2, l, t, L, code}，code 如 CM10L30/16.3。"""
    t_ = thread.strip().upper()
    if t_ not in CENTER_HOLES_C:
        raise ValueError(f"C 型中心孔螺纹 {thread} 不在 GB/T 145 系列 {list(CENTER_HOLES_C)} 中")
    D1, D2, D3, l_, t = CENTER_HOLES_C[t_]
    return {"type": "C", "thread": t_, "d": float(t_[1:]), "D": D3, "D1": D1, "D2": D2, "l": l_, "t": t, "L": length,
            "code": f"C{t_}L{length:g}/{D3:g}"}


def center_hole(kind: str, d: float | None, end_dia: float) -> dict:
    """中心孔尺寸与标记：kind A | B；d=None 时按轴端直径推荐。返回 {type, d, D, l1, code}，code 如 B2.5/8。"""
    if d is None:
        d = next((v for lim, v in _CH_BY_DIA if end_dia <= lim), 10.0)
    if d not in CENTER_HOLES:
        raise ValueError(f"中心孔 d={d:g} 不在 GB/T 145 系列 {sorted(CENTER_HOLES)} 中")
    Da, la, Db, lb = CENTER_HOLES[d]
    D, l1 = (Da, la) if kind == "A" else (Db, lb)
    return {"type": kind, "d": d, "D": D, "l1": l1, "code": f"{kind}{d:g}/{D:g}"}


# GB/T 1144-2001 矩形花键基本尺寸系列（表 1）：小径 d → (轻系列 (N, D, B, C, r) | None, 中系列 (N, D, B, C, r))。
# 来源：mechtool.cn 转载表 + 嘉立创 FA 机械设计手册（规格两源一致；d=92 的 B 取 14，系列递增，另一源写 11 为笔误）。原文待核。
RECT_SPLINE = {
    11: (None, (6, 14, 3, 0.2, 0.1)),
    13: (None, (6, 16, 3.5, 0.2, 0.1)),
    16: (None, (6, 20, 4, 0.3, 0.2)),
    18: (None, (6, 22, 5, 0.3, 0.2)),
    21: (None, (6, 25, 5, 0.3, 0.2)),
    23: ((6, 26, 6, 0.2, 0.1), (6, 28, 6, 0.3, 0.2)),
    26: ((6, 30, 6, 0.3, 0.2), (6, 32, 6, 0.4, 0.3)),
    28: ((6, 32, 7, 0.3, 0.2), (6, 34, 7, 0.4, 0.3)),
    32: ((8, 36, 6, 0.3, 0.2), (8, 38, 6, 0.4, 0.3)),
    36: ((8, 40, 7, 0.3, 0.2), (8, 42, 7, 0.4, 0.3)),
    42: ((8, 46, 8, 0.3, 0.2), (8, 48, 8, 0.4, 0.3)),
    46: ((8, 50, 9, 0.3, 0.2), (8, 54, 9, 0.5, 0.4)),
    52: ((8, 58, 10, 0.4, 0.3), (8, 60, 10, 0.5, 0.4)),
    56: ((8, 62, 10, 0.4, 0.3), (8, 65, 10, 0.5, 0.4)),
    62: ((8, 68, 12, 0.4, 0.3), (8, 72, 12, 0.6, 0.5)),
    72: ((10, 78, 12, 0.4, 0.3), (10, 82, 12, 0.6, 0.5)),
    82: ((10, 88, 12, 0.4, 0.3), (10, 92, 12, 0.6, 0.5)),
    92: ((10, 98, 14, 0.4, 0.3), (10, 102, 14, 0.6, 0.5)),
    102: ((10, 108, 16, 0.4, 0.3), (10, 112, 16, 0.6, 0.5)),
    112: ((10, 120, 18, 0.5, 0.4), (10, 125, 18, 0.6, 0.5)),
}
# GB/T 1144-2001 表 2 一般用外花键尺寸公差带：装配形式 → (小径 d, 大径 D, 键宽 B)（单源 mechtool.cn，与通行手册一致；原文待核）
SPLINE_FIT_EXT = {"sliding": ("f7", "a11", "d10"), "close_sliding": ("g7", "a11", "f9"), "fixed": ("h7", "a11", "h10")}

# 一般用内花键尺寸公差带（同表）：小径 H7、大径 H10；键槽宽 拉削后不热处理 H9、拉削后热处理 H11
SPLINE_FIT_INT = {False: ("H7", "H10", "H9"), True: ("H7", "H10", "H11")}


def rect_spline_hole(size: str | None, minor: float, series: str | None = None) -> dict:
    """内花键规格：按小径 minor（孔径）查表；size 给定时校验小径 = minor。轻/中两系列都有时缺省取轻系列
    （小径 11–21 只有中系列）。返回同 rect_spline。"""
    if size:
        import re as _re
        m = _re.fullmatch(r"\s*\d+\s*[×xX*]\s*([\d.]+)\s*[×xX*]\s*([\d.]+)\s*[×xX*].*", size)
        if not m:
            raise CadError(SPEC_INVALID, f"花键规格 {size!r} 应写成 N×d×D×B（如 6×23×26×6）")
        if abs(float(m.group(1)) - minor) > 1e-6:
            raise CadError(SPEC_INVALID, f"内花键 {size} 的小径 {float(m.group(1)):g} ≠ 孔径 {minor:g}",
                           hint=f"把孔径改为 {float(m.group(1)):g}")
        return rect_spline(size, float(m.group(2)))
    row = next((v for k, v in RECT_SPLINE.items() if abs(k - minor) < 1e-6), None)
    if row is None:
        raise CadError(SPEC_INVALID, f"GB/T 1144 无小径 Φ{minor:g} 的矩形花键",
                       hint=f"内花键孔径取表中小径 {sorted(RECT_SPLINE)}")
    lt, md = row
    ser = series or ("light" if lt else "medium")
    r_ = lt if ser == "light" else md
    if r_ is None:
        raise CadError(SPEC_INVALID, f"小径 Φ{minor:g} 没有轻系列矩形花键", hint="series 改为 medium")
    return rect_spline(None, r_[1], ser)


def rect_spline(size: str | None, major: float, series: str | None = None) -> dict:
    """矩形花键规格：size = "N×d×D×B"（× 或 x）给定时校验在表内且 D = major；否则按大径 major（轴段直径）查表，
    轻/中两系列都有该大径时须给 series。返回 {N, d, D, B, C, r, series}。"""
    import re as _re
    rows = [(d_, ser, r_) for d_, (lt, md) in RECT_SPLINE.items() for ser, r_ in (("light", lt), ("medium", md)) if r_]
    if size:
        m = _re.fullmatch(r"\s*(\d+)\s*[×xX*]\s*([\d.]+)\s*[×xX*]\s*([\d.]+)\s*[×xX*]\s*([\d.]+)\s*", size)
        if not m:
            raise CadError(SPEC_INVALID, f"花键规格 {size!r} 应写成 N×d×D×B（如 6×23×26×6）")
        N, d_, D, B = int(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4))
        hit = [(d0, ser, r_) for d0, ser, r_ in rows if r_[0] == N and abs(d0 - d_) < 1e-6 and abs(r_[1] - D) < 1e-6
               and abs(r_[2] - B) < 1e-6]
        if not hit:
            near = [f"{r_[0]}×{d0:g}×{r_[1]:g}×{r_[2]:g}" for d0, _, r_ in rows if abs(d0 - d_) < 1e-6]
            raise CadError(SPEC_INVALID, f"GB/T 1144 无矩形花键规格 {size}",
                           hint=f"小径 {d_:g} 的规格：{near or '无'}（轻系列 23–112、中系列 11–112）")
    else:
        hit = [(d0, ser, r_) for d0, ser, r_ in rows if abs(r_[1] - major) < 1e-6 and (series is None or ser == series)]
        if not hit:
            Ds = sorted({r_[1] for _, _, r_ in rows})
            raise CadError(SPEC_INVALID, f"GB/T 1144 无大径 Φ{major:g} 的矩形花键" + (f"（{series} 系列）" if series else ""),
                           hint=f"把轴段直径改为表中大径 {Ds}，或给出 size")
        if len(hit) > 1:
            raise CadError(SPEC_INVALID, f"大径 Φ{major:g} 在轻、中两系列都有，须给 series 或 size",
                           hint="; ".join(f"{ser}: {r_[0]}×{d0:g}×{r_[1]:g}×{r_[2]:g}" for d0, ser, r_ in hit))
    d0, ser, (N, D, B, C, r) = hit[0]
    if abs(D - major) > 1e-6:
        raise CadError(SPEC_INVALID, f"花键 {N}×{d0:g}×{D:g}×{B:g} 的大径 {D:g} ≠ 轴段直径 {major:g}",
                       hint=f"把该轴段直径改为 {D:g}")
    return {"N": N, "d": float(d0), "D": float(D), "B": float(B), "C": C, "r": r, "series": ser}

