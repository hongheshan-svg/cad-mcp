"""探针：轴类内孔直径尺寸线的位置（bore_dia_place，出图可能用到的各比例、含/不含外圆直径线两种）。
用法：uv run python scripts/replay.py --affected --probe scripts/probes/bore_dia_place.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _shaft_scales import shaft_scales  # noqa: E402


def probe(spec, kind):
    if kind != "shaft":
        return None
    from cadmcp.detailing import bore_dia_place
    from cadmcp.ir import PartSpec
    from cadmcp.ir.resolve import resolve_part
    p = resolve_part(PartSpec.model_validate(spec))
    if not p.shaft_bores:
        return None
    return [[round(bore_dia_place(p, k, sc, wo), 6) for k in range(len(p.shaft_bores)) for wo in (True, False)]
            for sc in shaft_scales(spec, p)]
