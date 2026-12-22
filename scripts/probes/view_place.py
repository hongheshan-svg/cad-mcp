"""探针：轴类视图排布（图幅、比例、各视图位置；_plan_shaft 排标注之前那一段）。

调真实的 _plan_shaft，排完视图、到 precision_sheet（标注排布开始）就中止，记图幅、比例与各视图中心；
原图幅 / A3 / A2 × 不封顶 / 封顶 2:1 / 1:1 各取一次（同 _shaft_scales）。改视图位置、列宽、断面行时用。
用法：uv run python scripts/replay.py --affected --probe scripts/probes/view_place.py"""


class _Stop(Exception):
    pass


def probe(spec, kind):
    if kind != "shaft":
        return None
    from cadmcp.detailing import shaft_plan as D  # 补丁要打在 _plan_shaft 所在的子模块
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    p = resolve_part(PartSpec.model_validate(spec))
    orig = D.precision_sheet
    got: list = []

    def fake(plan, *a, **k):
        got.append([plan.sheet, plan.scale] + [(v.type, v.label, round(v.origin_on_sheet[0], 2), round(v.origin_on_sheet[1], 2))
                                               for v in plan.views])
        raise _Stop
    out = []
    D.precision_sheet = fake
    try:
        for sheet in (None, "A3", "A2"):
            for ms in (None, 2.0, 1.0):
                got.clear()
                ds = DrawingSpec(model=p.name, **({"sheet": sheet} if sheet else {}))
                try:
                    D._plan_shaft(ds, p, None, max_scale=ms)
                except _Stop:
                    pass
                except Exception as ex:  # noqa: BLE001
                    got.append(f"ERR {type(ex).__name__}")
                out.append(got[:1])
    finally:
        D.precision_sheet = orig
    return out
