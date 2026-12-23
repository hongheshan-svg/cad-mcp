"""动手画之前的拆解表：需求怎么实现、有哪些零件、分几步做。

安装版新建会话必须交（cad_change_begin 的 breakdown），否则不建会话。存为 <会话>/breakdown.json，
另写一份给人看的 <项目文件夹>/拆解表.md；完成情况按模型是否已建出来算，不靠 AI 自己报。"""
from __future__ import annotations

import json
import logging
from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field, StringConstraints, ValidationError

from ..errors import SPEC_INVALID, CadError
from ..ir.common import Strict
from .project_progress import _atomic_write

if TYPE_CHECKING:
    from ..changeset import ChangeSession

FILE = "breakdown.json"
TABLE = "拆解表.md"
KINDS = {"part": "零件", "subassembly": "子装配", "assembly": "总装", "purchased": "外购件"}
SHOW = "先把 show_user 原样发给用户看，再开始建模；不必等确认（用户要求先看方案的除外）"
log = logging.getLogger("cadmcp")
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Need(Strict):
    need: Text = Field(description="一条需求")
    how: Text = Field(description="靠哪个零件或结构实现")


class Item(Strict):
    name: Text
    kind: Literal["part", "subassembly", "assembly", "purchased"]
    model: Text | None = Field(None, description="spec.name；外购件可不填")
    parent: Text | None = Field(None, description="装在哪个装配里")
    role: Text = Field(description="作用")
    size: Text = Field(description="关键尺寸或型号")
    material: str = ""
    load: str = Field("", description="自制零件必填：最不利时受什么力、多大、怎么来的；不受力写明原因")
    selection: str = Field("", description="外购件必填选型依据：工况要求、算出或查到的需要值、这款的能力和余量、比较过什么；没核厂家样本的写明未核")
    qty: int = Field(1, ge=1)


class Step(Strict):
    do: Text
    models: list[Text] = Field(min_length=1, description="本步建出的 model")
    done_when: Text = Field(description="完成标准")


class Priorities(Strict):
    """四项原则，按先后：前面的不满足，不拿后面的抵。"""
    safety: Text = Field(description="安全第一：夹伤、锐边、倾倒、坠落、断裂等风险和对策；没查的写未核")
    cost: Text = Field(description="成本第二：为什么用这种材料、毛坯和加工方式，有没有更省的")
    manufacture: Text = Field(description="易于制造：怎么加工出来，刀具进不进得去，内角能不能做，怎么检验")
    installation: Text = Field(description="易于安装：怎么定位和固定，工具够不够得着，能不能拆")


PRIORITY = {"safety": "安全第一", "cost": "成本第二", "manufacture": "易于制造", "installation": "易于安装"}


class Breakdown(Strict):
    request: Text = Field(description="用户要什么")
    needs: list[Need] = Field(min_length=1)
    items: list[Item] = Field(min_length=1)
    steps: list[Step] = Field(min_length=1)
    priorities: Priorities = Field(description="四项原则逐条写本设计怎么做到，写具体，不写口号")
    assumptions: list[Text] = Field(description="用户没给、由你假定的尺寸和条件；没有就传 []")

    def problems(self) -> list[str]:
        out = []
        own = [i for i in self.items if i.kind != "purchased"]
        out += [f"{i.name} 没填 model" for i in own if not i.model]
        out += [f"{i.name} 没写受力（load）" for i in own if i.kind == "part" and not i.load.strip()]
        out += [f"{i.name} 没写选型依据（selection）" for i in self.items if i.kind == "purchased" and not i.selection.strip()]
        models = [i.model for i in own if i.model]
        if not own:
            out.append("items 里没有要建模的零件")
        out += [f"model {m} 重复" for m in sorted({m for m in models if models.count(m) > 1})]
        planned = {m for s in self.steps for m in s.models}
        out += [f"第 {n} 步的 {m} 不在 items 里" for n, s in enumerate(self.steps, 1) for m in s.models
                if m not in {i.model for i in self.items}]
        out += [f"{m} 没有安排在任何一步" for m in models if m not in planned]
        names = {i.name for i in self.items} | {i.model for i in self.items}
        out += [f"{i.name} 的 parent {i.parent} 不在 items 里" for i in self.items if i.parent and i.parent not in names]
        return out


def missing() -> CadError:
    return CadError(SPEC_INVALID, "还没有拆解，不能开始画：cad_change_begin 必须传 breakdown",
                    hint="单个零件也要拆解。先想清楚需求、零件和步骤，再带 breakdown 重新调用："
                         "request 用户要什么；needs 每条需求怎么实现；items 零件表（自制零件写 load 受力，外购件写 selection 选型依据）；steps 分步计划；priorities 安全、成本、制造、安装四项逐条怎么做到；assumptions 你假定的值")


