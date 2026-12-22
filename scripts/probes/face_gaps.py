"""探针：面上被孔打断的区间（detailing._face_gaps，各面 × 沿向轴 × 剖切深度轴；改孔口/剖视弦宽算法时用）。
用法：uv run python scripts/replay.py --affected --probe scripts/probes/face_gaps.py"""


def probe(spec, kind):
    if kind == "shaft":
        return None
    from cadmcp.detailing import _face_gaps
    from cadmcp.ir import PartSpec
    from cadmcp.ir.resolve import resolve_part
    try:
        p = resolve_part(PartSpec.model_validate(spec))
    except Exception:  # noqa: BLE001  装配等非零件规格
        return None
    out = []
    for face in ("top", "bottom", "front", "back", "left", "right"):
        for ax in "xyz":
            for dep in (None, *"xyz"):
                if dep == ax:
                    continue
                out.append([[round(a, 4), round(b, 4)] for a, b in _face_gaps(face, p, ax, depth=dep)])
    return out
