"""探针：GB/T 1184 自动垂直度/键槽对称度的取值（precision.perpendicularity / keyway_symmetry 改表时用）。
记录解析时自动精度补全调这两个函数的全部结果，另加规格里所有键槽宽的对称度（齿轮图轮毂键槽在出图时取值）。
用法：uv run python scripts/replay.py --affected --probe scripts/probes/gb1184_tables.py"""


def _widths(o, out, inkw=False):
    if isinstance(o, dict):
        for k, v in o.items():
            if inkw and k == "width" and isinstance(v, (int, float)):
                out.append(v)
            _widths(v, out, inkw or "keyway" in str(k))
    elif isinstance(o, list):
        for v in o:
            _widths(v, out, inkw)
    return out


def probe(spec, kind):
    if kind not in ("part", "shaft", "plate", "disc", "weld", "sheet"):
        return None
    import cadmcp.precision as pr
    from cadmcp.ir import PartSpec
    from cadmcp.ir.resolve import resolve_part
    rec = []
    orig = {n: getattr(pr, n) for n in ("perpendicularity", "keyway_symmetry")}
    for n, f in orig.items():
        setattr(pr, n, lambda *a, _f=f, _n=n: rec.append((_n, a, _f(*a))) or rec[-1][2])
    try:
        resolve_part(PartSpec.model_validate(spec))
    finally:
        for n, f in orig.items():
            setattr(pr, n, f)
    return [r[2] for r in rec] + [pr.keyway_symmetry(w) for w in _widths(spec, [])] or None
