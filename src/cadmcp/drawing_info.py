"""用户在桌面程序“图纸信息”页设置的图纸显示内容。CAD 无关：只改 DrawingSpec，不碰适配器。

填写类（公差、粗糙度）：spec 没写时才用；公司名、自定义栏目和附加技术要求总是写上。
隐藏类（取消勾选）：总是生效，spec 里打开也不显示。
每次出图重新读文件，保存后下一张图生效，不用重启服务。"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from .errors import SPEC_INVALID, CadError
from .ir.drawing import SIGNATURE_KEYS, DrawingSpec

GENERAL_TOLERANCES = ("GB/T 1804-f", "GB/T 1804-m", "GB/T 1804-c", "GB/T 1804-v")
GEOMETRIC_TOLERANCES = ("GB/T 1184-H", "GB/T 1184-K", "GB/T 1184-L")
ROUGHNESS = ("Ra 0.8", "Ra 1.6", "Ra 3.2", "Ra 6.3", "Ra 12.5")
COMPANY_KEY = "Company"
# 由平台按模型填写的栏目：不能当自定义栏目固定写死
RESERVED = frozenset({
    "name", "part_no", "partno", "description", "material", "scale", "mass", "weight", "sheet", "sheets", "projection",
    "surface_finish", "surface_treatment", "surfacetreatment", "date", "revision", "quantity", "quantitylayout",
    "project", "company", "图号", "名称", "材料", "比例", "重量", "质量", "日期", "版本", "数量", "公司",
})


@dataclass
class DrawingInfo:
    company: str = ""
    general_tolerance: str = ""             # 空 = 按平台默认 / 已确认的公司习惯
    general_geometric_tolerance: str = ""
    surface_finish: str = ""
    notes: list[str] = field(default_factory=list)            # 每张图都加的技术要求
    title_fields: dict[str, str] = field(default_factory=dict)  # 自定义标题栏栏目：属性名 -> 值
    show_mass: bool = True
    show_surface_treatment: bool = True
    show_fit_deviations: bool = True
    show_hole_callouts: bool = True
    show_bom: bool = True
    show_balloons: bool = True

    def problems(self) -> list[str]:
        out = []
        for value, allowed, label in ((self.general_tolerance, GENERAL_TOLERANCES, "未注尺寸公差"),
                                      (self.general_geometric_tolerance, GEOMETRIC_TOLERANCES, "未注几何公差"),
                                      (self.surface_finish, ROUGHNESS, "其余粗糙度")):
            if value and value not in allowed:
                out.append(f"{label} {value!r} 不在可选范围")
        for key, value in self.title_fields.items():
            name = key.strip().casefold()
            if not name or not value.strip():
                out.append(f"自定义栏目 {key!r} 的名称和内容都要填写")
            elif name in SIGNATURE_KEYS:
                out.append(f"“{key}”是签名栏，不能预先填写：设计人固定为 AI，审核和批准由本人在图纸上签")
            elif name in RESERVED:
                out.append(f"“{key}”由平台按模型填写，不能设成固定内容")
        if any("[[" in note for note in self.notes):
            out.append("附加技术要求不能含 [[ ]] 参数引用")
        return out

    def apply(self, spec: DrawingSpec) -> tuple[DrawingSpec, dict[str, Any]]:
        """返回套用后的规格和实际改动。重复套用结果不变。"""
        update: dict[str, Any] = {}
        if spec.tolerance_reference is None:
            for key in ("general_tolerance", "general_geometric_tolerance"):
                if (value := getattr(self, key)) and key not in spec.model_fields_set:
                    update[key] = value
        if self.surface_finish and "surface_finish" not in spec.model_fields_set:
            update["surface_finish"] = self.surface_finish
        if extra := [note for note in self.notes if note not in spec.notes]:
            update["notes"] = [*spec.notes, *extra]
        title = dict(self.title_fields)
        if self.company:
            title[COMPANY_KEY] = self.company
        if not self.show_mass:
            title["mass"] = ""
        if not self.show_surface_treatment:
            title["surface_treatment"] = ""
            if "SurfaceTreatment" in spec.title_block:
                title["SurfaceTreatment"] = ""
        if title := {k: v for k, v in title.items() if spec.title_block.get(k) != v}:
            update["title_block"] = {**spec.title_block, **title}
        for shown, key in ((self.show_fit_deviations, "fit_deviations"), (self.show_hole_callouts, "hole_callouts"),
                           (self.show_bom, "bom_table"), (self.show_balloons, "balloons")):
            if not shown and getattr(spec, key):
                update[key] = False
        if not update:
            return spec, {}
        return spec.model_copy(update=update), {**update, **({"title_block": title} if title else {})}

    def save(self, path: Path) -> None:
        if problems := self.problems():
            raise CadError(SPEC_INVALID, "；".join(problems))
        path.parent.mkdir(parents=True, exist_ok=True)
        staged = path.with_name(path.name + ".tmp")
        staged.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(staged, path)

    @classmethod
    def load(cls, path: Path) -> DrawingInfo:
        """没有文件 = 全部默认。文件写坏时报错，不悄悄按默认内容出图。"""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError) as exc:
            raise CadError(SPEC_INVALID, f"图纸信息设置读不出来：{exc}", hint="在 CadMCP 的“图纸信息”页重新保存一次") from exc
        base = cls()
        known = {f.name: type(getattr(base, f.name)) for f in fields(cls)}
        if not isinstance(data, dict) or any(k in known and not isinstance(v, known[k]) for k, v in data.items()):
            raise CadError(SPEC_INVALID, "图纸信息设置的格式不对", hint="在 CadMCP 的“图纸信息”页重新保存一次")
        info = cls(**{k: v for k, v in data.items() if k in known})
        texts = [*info.notes, *info.title_fields.values()]
        bad = info.problems() if all(isinstance(x, str) for x in texts) else ["技术要求和栏目内容须为文字"]
        if bad:
            raise CadError(SPEC_INVALID, "图纸信息设置有误：" + "；".join(bad), hint="在 CadMCP 的“图纸信息”页改正后保存")
        return info


def info_path() -> Path:
    from .licensing import config_dir

    return config_dir() / "drawing-info.json"
