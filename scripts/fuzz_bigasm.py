"""随机大装配出图回归：夹具板（底板 + 8–50 种支座，各带螺钉）与分层装配（若干种子装配各放几套 + 零散件）。
检查明细表续排/续页、序号排布（选视图、四周槽位分配）、子装配按零件画出。
用法：uv run python scripts/fuzz_bigasm.py <种子> <个数>（每个样例数秒，replay 每个种子跑 6 个）。"""
import collections
import json
import math
import random
import sys
import tempfile
import traceback

import _fuzzhook
from cadmcp.detailing import dim_line_overlaps, plan_assembly_drawing, view_overlaps
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.render_svg import render

rng = random.Random(int(sys.argv[1]) * 7919 + 17)
N = int(sys.argv[2])
stats = collections.Counter()
bad = []
errs = collections.Counter()
BRG = {"BRG-6204": (20, 47, 14), "BRG-6205": (25, 52, 15), "BRG-6206": (30, 62, 16)}


def fixture(n):
    """底板 + K 种支座（同种可重复），每个支座两个螺钉：网格或错落。"""
    kinds = rng.randint(8, 50)
    count = kinds + rng.randint(0, kinds // 3)
    side = math.ceil(math.sqrt(count))
    pitch = rng.choice([55, 60, 70])
    L = side * pitch + 40
    jitter = rng.random() < .4
    cells = []
    for i in range(count):
        x = -L / 2 + 20 + pitch * (i % side) + pitch / 2 + (rng.uniform(-5, 5) if jitter else 0)
        y = -L / 2 + 20 + pitch * (i // side) + pitch / 2 + (rng.uniform(-5, 5) if jitter else 0)
        cells.append((round(x), round(y)))
    parts = [{"name": f"FB{n}", "part_no": f"FB-{n}", "title": "夹具底板", "material": "Q235",
              "base": {"type": "extrude", "profile": {"shape": "rect", "width": L, "height": L}, "thickness": rng.choice([20, 25, 30])},
              "features": [{"feature": "hole", "name": "M6", "type": "tapped", "size": "M6", "depth": 12,
                            "positions": [[x + dx, y] for x, y in cells for dx in (-15, 15)]}]}]
    T = parts[0]["base"]["thickness"]
    hs = {}
    for k in range(kinds):
        hs[k] = rng.choice([15, 20, 25, 30, 40, 50])
        parts.append({"name": f"FS{n}_{k}", "part_no": f"FS-{n}-{k + 1:02d}", "title": f"支座{k + 1}", "material": "45#",
                      "base": {"type": "extrude", "profile": {"shape": "rect", "width": 44, "height": rng.choice([24, 28, 32])},
                               "thickness": hs[k]},
                      "features": [{"feature": "hole", "name": "C", "type": "counterbore", "size": "M6",
                                    "positions": [[-15, 0], [15, 0]]}]})
    comps = [{"id": "base", "source": f"part:FB{n}"}]
    for i, (x, y) in enumerate(cells):
        k = i if i < kinds else rng.randrange(kinds)
        comps.append({"id": f"b{i}", "source": f"part:FS{n}_{k}", "place": {"offset": [x, y, T]}})
        comps += [{"id": f"s{i}_{j}", "source": "lib:SHCS-M6x20", "place": {"offset": [x + dx, y, T + hs[k]]}}
                  for j, dx in enumerate((-15, 15))]
    return parts, [], comps


def bearing_unit(n, u):
    code = rng.choice(list(BRG))
    di, do, B = BRG[code]
    W, H, T = rng.choice([100, 120]), rng.choice([80, 100]), rng.choice([B + 2, B + 6])
    parts = [{"name": f"US{n}_{u}", "part_no": f"US-{n}-{u}", "title": "轴承座", "material": "HT200",
              "base": {"type": "extrude", "profile": {"shape": "rect", "width": W, "height": H}, "thickness": T},
              "features": [{"feature": "hole", "name": "Seat", "type": "simple", "size": do, "tolerance": "H7", "positions": [[0, 0]]},
                           {"feature": "hole", "name": "M6", "type": "tapped", "size": "M6", "depth": 12,
                            "positions": [[sx * (W / 2 - 15), sy * (H / 2 - 15)] for sx in (-1, 1) for sy in (-1, 1)]}]},
             {"name": f"UA{n}_{u}", "part_no": f"UA-{n}-{u}", "title": "轴", "material": "45#",
              "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": rng.choice([40, 50, 60]), "diameter": di, "tolerance": "k6"},
                                                               {"length": 10, "diameter": di + 7}]}}]
    comps = [{"id": "shaft", "source": f"part:UA{n}_{u}"}, {"id": "brg", "source": f"lib:{code}", "place": {"offset": [0, 0, 5]}},
             {"id": "seat", "source": f"part:US{n}_{u}", "place": {"offset": [0, 0, 5]}}]
    comps += [{"id": f"s{i}", "source": "lib:SHCS-M6x20", "place": {"offset": [sx * (W / 2 - 15), sy * (H / 2 - 15), 5 + T]}}
              for i, (sx, sy) in enumerate((sx, sy) for sx in (-1, 1) for sy in (-1, 1))]
    return parts, {"name": f"UB{n}_{u}", "part_no": f"UB-{n}-{u}", "title": "轴承座组件", "components": comps}, (W, H)