def check(breakdown: Breakdown) -> None:
    if problems := breakdown.problems():
        raise CadError(SPEC_INVALID, "拆解表对不上：" + "；".join(problems[:8]), details={"problems": problems})


def _cell(text: Any) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ")


def markdown(b: Breakdown, project: str) -> str:
    lines = [f"## {project} 拆解表", "", f"**要做什么**：{b.request}", "", "**需求怎么实现**", ""]
    lines += [f"- {n.need} → {n.how}" for n in b.needs]
    lines += ["", "**零件表**", "", "| 名称 | 类型 | 作用 | 关键尺寸 | 材料 | 数量 | 装在 | 受力 |", "|---|---|---|---|---|---|---|---|"]
    lines += ["| " + " | ".join(map(_cell, (i.name, KINDS[i.kind], i.role, i.size, i.material, i.qty, i.parent, i.load))) + " |"
              for i in b.items]
    if bought := [i for i in b.items if i.selection]:
        lines += ["", "**外购件选型**（AI 写的依据，下单前按厂家样本核对）", ""]
        lines += [f"- {i.name} {i.size}：{i.selection}" for i in bought]
    lines += ["", "**四项原则**（AI 写的依据，请核对）", ""]
    lines += [f"{n}. {title}：{getattr(b.priorities, key)}" for n, (key, title) in enumerate(PRIORITY.items(), 1)]
    lines += ["", "**分步计划**", ""]
    lines += [f"{n}. {s.do}（{'、'.join(s.models)}）。完成标准：{s.done_when}" for n, s in enumerate(b.steps, 1)]
    if b.assumptions:
        lines += ["", "**假定值（请核对）**", "", *(f"- {a}" for a in b.assumptions)]
    return "\n".join(line if line.startswith("## ") else " ".join(line.splitlines()) for line in lines) + "\n"


def save(s: ChangeSession, b: Breakdown) -> dict[str, Any]:
    """存下拆解表并返回给 AI 的内容。用户改过的 拆解表.md 不覆盖。"""
    text = markdown(b, s.project)
    folder = s.work.parent if s.output_dir else s.out
    table = folder / TABLE
    old = load(s.root)
    if not table.exists() or old and table.read_text(encoding="utf-8") == markdown(old, s.project):
        table.write_text(text, encoding="utf-8")
    else:
        log.warning("%s 被改过，没有覆盖", table)
    _atomic_write(s.root / FILE, b.model_dump(mode="json"))
    return {"show_user": text, "breakdown_file": str(table), "next": SHOW}


def load(root: Path) -> Breakdown | None:
    try:
        return Breakdown.model_validate(json.loads((root / FILE).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, ValidationError):
        log.warning("读不出拆解表 %s", root / FILE, exc_info=True)
        return None


def progress(b: Breakdown, built: Collection[str]) -> dict[str, Any]:
    """哪些步骤做完了、还差哪些模型。"""
    return {"steps": [{"step": n, "do": s.do, "done": all(m in built for m in s.models),
                       "missing": [m for m in s.models if m not in built]} for n, s in enumerate(b.steps, 1)]}


def report(b: Breakdown, built: Collection[str], name: str, kind: str = "part") -> str:
    """建完一个模型后给用户看的进度，由平台按实际建出的模型写。"""
    title = next((i.name for i in b.items if i.model == name), name)
    own = [i.model for i in b.items if i.model]
    if name not in own:
        return f"✅ 已建好：{title}（不在拆解表里，请向用户说明为什么多出来）"
    lines = [f"✅ 已{'装配好' if kind == 'assembly' else '建好'}：{title}（{sum(m in built for m in own)}/{len(own)}）"]
    rows = progress(b, built)["steps"]
    for row, step in zip(rows, b.steps):
        if name in step.models:
            lines.append(f"第 {row['step']} 步“{step.do}”" + (f"的模型都建好了，接着核对：{step.done_when}" if row["done"] else
                                                            f"还差：{'、'.join(row['missing'])}"))
    if following := next((r for r in rows if not r["done"]), None):
        lines.append(f"接下来：第 {following['step']} 步“{following['do']}”，要建 {'、'.join(following['missing'])}")
    else:
        lines.append("拆解表里的模型都建好了，接下来核算强度、检查和出图")
    return "\n\n".join(lines)
