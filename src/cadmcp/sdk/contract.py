"""适配器契约测试套件：第三方适配器接入前自检，平台对内置适配器也跑同一套。

检查的是“声明与行为一致”：capabilities() 声明 full/partial 的能力必须真能用、结果合约定；
声明 none 的能力调用时必须抛 CAPABILITY_UNSUPPORTED（不能崩溃、不能静默成功）。
建模/出图经由平台服务（CadService）走完整流程，与 MCP/REST 调用时完全一样。"""
from __future__ import annotations

import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import CAPABILITY_UNSUPPORTED, CadError

PLATE = {"name": "SDK_PLATE", "part_no": "SDK-01", "title": "契约测试板", "material": "Q235", "surface_treatment": "发黑",
         "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 60}, "thickness": 20},
         "features": [{"feature": "hole", "name": "H1", "type": "simple", "size": 20, "positions": [[0, 0]]}]}
SHAFT = {"name": "SDK_SHAFT", "part_no": "SDK-02", "title": "契约测试轴", "material": "45#", "surface_treatment": "发黑",
         "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 40, "diameter": 20}, {"length": 8, "diameter": 28}]}}
ASM = {"name": "SDK_ASM", "part_no": "SDK-00", "title": "契约测试装配",
       "components": [{"id": "plate", "source": "part:SDK_PLATE"},
                      {"id": "shaft", "source": "part:SDK_SHAFT", "place": {"offset": [0, 0, -20]}}]}
# 接入的最低要求：至少能从 spec 建板类零件并出工程图。只“如实声明不支持”不算合格。
MINIMUM = {"build_part.extrude": "零件建模", "build_drawing": "出工程图"}
EXPORTS = {"export.step": "step", "export.pdf": "pdf", "export.dxf": "dxf", "export.svg": "svg"}
LEVELS = ("full", "partial", "none")


class _Skip(Exception):
    pass


@dataclass
class ContractReport:
    adapter: str
    checks: list[dict[str, str]] = field(default_factory=list)
    capabilities: dict[str, str] = field(default_factory=dict)
    deep: bool = True

    @property
    def ok(self) -> bool:
        return all(c["status"] != "fail" for c in self.checks)

    @property
    def failures(self) -> list[dict[str, str]]:
        return [c for c in self.checks if c["status"] == "fail"]

    @property
    def supported(self) -> list[str]:
        return [k for k, v in self.capabilities.items() if v != "none"]

    @property
    def exercised(self) -> list[str]:
        """真正执行过并通过的能力检查（不含“声明 none 正确报错”和跳过的）。"""
        return [c["name"] for c in self.checks if c["status"] == "pass" and "：" in c["name"]
                and not c["detail"].startswith("声明 none")]

    @property
    def skipped(self) -> list[str]:
        return [c["name"] for c in self.checks if c["status"] == "skip"]

    def summary(self) -> str:
        from ..adapters.base import CAPABILITIES

        return (f"支持 {len(self.supported)}/{len(CAPABILITIES)} 项能力；实际跑通 {len(self.exercised)} 项"
                f"（{'、'.join(self.exercised) or '无'}）；跳过 {len(self.skipped)} 项"
                + ("" if self.deep else "；仅静态检查，未实际建模——验收须去掉 --static 在真机上跑"))

    def text(self) -> str:
        mark = {"pass": "✔", "fail": "✘", "skip": "–"}
        lines = [f"适配器契约：{self.adapter} —— {'通过' if self.ok else '未通过'}", f"  {self.summary()}"]
        lines += [f"  {mark[c['status']]} {c['name']}" + (f"：{c['detail']}" if c["detail"] else "") for c in self.checks]
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {"adapter": self.adapter, "ok": self.ok, "summary": self.summary(), "capabilities": self.capabilities,
                "supported": self.supported, "exercised": self.exercised, "skipped": self.skipped,
                "deep": self.deep, "checks": self.checks}


def check_adapter(factory: Callable[[], Any], workdir: Path, *, deep: bool = True) -> ContractReport:
    """factory：无参可调用，返回适配器实例（类本身若构造无需参数也可）。deep=False 只做静态检查（不建模）。"""
    from ..adapters.base import CAPABILITIES, CadAdapter
    from ..interface import ERRORS

    workdir = Path(workdir)
    report = ContractReport(adapter=getattr(factory, "__name__", repr(factory)), deep=deep)
    state: dict[str, Any] = {}

    def run(name: str, fn: Callable[[], str | None]) -> None:
        try:
            detail = fn() or ""
            report.checks.append({"name": name, "status": "pass", "detail": detail})
        except _Skip as s:
            report.checks.append({"name": name, "status": "skip", "detail": str(s)})
        except CadError as e:
            bad = "" if e.code in ERRORS else f"（错误码 {e.code} 不在标准错误码表）"
            report.checks.append({"name": name, "status": "fail", "detail": f"{e.code}: {e.message}{bad}"})
        except Exception as e:  # noqa: BLE001
            tb = traceback.format_exc(limit=4).strip().splitlines()[-3:]
            report.checks.append({"name": name, "status": "fail", "detail": f"{type(e).__name__}: {e} | {' / '.join(tb)}"})

    def need(cond: bool, msg: str) -> None:
        if not cond:
            raise AssertionError(msg)

    def create():
        a = factory()
        need(isinstance(a, CadAdapter), f"工厂返回 {type(a).__name__}，不是 CadAdapter 子类实例")
        state["a"] = a
        report.adapter = type(a).__name__
    run("创建适配器实例", create)
    if "a" not in state:
        return report
    a = state["a"]

    def info():
        d = a.info()
        need(isinstance(d, dict) and isinstance(d.get("cad"), str) and d["cad"], "info() 须含非空字符串 cad")
        need(isinstance(d.get("version"), str), "info() 须含字符串 version")
        need(d["cad"] == getattr(a, "cad", None) and d["version"] == getattr(a, "version", None),
             "info() 的 cad/version 须与实例属性 cad/version 一致")
        return f"{d['cad']} {d['version']}"
    run("info()", info)

    def ext():
        e = getattr(a, "ext", None)
        need(isinstance(e, dict) and {"part", "assembly", "drawing"} <= set(e), "ext 须给出 part/assembly/drawing 的扩展名")
        need(all(isinstance(v, str) and v.startswith(".") for v in e.values()), "扩展名须以 . 开头")
        need(len({e[k].lower() for k in ("part", "assembly", "drawing")}) == 3, "零件/装配/工程图扩展名不能相同")
    run("ext 扩展名", ext)

    def caps():
        c = a.capabilities()
        need(isinstance(c, dict), "capabilities() 须返回 dict")
        missing, unknown = set(CAPABILITIES) - set(c), set(c) - set(CAPABILITIES)
        need(not unknown, f"未知能力项 {sorted(unknown)}（标准能力项见 cadmcp.sdk.CAPABILITIES；新能力先提给平台登记）")
        bad = {k: v for k, v in c.items() if v not in LEVELS}
        need(not bad, f"等级只能是 full/partial/none：{bad}")
        state["caps"] = c
        report.capabilities = {k: c.get(k, "none") for k in CAPABILITIES}
        # 平台后续版本新增的能力项，老适配器没声明按 none 处理（不算违约）
        return f"{sum(v != 'none' for v in c.values())}/{len(CAPABILITIES)} 项支持" + (
            f"；未声明 {sorted(missing)} 按 none 处理" if missing else "")
    run("capabilities() 声明", caps)

    def minimum():
        c = state.get("caps")
        if c is None:
            raise _Skip("capabilities() 不可用")
        lacking = [f"{v}（{k}）" for k, v in MINIMUM.items() if c.get(k, "none") == "none"]
        need(not lacking, f"未达接入最低要求，缺 {'、'.join(lacking)}：只声明“不支持”的适配器不算合格")
        return "、".join(MINIMUM.values())
    run("接入最低要求", minimum)

    def garbage():
        junk = workdir / "contract_junk" / f"not_a_model{a.ext.get('part', '.bin')}"
        junk.parent.mkdir(parents=True, exist_ok=True)
        junk.write_bytes(b"\x00not a cad file\x00")
        need(a.file_version(junk) is None, "无法识别的文件 file_version() 须返回 None 而不是抛异常/猜版本")
    run("file_version() 不认识的文件返回 None", garbage)

    caps_ = state.get("caps")
    if not deep or caps_ is None:
        return report
    level = lambda k: caps_.get(k, "none")  # noqa: E731

    from ..gateway.service import CadService, Target
    from ..ir import AssemblySpec, DrawingSpec, PartSpec
    from ..policy import Policy

    svc = CadService(Policy.load(None, workdir / "ws"), targets=[Target("contract", a)])
    svc.require_breakdown = False
    svc.require_output_dir = False  # 契约测试用自己的临时工作区

    def begin():
        r = svc.change_begin("SDK_CONTRACT")
        need(r.get("ok"), f"change_begin 失败：{r}")
    run("开启变更会话", begin)

    def unsupported(call: Callable[[], Any], what: str) -> str:
        try:
            r = call()
        except CadError as e:
            need(e.code == CAPABILITY_UNSUPPORTED, f"声明 none 的 {what} 应抛 CAPABILITY_UNSUPPORTED，实际 {e.code}")
            return "声明 none，正确抛 CAPABILITY_UNSUPPORTED"
        if isinstance(r, dict) and r.get("ok") is False:
            need(r["error"]["code"] == CAPABILITY_UNSUPPORTED, f"声明 none 的 {what} 应返回 CAPABILITY_UNSUPPORTED")
            return "声明 none，正确返回 CAPABILITY_UNSUPPORTED"
        raise AssertionError(f"声明 none 的 {what} 却执行成功了：要么如实声明能力，要么抛 CAPABILITY_UNSUPPORTED")

    def build(cap: str, spec: dict, key: str, model_cls, kind: str, bbox: list[float] | None = None):
        def check():
            if level(cap) == "none":
                return unsupported(lambda: svc.build(model_cls.model_validate(spec)), cap)
            r = svc.build(model_cls.model_validate(spec))
            need(r.get("ok"), f"建模失败：{r.get('error')}")
            path = Path(r["file"])
            need(path.is_file(), f"返回的文件不存在：{path}")
            need(path.suffix.lower() == a.ext[kind].lower(), f"文件扩展名 {path.suffix} 与 ext['{kind}']={a.ext[kind]} 不符")
            need((r.get("regen") or {}).get("status") in ("ok", "warnings", "errors"), "regen.status 须为 ok/warnings/errors")
            need(r["regen"]["status"] != "errors", f"重建报错：{r['regen'].get('errors')}")
            fv = a.file_version(path)
            need(fv is not None and fv[0] == a.cad, f"自己生成的文件 file_version() 应识别为 {a.cad}，实际 {fv}")
            got = (r.get("measured") or {}).get("bbox_mm")
            if bbox and got:
                need(all(abs(x - y) <= 0.5 for x, y in zip(sorted(got), sorted(bbox))), f"包围盒 {got} 与预期 {bbox} 不符")
            state[key] = path
            return path.name
        run(f"{cap}：建模", check)

    build("build_part.extrude", PLATE, "plate", PartSpec, "part", [100, 60, 20])
    build("build_part.shaft", SHAFT, "shaft", PartSpec, "part", [48, 28, 28])
    if "plate" in state and "shaft" in state:
        build("build_assembly", ASM, "asm", AssemblySpec, "assembly")
    else:
        run("build_assembly：建模", lambda: (_ for _ in ()).throw(_Skip("需要板和轴两个零件都能建模")))
    if "plate" in state:
        build("build_drawing", {"model": "SDK_PLATE"}, "drawing", DrawingSpec, "drawing")
    else:
        run("build_drawing：建模", lambda: (_ for _ in ()).throw(_Skip("需要零件能建模")))

    def inspect_contract():
        from ..primitives import contract_violations

        if "plate" not in state:
            raise _Skip("没有可回读的零件")
        must = level("set_parameters_existing") != "none"
        try:
            info = a.inspect(state["plate"])
        except CadError as e:
            if e.code == CAPABILITY_UNSUPPORTED and not must:
                return "未实现（set_parameters_existing 声明为 none，允许）"
            raise
        bad = contract_violations(info)
        need(not bad, f"inspect() 不符合 DocumentInfo：{bad}")
        need(info["kind"] == "part", f"零件文件 inspect().kind 应为 part，实际 {info['kind']}")
        return f"{len(info.get('dimensions', []))} 个尺寸、{len(info.get('properties', []))} 个属性"
    run("inspect() 统一文档模型", inspect_contract)

    for cap, fmt in EXPORTS.items():
        def export(cap=cap, fmt=fmt):
            src = (state.get("plate") if fmt == "step" else state.get("drawing") if fmt == "svg"
                   else state.get("drawing", state.get("plate")))
            if src is None:
                raise _Skip("没有可导出的文件")
            out = workdir / "contract_out" / f"{src.stem}.{fmt}"
            out.parent.mkdir(parents=True, exist_ok=True)
            if level(cap) == "none":
                return unsupported(lambda: a.export(src, fmt, out), cap)
            got = Path(a.export(src, fmt, out))
            need(got.is_file() and got.stat().st_size > 0, f"导出文件不存在或为空：{got}")
            return got.name
        run(f"{cap}：导出", export)

    def minimum_ran():
        ran = set(report.exercised)
        missing = [f"{v}（{k}）" for k, v in MINIMUM.items() if f"{k}：建模" not in ran]
        need(not missing, f"最低要求的能力没有实际跑通：{'、'.join(missing)}")
        return "、".join(MINIMUM.values()) + " 已实际跑通"
    run("最低要求实际跑通", minimum_ran)

    def close():
        a.close_all()
    run("close_all()", close)
    return report
