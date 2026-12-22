"""探针共用：轴类出图可能用到的比例（不出图）。

调真实的 _plan_shaft，但把选图幅/比例的 _choose 换成“记下结果就中止”，只付开头那段很便宜的计算；
原图幅 / A3 / A2 × 不封顶 / 封顶 2:1 / 1:1 各取一次（plan_shaft_drawing 的兜底只会走这些组合）。"""


class _Stop(Exception):
    pass


def shaft_scales(spec_dict, p) -> list[float]:
    from cadmcp.detailing import shaft_plan as D  # 补丁要打在 _plan_shaft 所在的子模块
    from cadmcp.ir import DrawingSpec
    orig = D._choose
    got: list = []

    def fake(b, col_w, row_h, *a, **k):  # 第一次选比例就中止；挡圈槽放大图那种情况（多一行）一并算上
        got.append(orig(b, col_w, row_h, *a, **k)[1])
        if len(row_h) == 1:
            got.append(orig(b, col_w, row_h + [D.PaperMM(30.0)], *a, **k)[1])
        raise _Stop
    out: set[float] = set()
    D._choose = fake
    try:
        for sheet in (None, "A3", "A2"):
            for ms in (None, 2.0, 1.0):
                got.clear()
                ds = DrawingSpec(model=p.name, **({"sheet": sheet} if sheet else {}))
                try:
                    D._plan_shaft(ds, p, None, max_scale=ms)
                except _Stop:
                    pass
                except Exception:  # noqa: BLE001  排布中途出错：已记下的比例照用
                    pass
                out.update(got)
    finally:
        D._choose = orig
    return sorted(out)