def pin_unit(n, u):
    W, H, T = rng.choice([80, 100]), rng.choice([60, 80]), rng.choice([15, 20])
    d = rng.choice([10, 12, 16])
    parts = [{"name": f"PP{n}_{u}", "part_no": f"PP-{n}-{u}", "title": "销座板", "material": "Q235",
              "base": {"type": "extrude", "profile": {"shape": "rect", "width": W, "height": H}, "thickness": T},
              "features": [{"feature": "hole", "name": "Pin", "type": "simple", "size": d, "tolerance": "H7", "positions": [[0, 0]]}]},
             {"name": f"PN{n}_{u}", "part_no": f"PN-{n}-{u}", "title": "销", "material": "45#",
              "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": T + 10, "diameter": d, "tolerance": "m6"},
                                                               {"length": 6, "diameter": d + 6}]}}]
    comps = [{"id": "plate", "source": f"part:PP{n}_{u}"}, {"id": "pin", "source": f"part:PN{n}_{u}", "place": {"offset": [0, 0, -5]}}]
    return parts, {"name": f"UP{n}_{u}", "part_no": f"UP-{n}-{u}", "title": "定位销组件", "components": comps}, (W, H)


def hierarchy(n):
    """底板上放 2–4 种子装配（各 1–3 套）和若干零散垫块。"""
    parts, subs, units = [], [], []
    for u in range(rng.randint(2, 4)):
        p, a, size = (bearing_unit if rng.random() < .6 else pin_unit)(n, u)
        parts += p
        subs.append(a)
        units += [(a["name"], size)] * rng.randint(1, 3)
    loose = rng.randint(0, 6)
    for k in range(loose):
        parts.append({"name": f"LP{n}_{k}", "part_no": f"LP-{n}-{k}", "title": f"垫块{k + 1}", "material": "45#",
                      "base": {"type": "extrude", "profile": {"shape": "rect", "width": 30, "height": 20}, "thickness": rng.choice([8, 10, 12])}})
    pitch = max(max(s) for _, s in units) + 30
    L = pitch * len(units) + 60
    Wb = max(s[1] for _, s in units) + 80
    parts.append({"name": f"HB{n}", "part_no": f"HB-{n}", "title": "底板", "material": "Q235",
                  "base": {"type": "extrude", "profile": {"shape": "rect", "width": L, "height": Wb}, "thickness": 20}})
    comps = [{"id": "base", "source": f"part:HB{n}"}]
    for i, (name, _) in enumerate(units):
        comps.append({"id": f"u{i}", "source": f"asm:{name}", "place": {"offset": [-L / 2 + 30 + pitch * (i + .5), 0, 20]}})
    for k in range(loose):
        comps.append({"id": f"l{k}", "source": f"part:LP{n}_{k}",
                      "place": {"offset": [-L / 2 + 30 + 40 * k, Wb / 2 - 20, 20]}})
    return parts, subs, comps


for n in range(N):
    parts, subs, comps = (fixture if rng.random() < .5 else hierarchy)(n)
    asm = {"name": f"BA{n}", "part_no": f"BA-{n}", "title": "大装配", "components": comps}
    if not _fuzzhook.sample(n, {"asm": asm, "subs": subs, "parts": parts}):
        continue
    try:
        svc = CadService.from_config(None, None, tempfile.mkdtemp())
        svc.change_begin("F")
        for d in parts:
            svc.build(PartSpec.model_validate(d))
        for s_ in subs:
            svc.build(AssemblySpec.model_validate(s_))
        svc.build(AssemblySpec.model_validate(asm))
        a = svc._models()[asm["name"]].resolved
        plan = plan_assembly_drawing(DrawingSpec(model=asm["name"]), a)
        svg, out = render(plan, a)
        vo = view_overlaps(plan) + [("collinear", a_, b_) for a_, b_ in dim_line_overlaps(plan)]
        spec = {"parts": parts, "subs": subs, "asm": asm}
        if vo:
            stats["viewclash"] += 1
            bad.append((n, "viewclash", vo[:3], None, spec))
        elif out["crossings"] or out["collisions"]:
            stats["overlap"] += 1
            bad.append((n, "overlap", out["crossings"][:3], out["collisions"][:3], spec))
        elif out.get("dash_crossings"):
            stats["dash"] += 1
            bad.append((n, "dash", out["dash_crossings"][:3], None, spec))
        elif out.get("frame_clashes") or out.get("outside"):
            stats["frame"] += 1
            bad.append((n, "frame", (out.get("frame_clashes") or [])[:3] + (out.get("outside") or [])[:3], None, spec))
        else:
            stats["ok"] += 1
    except CadError as e:
        stats["caderror"] += 1
        errs[str(e)[:80]] += 1
    except Exception:
        stats["crash"] += 1
        bad.append((n, "crash", traceback.format_exc().splitlines()[-3:], None, {"parts": parts, "subs": subs, "asm": asm}))
print(stats)
print(errs.most_common(5))
for b in bad[:12]:
    print(b[0], b[1], b[2], b[3])
    print(json.dumps(b[4], ensure_ascii=False))
