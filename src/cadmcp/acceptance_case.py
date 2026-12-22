"""Author-submitted specifications and independent checks for the commercial CAD work order."""
from __future__ import annotations

import math
import re

from pydantic import model_validator

from .detailing import plan_assembly_drawing
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.assembly_resolve import SourceInfo, resolve_assembly, translate
from .ir.common import Strict
from .ir.resolve import resolve_part

WORK_ORDER_PAD_COUNTS = {"solidworks": 1, "creo": 1, "inventor": 1, "nx": 2, "solidedge": 2}
FULL_LENGTH_PART_DRAWINGS = {"creo", "inventor", "solidedge"}


class FixtureDrawings(Strict):
    plate: DrawingSpec
    pad: DrawingSpec
    assembly: DrawingSpec
    shaft: DrawingSpec


class CommercialSubmission(Strict):
    plate: PartSpec
    pad: PartSpec
    assembly: AssemblySpec
    shaft: PartSpec
    drawings: FixtureDrawings

    def documents(self) -> dict[str, PartSpec | AssemblySpec | DrawingSpec]:
        documents = {}
        for role in ("plate", "pad", "assembly", "shaft"):
            model = getattr(self, role)
            drawing = getattr(self.drawings, role)
            documents[model.name] = model
            documents[drawing.name or f"{model.name}_DRW"] = drawing
        return documents

    @model_validator(mode="after")
    def check_document_links(self):
        names = []
        for role in ("plate", "pad", "assembly", "shaft"):
            model = getattr(self, role)
            drawing = getattr(self.drawings, role)
            if drawing.model != model.name:
                raise ValueError(f"{role} drawing must reference {model.name!r}")
            names.extend((model.name, drawing.name or f"{model.name}_DRW"))
        for name in names:
            if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,30}", name)
                    or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", name)):
                raise ValueError(f"invalid portable CAD filename {name!r}. Use up to 31 letters, digits, underscores or hyphens")
        if len({name.casefold() for name in names}) != len(names):
            raise ValueError("the eight model and drawing filenames must be distinct, ignoring case")
        sources = {component.id: component.source for component in self.assembly.components}
        if sources.keys() != {"base", "pad"} or self.assembly.bom_extras:
            raise ValueError("assembly must have exactly the component definitions base and pad with no BOM extras. "
                             "Use pad.array to repeat pad; the CAD generates occurrence names such as pad#1")
        for instance, model in (("base", self.plate), ("pad", self.pad)):
            expected = f"part:{model.name}"
            if sources[instance] != expected:
                raise ValueError(f"assembly component {instance!r} must use source {expected!r}, got {sources[instance]!r}")
        return self

    def check_work_order(self, pad_count: int, *, cad: str | None = None) -> None:
        """Compare resolved design intent with measurements specified in the work order."""
        for model, number in ((self.plate, "ACP-01"), (self.pad, "ACP-02"), (self.assembly, "ACP-00"), (self.shaft, "ACP-03")):
            _check(model.part_no == number, f"{model.name} must have drawing number {number}")
        for part, material, finish in ((self.plate, "AL6061-T6", "阳极氧化"),
                                       (self.pad, "AL6061-T6", "阳极氧化"), (self.shaft, "45#", "发黑")):
            _check((part.material, part.surface_treatment) == (material, finish),
                   f"{part.name} must specify {material} and {finish}")
        _check((self.plate.title, self.pad.title) == ("验收安装板", "验收垫块"), "plate and pad must use the BOM titles in the work order")
        for role in ("plate", "pad", "assembly", "shaft"):
            drawing = getattr(self.drawings, role)
            _check(drawing.projection == "first_angle" and bool(drawing.title_block.get("designer", "").strip()),
                   f"{role} drawing must use first-angle projection and identify its designer")
            _check(drawing.dimensions != "none", f"{role} drawing must include dimensions")
        _check(self.drawings.plate.hole_callouts, "plate drawing must show the mounting hole callout")
        _check(self.drawings.assembly.bom_table and self.drawings.assembly.balloons,
               "assembly drawing must include its BOM and balloons")
        _check(self.drawings.shaft.sections != "none" and self.drawings.shaft.fit_deviations,
               "shaft drawing must show its section and numerical fit deviations")

        plate = resolve_part(self.plate)
        thicker = resolve_part(_change(self.plate, "Thickness", 12))
        for model, thickness in ((plate, 8), (thicker, 12)):
            _check(model.base_type == "extrude" and _close(model.bbox.size, (80, 50, thickness))
                   and _close((model.bbox.xmin, model.bbox.ymin, model.bbox.zmin), (-40, -25, 0))
                   and math.isclose(model.volume_mm3, (80 * 50 - 2 * math.pi * 3.5**2) * thickness, rel_tol=0, abs_tol=1e-5),
                   f"plate is not the centered 80 × 50 × {thickness} mm drilled stock in the work order. "
                   f"Resolved bounds size {model.bbox.size} mm. "
                   'Use plate.parameters.Thickness = 8 and plate.base.thickness = "Thickness"')
            _check(len(model.holes) == 1, "plate must have one mounting hole group")
            hole = model.holes[0]
            centers = sorted(point.xyz[:2] for point in hole.instances)
            _check(hole.name == "Mount" and hole.plain_through_hole and abs(hole.drill - 7) <= 1e-6
                   and len(centers) == 2 and all(_close(actual, expected) for actual, expected in zip(centers, [(-25, 0), (25, 0)])),
                   "Mount must contain two plain Ø7 through holes centered at X = -25 and +25 mm, Y = 0")

        pad = resolve_part(self.pad)
        _check(pad.base_type == "extrude" and _close(pad.bbox.size, (20, 18, 6)) and _close(
            (pad.bbox.xmin, pad.bbox.ymin, pad.bbox.zmin, pad.volume_mm3), (-10, -9, 0, 2160)),
            "pad must be solid centered 20 × 18 × 6 mm stock")

        for part, length in ((self.shaft, 20), (_change(self.shaft, "SeatLength", 22), 22)):
            shaft = resolve_part(part)
            _check(shaft.base_type == "shaft" and len(shaft.shaft_steps) == 3
                   and all(_close(step, expected) for step, expected in
                           zip(shaft.shaft_steps, [(length, 25), (38, 36), (24, 20)])),
                   f"shaft must retain its three specified steps when SeatLength is {length} mm. "
                   f"Resolved (length, diameter) in mm: {shaft.shaft_steps}. "
                   'Use lengths "SeatLength", 38 and 24 with diameters 25, 36 and 20 respectively')
            _check(len(shaft.shaft_bores) == 1, "shaft must have one continuous bore")
            bore = shaft.shaft_bores[0]
            _check(bore["through"] and bore["tol"] == "H7" and not bore["kw"]
                   and _close((bore["d"], bore["z0"], bore["z1"]), (10, 0, length + 62)),
                   "shaft bore must be Ø10 H7 and extend through all three shaft steps")

        stages = ((self.assembly, -8, plate),
                  (_change(self.assembly, "Seat", -4), -4, thicker),
                  (_change(self.assembly, "Seat", -6), -6, thicker))
        for spec, seat, stock in stages:
            sources = {f"part:{part.name}": SourceInfo(f"part:{part.name}", "part", part.part_no, part.title, part.material,
                                                       part.mass_kg, part.bbox, part.references) for part in (stock, pad)}
            assembly = resolve_assembly(spec, sources.__getitem__)
            poses = {"base": translate(0, 0, 0)}
            poses.update({f"pad#{index + 1}" if pad_count > 1 else "pad": translate(22 * index, 0, seat)
                          for index in range(pad_count)})
            actual = {instance.id: instance.transform for instance in assembly.instances}
            matched = actual.keys() == poses.keys() and all(
                all(_close(row, target) for row, target in zip(actual[name], pose)) for name, pose in poses.items())
            array = 'Use pad.array.count = 2 and step = [22, 0, 0].' if pad_count > 1 else "Omit pad.array."
            _check(matched, f"assembly must retain {pad_count} pad occurrence(s) at the required Seat = {seat} mm poses. "
                   f"Expected XYZ positions {_positions(poses)} with no rotation. Resolved XYZ positions {_positions(actual)}. "
                   'Use pad.place.to = "base.CS_Origin" and pad.place.offset = [0, 0, "Seat"]. ' + array)
            if seat == -8:
                section = plan_assembly_drawing(self.drawings.assembly, assembly).asm_section
                if cad == "solidedge":
                    _check(section.get("label") == "B" and _close((section["plane"],), (3,)),
                           "Solid Edge assembly drawing must have its B-B front section at Y = 3 mm")


def _check(condition, message):
    if not condition:
        raise ValueError(f"Work order mismatch: {message}")


def _close(actual, expected):
    return math.dist(actual, expected) <= 1e-6


def _positions(poses):
    return {name: (pose[0][3], pose[1][3], pose[2][3]) for name, pose in poses.items()}


def _change(spec, name, value):
    _check(name in spec.parameters, f"{spec.name} must expose the driving parameter {name}")
    return spec.model_copy(update={"parameters": {**spec.parameters, name: value}})
