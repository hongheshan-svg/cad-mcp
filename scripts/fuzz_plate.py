"""随机板件规格出图回归：统计线压字/字压字/崩溃。用法：uv run python scripts/fuzz_plate.py <种子> <个数>；DUMP=n1,n2 打印指定样例规格。
EXTRA=1 扩展特征；CAST=1 改成铸件（零件图 + 毛坯图）。"""
import os, random, sys, traceback, collections
import _fuzzhook
from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.render_svg import render
from cadmcp.errors import CadError
rng = random.Random(int(sys.argv[1]) if len(sys.argv) > 1 else 1)
stats = collections.Counter(); bad = []
for n in range(int(sys.argv[2]) if len(sys.argv) > 2 else 200):
    W, H, T = rng.choice([60, 80, 100, 150, 200, 300]), rng.choice([40, 60, 80, 120, 200]), rng.choice([5, 8, 10, 15, 20, 30])
    feats = []
    for k in range(rng.randint(0, 4)):
        t = rng.choice(["simple", "clearance", "tapped", "counterbore", "countersink"])
        size = rng.choice(["M4", "M5", "M6", "M8", "M10"]) if t != "simple" else rng.choice([5, 8, 10, 12, 20])
        m = 0.25 * min(W, H)
        pat = rng.choice(["one", "grid", "two"])
        if pat == "one":
            pos = [[round(rng.uniform(-W / 2 + m, W / 2 - m)), round(rng.uniform(-H / 2 + m, H / 2 - m))]]
        elif pat == "two":
            pos = [[-round(W / 2 - m), 0], [round(W / 2 - m), 0]]
        else:
            pos = [[sx * round(W / 2 - m), sy * round(H / 2 - m)] for sx in (-1, 1) for sy in (-1, 1)]
        f = {"feature": "hole", "name": f"H{k}", "type": t, "size": size, "positions": pos}
        if t == "tapped":
            f["depth"] = min(T, 12) if rng.random() < .5 else "through"
        if t == "simple" and rng.random() < .3:
            f["tolerance"] = "H7"
        feats.append(f)
    if rng.random() < .4 and T >= 8:
        feats.append({"feature": "pocket", "name": "P", "face": "top", "depth": round(T / 2),
                      "profile": {"shape": "rect", "width": round(W / 4), "height": round(H / 4), "center": [0, 0],
                                  **({"corner_radius": 3} if rng.random() < .5 else {})}})
    if T >= 12 and rng.random() < .25:  # 侧面螺孔（前面或右侧面，板厚中间）
        fc = rng.choice(["front", "right"])
        L_ = W if fc == "front" else H
        n_ = rng.choice([1, 2])
        sz = rng.choice(["M4", "M5", "M6"]) if T < 20 else rng.choice(["M6", "M8"])
        pos = [[0, round(T / 2)]] if n_ == 1 else [[-round(L_ / 4), round(T / 2)], [round(L_ / 4), round(T / 2)]]
        feats.append({"feature": "hole", "name": "S1", "face": fc, "type": "tapped", "size": sz,
                      "depth": rng.choice([10, 15]), "positions": pos})
    boss = None
    if not any(f["feature"] == "pocket" for f in feats) and rng.random() < .3:  # 顶面凸台（与型腔二选一）
        bw = round(min(W, H) * rng.choice([.3, .4, .5]))
        boss = {"feature": "boss", "name": "B", "height": rng.choice([5, 10, 15]),
                "profile": {"shape": "circle", "diameter": bw, "center": [0, 0]} if rng.random() < .5 else
                {"shape": "rect", "width": bw, "height": round(bw * .8), "center": [0, 0],
                 **({"corner_radius": 3} if rng.random() < .5 else {})}}
        feats.append(boss)
    spec = {"name": f"F{n}", "part_no": f"F-{n}", "title": "测试板", "material": "Q235",
            "base": {"type": "extrude", "profile": {"shape": "rect", "width": W, "height": H}, "thickness": T},
            "features": feats}
    import os
    if os.environ.get("EXTRA"):  # 扩展覆盖（独立随机流，不影响默认种子）：圆周阵列、腰形孔、边倒角/圆角、精度标注、自动精度、通透型腔
        r2 = random.Random(int(sys.argv[1] if len(sys.argv) > 1 else 1) * 7919 + n)
        if r2.random() < .3 and not boss:
            feats.append({"feature": "hole", "name": "PC", "type": r2.choice(["clearance", "tapped"]), "size": r2.choice(["M5", "M6"]),
                          "pattern": {"kind": "circular", "radius": round(0.3 * min(W, H)), "count": r2.choice([3, 4, 6]),
                                      "start_angle": r2.choice([0, 45, 90])}})
        if r2.random() < .25:
            feats.append({"feature": "hole", "name": "SL", "type": "slot", "size": "M6", "slot_length": r2.choice([10, 16, 20]),
                          "slot_angle": r2.choice([0, 90]),
                          "positions": [[round(-W / 2 + 0.15 * W), round(H / 2 - 0.15 * H)]]})
        if r2.random() < .3:
            feats.append({"feature": r2.choice(["fillet", "chamfer"]), "name": "E1",
                          "edges": r2.choice(["outer_vertical", "top_outer"]), "size": r2.choice([1, 2, 5])})
        if r2.random() < .3:
            spec["datums"] = [{"name": "A", "target": "face:bottom"}]
            spec["tolerances"] = [{"type": r2.choice(["parallelism", "flatness"]), "value": 0.02, "target": "face:top",
                                   "datums": []}]
            if spec["tolerances"][0]["type"] == "parallelism":
                spec["tolerances"][0]["datums"] = ["A"]
            spec["roughness"] = [{"target": "face:top", "ra": 1.6}]
        elif r2.random() < .3:
            spec["auto_precision"] = True
            for f in feats:
                if f["feature"] == "hole" and f["type"] == "simple" and r2.random() < .6:
                    f["tolerance"] = "H7"
        for f in feats:
            if f["feature"] == "pocket" and r2.random() < .3:
                f["depth"] = "through"
    if os.environ.get("CAST"):  # 铸件（独立随机流）：材料 HT/ZG/ZL、工艺、加工面；零件图与毛坯图都出图检查
        r3 = random.Random(int(sys.argv[1] if len(sys.argv) > 1 else 1) * 104729 + n)
        proc = r3.choice(["sand", "sand", "investment", "die"])
        spec["material"] = {"sand": r3.choice(["HT200", "HT250", "QT450-10", "ZG270-500"]),
                            "investment": "ZG270-500", "die": "ZL102"}[proc]
        spec["category"] = "casting"
        faces = [f_ for f_ in ("bottom", "top", "left", "right", "front", "back") if r3.random() < (.7 if f_ in ("bottom", "top") else .2)]
        spec["casting"] = {"process": proc, "machined_faces": faces or ["bottom"]}
        if r3.random() < .3:
            spec["casting"]["fillet"] = r3.choice([2, 3, 5])
    import os, json as _j
    if os.environ.get("DUMP") and str(n) in os.environ["DUMP"].split(","):
        print("SPEC", n, _j.dumps(spec, ensure_ascii=False))
    if not _fuzzhook.sample(n, spec):  # replay 只重跑选中的样例；--record 按样例分段记录
        continue
    try:
        p = resolve_part(PartSpec.model_validate(spec))
        cs = [(i.uv, h.max_dia / 2, h.face) for h in p.holes for i in h.instances]
        if any(a[2] == b[2] and ((a[0][0]-b[0][0])**2 + (a[0][1]-b[0][1])**2) ** .5 < a[1] + b[1] + 3
               for k, a in enumerate(cs) for b in cs[k+1:]):
            stats["invalid"] += 1; continue
        if p.pockets and any(f_ == "top" and abs(u) < W / 8 + r + 3 and abs(v) < H / 8 + r + 3 for (u, v), r, f_ in cs):
            stats["invalid"] += 1; continue
        if boss is not None:  # 孔骑在凸台边上、同组孔一部分在凸台上：规格不合理
            from cadmcp import rules
            if any(f["rule"] == "R014" for f in rules.check_part(p)):
                stats["invalid"] += 1; continue
        if boss is not None:
            stats["boss"] += 1
        plan = plan_part_drawing(DrawingSpec(model=p.name), p)
        svg, out = render(plan, p)
        if spec.get("casting") and not (out["crossings"] or out["collisions"]):  # 铸件：毛坯图也查（毛坯 = 加余量、小孔不铸出）
            from cadmcp import casting as _cast
            bd, _ = _cast.blank_spec(PartSpec.model_validate(spec), p)
            p = resolve_part(PartSpec.model_validate(bd))
            plan = plan_part_drawing(DrawingSpec(model=p.name), p)
            svg, out = render(plan, p)
            stats["blank"] += 1
        from cadmcp.detailing import view_overlaps, dim_line_overlaps
        vo = view_overlaps(plan) + [("collinear", a, b) for a, b in dim_line_overlaps(plan)]
        if vo:
            stats["viewclash"] += 1
            bad.append((n, "viewclash", vo[:3], None, locals().get("spec") or locals().get("asm")))
        elif out["crossings"] or out["collisions"]:
            stats["overlap"] += 1; bad.append((n, "overlap", out["crossings"][:2], out["collisions"][:2], spec))
        elif out.get("dash_crossings"):  # 虚线/点画线（中心线、轴线、分度圆）压字
            stats["dash"] += 1
            bad.append((n, "dash", out["dash_crossings"][:3], None, spec))
        elif out.get("frame_clashes") or out.get("outside"):  # 线/字侵入几何公差框格、框格贴框格、标注伸出图框
            stats["frame"] += 1
            bad.append((n, "frame", (out.get("frame_clashes") or [])[:3] + (out.get("outside") or [])[:3], None, spec))
        else:
            stats["ok"] += 1
    except CadError as e:
        stats["caderror"] += 1
    except Exception as e:
        stats["crash"] += 1; bad.append((n, "crash", traceback.format_exc().splitlines()[-3:], None, spec))
print(stats)
for b in bad[:int(sys.argv[3]) if len(sys.argv) > 3 else 6]:
    import json; print(b[0], b[1], b[2], b[3]); print(json.dumps(b[4], ensure_ascii=False))
