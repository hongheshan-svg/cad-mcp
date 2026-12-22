import json
from pathlib import Path

from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part

SMOKE = Path(__file__).resolve().parents[1] / "examples" / "native_batch" / "smoke"


def test_shaft_gear_section_summary():
    """轴上齿轮段没有标注文字：模型摘要写模数与齿数，不能 KeyError（真机/模拟建模都会调用 summary）。"""
    spec = json.loads((SMOKE / "specs" / "fix-solver-candidates-no-side-effect-13.json").read_text(encoding="utf-8"))
    p = resolve_part(PartSpec.model_validate(spec))
    feats = p.summary()["shaft_features"]
    gear = [f for f in feats if f["callout"].startswith("齿轮 m=")]
    assert gear and all(f["callout"] for f in feats)


def test_smoke_batch_specs_resolve():
    """随仓库带的真机冒烟批次：清单与规格一一对应且都能解析。"""
    items = json.loads((SMOKE / "manifest.json").read_text(encoding="utf-8"))["items"]
    assert len(items) >= 10
    for it in items:
        resolve_part(PartSpec.model_validate(json.loads((SMOKE / "specs" / f"{it['id']}.json").read_text(encoding="utf-8"))))
