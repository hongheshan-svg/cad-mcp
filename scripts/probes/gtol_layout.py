"""探针：轴类主视图上方几何公差框格排布（shaft_gtol_layout：引线 z、行号、框格朝左伸的平移量），出图可能用到的各比例。
用法：uv run python scripts/replay.py --affected --probe scripts/probes/gtol_layout.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _shaft_scales import shaft_scales  # noqa: E402


def probe(spec, kind):
    if kind != "shaft":
        return None
    from cadmcp.detailing import shaft_gtol_layout
    from cadmcp.ir import PartSpec
    from cadmcp.ir.resolve import resolve_part
    p = resolve_part(PartSpec.model_validate(spec))
    if not p.geotols:
        return None
    return [sorted((k, round(float(z), 6), r, round(getattr(z, "sh", 0.0), 6)) for k, (z, r) in shaft_gtol_layout(p, sc).items())
            for sc in shaft_scales(spec, p)]
