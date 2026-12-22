import json
import math
import os
import shutil
import subprocess
from collections import Counter
from itertools import combinations, product
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import anyio
import httpx
import pytest

from cadmcp.adapters.nx.adapter import NXAdapter
from cadmcp.acceptance_case import CommercialSubmission
from cadmcp.authoring import author_submission
from cadmcp.detailing import REV_COLUMNS
from cadmcp.edit import parse_edits
from cadmcp.errors import CAD_TIMEOUT, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, NATIVE_ERROR, SPEC_INVALID, TARGET_UNAVAILABLE, CadError
from cadmcp.gateway.server import init
from cadmcp.gateway.service import CadService, Target
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.plate_revision import HoleMove
from cadmcp.ir.resolve import resolve_part
from cadmcp.step_delivery import record_step_artifacts
from scripts.win.accept_commercial import (ROOT, exercise_nx_native_edit, exercise_published_reissue, file_digest, fixture,
                                           read_authored_submission, read_submission, verify_delivered_package, workflow)
from scripts.win.accept_commercial import hollow_shaft_fixture as acceptance_shaft_fixture
from release_checks import check_assemblies


class Journal:
    """Exercise the actual adapter transport with a simulated NX executable."""

    def __init__(self):
        self.calls = []
        self.fault = ""

    def __call__(self, command, *, env, cwd, **kwargs):
        assert Path(command[1]).name == "journal.vb" and Path(command[1]).is_file()
        request = ET.parse(env["CADMCP_NX_REQUEST"]).getroot()
        self.calls.append(request)
        response = ET.Element("result", op=request.tag)
        if self.fault == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        if request.tag == "probe":
            response.set("revision", "NX 2312.7000")
        elif request.tag == "step":
            path = Path(request.attrib["source"])
            state = json.loads(path.read_text(encoding="utf-8"))
            if state.get("kind") == "shaft":
                self.shaft(request, state, path, response)
            Path(request.attrib["output"]).write_bytes(b"ISO-10303-21;\n")
        elif request.tag == "build_drawing":
            path = Path(request.attrib["output"])
            path.write_text(json.dumps({"kind": "drawing", "plan": ET.tostring(request, encoding="unicode")}), encoding="utf-8")
            self.drawing(request, request, path, Path(request.attrib["package"]), response)
        elif request.tag == "build_assembly":
            state = {"kind": "assembly", "groups": [[member.attrib for member in group] for group in request],
                     **{k: request.get(k, "") for k in ("part_no", "title", "material")}}
            path = Path(request.attrib["output"])
            path.write_text(json.dumps(state), encoding="utf-8")
            self.assembly(request, state, path, Path(request.attrib["package"]), response)
        elif request.tag == "build_shaft":
            state = {"kind": "shaft", "steps": [[float(node.attrib[key]) for key in ("length", "diameter")]
                                                for node in request.findall("step")],
                     **{k: request.get(k, "") for k in ("part_no", "title", "material")}}
            bore = request.find("bore")
            if bore is not None:
                state["bore"] = float(bore.attrib["diameter"])
            path = Path(request.attrib["output"])
            path.write_text(json.dumps(state), encoding="utf-8")
            self.shaft(request, state, path, response)
        else:
            if request.tag == "build":
                state = {key: float(request.attrib[key]) for key in ("min_x", "min_y", "min_z", "width", "length", "thickness")}
                state.update({k: request.get(k, "") for k in ("part_no", "title", "material")})
                state["groups"] = [{**group.attrib, "centers": [p.attrib for p in group]} for group in request]
                path = Path(request.attrib["output"])
            else:
                path = Path(request.attrib["source"])
                try:
                    state = json.loads(path.read_text(encoding="utf-8"))
                except ValueError:
                    response.set("error", "Not an NX native part")
                    ET.ElementTree(response).write(env["CADMCP_NX_RESPONSE"])
                    return SimpleNamespace(returncode=0)
            if state.get("kind") == "assembly":
                self.assembly(request, state, path, path.parent, response)
                ET.ElementTree(response).write(env["CADMCP_NX_RESPONSE"])
                return SimpleNamespace(returncode=0)
            if state.get("kind") == "drawing":
                self.drawing(request, ET.fromstring(state["plan"]), path, path.parent, response)
                ET.ElementTree(response).write(env["CADMCP_NX_RESPONSE"])
                return SimpleNamespace(returncode=0)
            if state.get("kind") == "shaft":
                self.shaft(request, state, path, response)
                ET.ElementTree(response).write(env["CADMCP_NX_RESPONSE"])
                return SimpleNamespace(returncode=0)
            if request.tag == "edit":
                values = {v.attrib["name"]: float(v.attrib["value"]) for v in request.findall("variable")}
                state["thickness"] = values.get("CADMCP_Thickness", state["thickness"])
                for group in state["groups"]:
                    group["diameter"] = values.get(group["parameter"], group["diameter"])
                for position in request.findall("hole_position"):
                    name = position.attrib["feature"]
                    group_index, hole_index = (int(index) for index in name.removeprefix("Hole_").split("_"))
                    assert position.attrib["id"] == f"feature({name})"
                    center = state["groups"][group_index - 1]["centers"][hole_index - 1]
                    if self.fault != "ignore-hole-position":
                        center.update(x=position.attrib["x"], y=position.attrib["y"])
            if request.tag in {"build", "edit"}:
                if self.fault != "unsaved-hole-position" or request.find("hole_position") is None:
                    path.write_text(json.dumps(state), encoding="utf-8")
            response.set("generated_by", "2312")
            response.set("name", path.stem)
            x, y, z = (state[f"min_{axis}"] for axis in "xyz")
            length, width, thickness = (state[key] for key in ("length", "width", "thickness"))
            removed = sum(len(g["centers"]) * math.pi * (float(g["diameter"]) / 2)**2 for g in state["groups"])
            ET.SubElement(response, "solid", bounds=f"{x} {y} {z} {x + length} {y + width} {z + thickness}",
                          volume=str((length * width - removed) * thickness))
            ET.SubElement(response, "feature", name="Base", type="BLOCK", suppressed="false")
            ET.SubElement(response, "variable", name="CADMCP_Thickness", value=str(thickness))
            for group_index, group in enumerate(state["groups"], 1):
                ET.SubElement(response, "variable", name=group["parameter"], value=str(group["diameter"]))
                for hole_index, center in enumerate(group["centers"], 1):
                    depth = f"{z} {z + thickness - (1 if self.fault == 'shallow' else 0)}"
                    name = f"Hole_{group_index}_{hole_index}"
                    identity = f"feature({name})"
                    if self.fault == "replaced-hole-feature" and request.tag == "edit" and hole_index == group_index == 1:
                        identity = "feature(recreated)"
                    ET.SubElement(response, "feature", name=name, type="SIMPLE_HOLE", suppressed="false")
                    ET.SubElement(response, "hole", group=group["name"], parameter=group["parameter"],
                                  feature=name, id=identity, center=f"{center['x']} {center['y']}",
                                  diameter=str(group["diameter"]), depth=depth)
        ET.ElementTree(response).write(env["CADMCP_NX_RESPONSE"])
        return SimpleNamespace(returncode=0)

    def shaft(self, request, state, path, response):
        response.attrib.update(kind="part", profile="shaft", name=path.stem, generated_by="2312")
        if request.tag == "identify":
            return
        steps = state["steps"]
        if request.tag == "edit":
            names = {node.attrib["name"]: float(node.attrib["value"]) for node in request}
            for index, values in enumerate(steps, 1):
                for column, letter in enumerate("LD"):
                    values[column] = names.get(f"CADMCP_Shaft{letter}{index}", values[column])
            if "bore" in state:
                state["bore"] = names.get("CADMCP_BoreD1", state["bore"])
            path.write_text(json.dumps(state), encoding="utf-8")
        z = volume = 0.0
        spans = []
        for index, (length, diameter) in enumerate(steps, 1):
            name = "Base" if index == 1 else f"ShaftStep_{index}"
            ET.SubElement(response, "feature", name=name, type="CYLINDER", suppressed="false")
            stale_origin = self.fault == "shaft-stale-origin" or (self.fault == "shaft-edit-stale-origin" and request.tag == "edit")
            reported_z = z - 1 if stale_origin and index > 1 else z
            ET.SubElement(response, "shaft_step", feature=name, index=str(index), z=str(reported_z),
                          length=str(length), diameter=str(diameter))
            for letter, value in zip("LD", (length, diameter)):
                if self.fault == "shaft-missing-control" and index == 2 and letter == "D":
                    continue
                ET.SubElement(response, "variable", name=f"CADMCP_Shaft{letter}{index}", value=str(value))
            if spans and spans[-1][-1] == diameter:
                spans[-1] = (spans[-1][0], z + length, diameter)
            else:
                spans.append((z, z + length, diameter))
            volume += math.pi * diameter**2 / 4 * length
            z += length
        for index, (start, end, diameter) in enumerate(spans):
            if self.fault == "shaft-wrong-surface" and index == 1:
                start += 0.5
            ET.SubElement(response, "shaft_surface", zmin=str(start), zmax=str(end), diameter=str(diameter))
        if "bore" in state:
            bore = state["bore"]
            response.set("shaft_bore", "true")
            end = z - 1 if self.fault == "shallow-bore" else z
            ET.SubElement(response, "feature", name="ThroughBore", type="HOLE", suppressed="false")
            ET.SubElement(response, "variable", name="CADMCP_BoreD1", value=str(bore))
            ET.SubElement(response, "hole", group="BORE1", parameter="CADMCP_BoreD1", diameter=str(bore), depth=f"0 {end}",
                          center="0.5 0" if self.fault == "off-center-bore" else "0 0")
            ET.SubElement(response, "shaft_surface", zmin="0", zmax=str(end), diameter=str(bore))
            volume -= math.pi * bore**2 / 4 * end
        r = max(diameter for _, diameter in steps) / 2
        ET.SubElement(response, "solid", bounds=f"{-r} {-r} 0 {r} {r} {z}", volume=str(volume))

    @classmethod
    def boxes(cls, state, directory):
        boxes = {}
        for member in (item for group in state["groups"] for item in group):
            source = directory / Path(member["source"]).name
            model = json.loads(source.read_text(encoding="utf-8"))
            origin = tuple(map(float, member["origin"].split()))
            axes = tuple(map(float, member["axes"].split()))
            if model.get("kind") == "assembly":
                lo, hi = cls.envelope(cls.boxes(model, directory).values())
            elif model.get("kind") == "shaft":
                radius = max(diameter for _, diameter in model["steps"]) / 2
                lo, hi = [-radius, -radius, 0], [radius, radius, sum(length for length, _ in model["steps"])]
            else:
                lo = [model[f"min_{a}"] for a in "xyz"]
                hi = [p + model[k] for p, k in zip(lo, ("length", "width", "thickness"))]
            points = [tuple(origin[i] + sum(axes[j*3 + i]*offset[j] for j in range(3)) for i in range(3))
                      for offset in product(*zip(lo, hi))]
            boxes[member["instance"]] = cls.envelope((p, p) for p in points)
        return boxes

    @staticmethod
    def envelope(boxes):
        lows, highs = zip(*boxes)
        return tuple(map(min, zip(*lows))), tuple(map(max, zip(*highs)))

    def assembly(self, request, state, path, directory, response):
        response.attrib.update(kind="assembly", name=path.stem, generated_by="2312")
        for group in state["groups"]:
            for item in group:
                member = item.copy()
                if self.fault != "cold-reference" or directory.name == "work":
                    member["source"] = str(directory / Path(member["source"]).name)
                if self.fault == "wrong-pose" and member["instance"] == "pad":
                    member["origin"] = "0 0 0"
                ET.SubElement(response, "component", member)
            root = ET.SubElement(response, "constraint", type="Fix", status="Solved")
            ET.SubElement(root, "member", instance=group[0]["instance"])
            if len(group) > 1:
                status = "OverConstrained" if self.fault == "solver" else "Solved"
                bond = ET.SubElement(response, "constraint", type="Bond", status=status)
                for item in group:
                    ET.SubElement(bond, "member", instance=item["instance"])
        if request.tag == "identify":
            return
        boxes = self.boxes(state, directory)
        low, high = self.envelope(boxes.values())
        ET.SubElement(response, "envelope", bounds=" ".join(map(str, (*low, *high))))
        if request.tag == "interference":
            data = ET.SubElement(response, "interference")
            for (first, (lo1, hi1)), (second, (lo2, hi2)) in combinations(boxes.items(), 2):
                if all(min(b, d) - max(a, c) > 0 for a, b, c, d in zip(lo1, hi1, lo2, hi2)):
                    ET.SubElement(data, "pair", first=first, second=second)
        if request.tag == "refresh":
            shutil.copyfile(path, request.attrib["output"])

    def drawing(self, request, plan, path, directory, response):
        response.attrib.update(kind="drawing", name=path.stem, generated_by="2312")
        source = directory / Path(plan.attrib["source"]).name
        ET.SubElement(response, "component", source=str(source), instance="CADMCP_MASTER")
        if request.tag == "identify":
            return
        if request.tag == "stamp_drawing":
            title = plan.find("note[@kind='title']")
            update = request.find("title")
            assert update.attrib["id"] == title.get("id", "note(title)")
            for child in list(title):
                title.remove(child)
            for child in update:
                title.append(ET.fromstring(ET.tostring(child)))
            if (legacy := plan.find("note[@kind='revisions']")) is not None:
                plan.remove(legacy)
            if (previous := plan.find("revision_table")) is not None:
                plan.remove(previous)
            table = ET.fromstring(ET.tostring(request.find("revision_table")))
            if previous is not None:
                table.set("native_id", previous.get("native_id", "table(revision)"))
                table.set("origin", previous.attrib["origin"])
            plan.append(table)
            plan.set("stamped", "true")
            path.write_text(json.dumps({"kind": "drawing", "plan": ET.tostring(plan, encoding="unicode")}), encoding="utf-8")
        model = json.loads(source.read_text(encoding="utf-8"))
        if model.get("kind") == "assembly":
            lo, hi = self.envelope(self.boxes(model, directory).values())
            extents = [b - a for a, b in zip(lo, hi)]
        elif model.get("kind") == "shaft":
            diameter = max(d for _, d in model["steps"])
            extents = [diameter, diameter, sum(length for length, _ in model["steps"])]
        else:
            extents = [model[k] for k in ("length", "width", "thickness")]
        if request.tag == "revise_plate_drawing":
            assert source == Path(request.attrib["master"])
            self.revise_ordinates(plan, model, request)
        updates = {node.attrib["ref"]: node for node in request.findall("update_fit")}
        if plan.find("centerline") is not None:
            dims = plan.findall("dimension")
            response.attrib.update(shaft="true", shaft_dimensions=" ".join(dim.attrib["ref"] for dim in dims),
                                   shaft_reference_dimensions=" ".join(dim.attrib["ref"] for dim in dims if dim.get("prefix") == "("))
            response.set("shaft_fits", " ".join(f"{dim.attrib['ref']}={fit.attrib['code']}:{fit.attrib['mode']}"
                                               for dim in dims if (fit := dim.find("fit")) is not None))
            linked_shaft = ET.SubElement(response, "shaft_model")
            self.shaft(request, model, source, linked_shaft)
            broken = plan.find("view[break]")
            if broken is not None:
                self.broken_view(response, plan, broken, extents[2])
            if plan.find("view/shaft_section") is not None and self.fault != "missing-shaft-section":
                section = ET.SubElement(response, "shaft_section", view="front", through_model="false",
                                        offset="0.5" if self.fault == "off-axis-section" else "0",
                                        hatched=str(self.fault != "missing-section-hatch").lower())
                radius = model["bore"] / 2
                for height in (-radius, radius):
                    end = extents[2] - 1 if self.fault == "short-section-wall" and height > 0 else extents[2]
                    ET.SubElement(section, "wall", height=str(height), axial_bounds=f"0 {end}")
            if self.fault != "missing-shaft-centerline":
                end = extents[2] - 1 if self.fault == "short-shaft-centerline" else extents[2]
                ET.SubElement(response, "centerline", name="shaft_axis", view="front", axial_bounds=f"0 {end}",
                              associative=str(self.fault != "detached-shaft-centerline").lower())
        scales = {}
        views = {}
        for v in plan.findall("view"):
            scales[v.attrib["kind"]] = float(v.attrib["scale"])
            views[v.attrib["kind"]] = v
            ET.SubElement(response, "view", kind=v.attrib["kind"])
        for dim in plan.findall("dimension"):
            ref, view, kind = (dim.attrib[k] for k in ("ref", "view", "kind"))
            if ref.startswith("overall_"):
                value = extents["xyz".index(ref[-1])]
                if self.fault == "stale-shaft-dimension" and plan.find("centerline") is not None:
                    value -= 1
                if self.fault == "projected-shaft-length" and (broken := response.find("broken_view")) is not None:
                    value = (float(broken.attrib["right"]) - float(broken.attrib["left"])) / float(broken.attrib["scale"])
            elif ref.startswith("step") and model.get("kind") == "shaft":
                index, mode = ref.removeprefix("step").split("_")
                value = model["steps"][int(index)][int(mode == "dia")]
            elif ref == "bore0_dia":
                value = model["bore"]
            elif kind == "ordinate":
                axis = 0 if dim.attrib["axis"] == "h" else 1
                if request.tag in {"build_drawing", "revise_plate_drawing"} and not dim.get("binding") and dim.get("arc") == "true" and "groups" in model:
                    point = tuple(map(float, dim.attrib["point"].split()))
                    origin = tuple(map(float, views[view].attrib["origin"].split()))
                    midpoint = dict(zip("xyz", map(float, plan.attrib["midpoint"].split())))
                    axes = views[view].attrib["axes"].split()
                    if {item.lstrip("-") for item in axes} == {"x", "y"}:
                        for gi, group in enumerate(model["groups"]):
                            for hi, center in enumerate(group["centers"]):
                                projected = [
                                    base + (float(center[key]) - midpoint[key]) * scales[view] * (-1 if ax.startswith("-") else 1)
                                    for ax, base in zip(axes, origin) for key in (ax.lstrip("-"),)
                                ]
                                if math.dist(projected, point) <= 0.002:
                                    key = axes[axis].lstrip("-")
                                    dim.attrib.update(binding=f"{gi} {hi}", model_axis=key, before=center[key],
                                                      sign="-1" if axes[axis].startswith("-") else "1")
                value = self.ordinate_value(model, dim, scales[view])
            elif kind == "diameter":
                value = next(group["diameter"] for group in model["groups"] if group["name"] == ref)
            else:
                raise AssertionError(f"Unexpected simulated dimension {ref}")
            entry = ET.SubElement(response, "dimension", ref=ref, kind=kind, view=view, value=str(value),
                                  id=dim.get("native_id", f"dimension({ref})"),
                                  associative=str(self.fault != "detach-dimension").lower(), nominal="true")
            if binding := dim.get("plate_ordinate"):
                entry.set("plate_ordinate", binding)
                model_axis, datum, *members = binding.split()
                coordinates = []
                for member in members:
                    gi, hi = (int(index) for index in member.removeprefix("Hole_").split("_"))
                    measured = float(model["groups"][gi - 1]["centers"][hi - 1][model_axis[-1]])
                    coordinates.append((-measured if model_axis.startswith("-") else measured) - float(datum))
                entry.set("plate_ordinate_valid", str(all(abs(expected - value) <= 0.002 for expected in coordinates)).lower())
            if self.fault == "replaced-ordinate" and request.tag == "refresh" and ref == "ord:top.x=15":
                entry.set("id", "dimension(replacement)")
            if dim.get("section_edge") == "true" and self.fault != "wrong-bore-witness":
                entry.set("section_wall_heights", f"{-value/2} {value/2}")
            for label in ("prefix", "suffix"):
                if label in dim.attrib:
                    entry.set(label, dim.attrib[label].strip())
            fit = dim.find("fit")
            if fit is not None:
                update = updates.get(ref)
                if update is not None and self.fault != "ignore-fit-refresh":
                    assert float(update.attrib["nominal"]) == value
                    fit.attrib.update({key: item for key, item in update.attrib.items() if key not in {"ref", "nominal"}})
                if self.fault != "missing-native-fit":
                    native = ET.SubElement(entry, "fit", {key: item for key, item in fit.attrib.items() if key != "code"})
                    if self.fault == "cast-fit-precision":
                        native.set("decimals", "2")
                    if self.fault == "swap-fit-sign":
                        native.set("lower_mm", str(-float(native.attrib["lower_mm"])))
            if self.fault == "missing-shaft-diameter-symbol" and dim.get("shaft_diameter") == "true":
                entry.set("prefix", "")
            if self.fault == "wrong-hole-quantity" and kind == "diameter":
                entry.set("prefix", "3×")
        for note in plan.findall("note"):
            if self.fault == "cold-note-loss" and request.tag == "read" and plan.get("stamped") and not note.get("kind"):
                continue
            if self.fault == "cold-plate-note-loss" and request.tag == "read" and plan.get("plate_revised") and not note.get("kind"):
                continue
            reported = ET.fromstring(ET.tostring(note))
            reported.set("id", note.get("id", f"note({note.get('kind')})"))
            response.append(reported)
        if (table := plan.find("revision_table")) is not None:
            native_table = ET.SubElement(response, "revision_table", id=table.get("native_id", "table(revision)"),
                                         origin=table.attrib["origin"])
            header = [column.attrib["label"] for column in table.findall("column")]
            rows = [[cell.text or "" for cell in row] for row in table.findall("row")]
            cold = request.tag == "read" and plan.get("stamped")
            for index, values in enumerate([header, *rows]):
                row = ET.SubElement(native_table, "header" if index == 0 else "row")
                for value in values:
                    editable = not (cold and self.fault == "cold-locked-revision")
                    cell = ET.SubElement(row, "cell", editable=str(editable).lower())
                    ET.SubElement(cell, "raw").text = value
                    ET.SubElement(cell, "displayed").text = "?" if cold and self.fault == "cold-revision" and index != 0 else value
        tables, balloons = plan.findall("bom"), plan.findall("balloon")
        response.attrib.update(parts_lists_expected=str(len(tables)), balloons_expected=str(len(balloons)))
        if tables or balloons:
            instances = {item["instance"]: json.loads((directory / Path(item["source"]).name).read_text(encoding="utf-8"))
                         for group in model["groups"] for item in group}
            codes = {instance: native["part_no"] for instance, native in instances.items()}
            quantities = Counter(codes.values())
            for table in tables:
                linked = self.fault != "unlinked-list" and not (self.fault == "cold-list" and directory.name != "work")
                listing = ET.SubElement(response, "bom", linked=str(linked).lower())
                for row in table.findall("row"):
                    native = instances[row.find("component").attrib["instance"]]
                    qty = str(quantities[native["part_no"]]) if self.fault != "fractional-qty" else "1.5"
                    ET.SubElement(listing, "row", item=row.attrib["item"], part_no=native["part_no"],
                                  title=native["title"], material=native["material"], qty=qty)
            for entry in balloons:
                if self.fault == "removed-balloon":
                    continue
                instance = entry.attrib["instance"]
                if self.fault == "wrong-leader":
                    instance = next((key for key in instances if key != instance and codes[key] == codes[instance]), instance)
                ET.SubElement(response, "balloon", item=entry.attrib["item"], view=entry.attrib["view"],
                              instance=instance, part_no=codes[instance], associated="true")
        if request.tag == "pdf":
            Path(request.attrib["output"]).write_bytes(b"%PDF-1.7\n" + ET.tostring(response))
        if request.tag in {"build_drawing", "refresh"}:
            Path(request.attrib["output"]).write_text(json.dumps({"kind": "drawing", "plan": ET.tostring(plan, encoding="unicode")}), encoding="utf-8")
        if request.tag == "revise_plate_drawing":
            path.write_text(json.dumps({"kind": "drawing", "plan": ET.tostring(plan, encoding="unicode")}), encoding="utf-8")

    def ordinate_value(self, model, dim, scale):
        axis = 0 if dim.attrib["axis"] == "h" else 1
        a, b = (float(dim.attrib[k].split()[axis]) for k in ("point", "datum"))
        value = (a - b) / scale
        if (binding := dim.get("binding")) and self.fault != "stale-hole-ordinate":
            gi, hi = map(int, binding.split())
            now = model["groups"][gi]["centers"][hi][dim.attrib["model_axis"]]
            value += (float(now) - float(dim.attrib["before"])) * int(dim.attrib["sign"])
        return abs(value)

    def revise_ordinates(self, plan, model, request):
        old = plan.findall("dimension[@plate_ordinate]")
        scales = {v.attrib["kind"]: float(v.attrib["scale"]) for v in plan.findall("view")}
        for row in request.findall("dimension"):
            binding, view = row.attrib["plate_ordinate"], row.attrib["view"]
            axis, datum, *holes = binding.split()
            px, py, _ = map(float, row.attrib["model_point"].split())
            assert any(math.dist((px, py), (float(center["x"]), float(center["y"]))) <= 0.002
                       for group in model["groups"] for center in group["centers"])
            candidates = []
            for prior in old:
                old_axis, old_datum, *old_holes = prior.attrib["plate_ordinate"].split()
                if (prior.attrib["view"] == view and (axis, datum) == (old_axis, old_datum) and set(holes).intersection(old_holes)
                        and math.isclose(self.ordinate_value(model, prior, scales[view]), float(row.attrib["nominal"]), abs_tol=0.002)):
                    candidates.append(prior)
            if candidates:
                prior = next((item for item in candidates if item.attrib["plate_ordinate"] == binding), candidates[-1])
                old.remove(prior)
                prior.set("native_id", prior.get("native_id", f"dimension({prior.attrib['ref']})"))
                prior.attrib.update(ref=row.attrib["ref"], plate_ordinate=binding)
            else:
                plan.append(ET.fromstring(ET.tostring(row)))
        for dim in old:
            plan.remove(dim)
        plan.set("plate_revised", "true")

    def broken_view(self, response, plan, view, full):
        cuts = view.findall("break")
        response.set("shaft_breaks", " ".join(cut.get("start") + "," + cut.get("end") for cut in cuts))
        if self.fault == "missing-native-break":
            return
        scale = float(view.attrib["scale"])
        center_x, center_y = map(float, view.attrib["origin"].split())
        removed = sum(float(cut.attrib["end"]) - float(cut.attrib["start"]) for cut in cuts)
        width = (full - removed) * scale + sum(float(cut.attrib["gap"]) for cut in cuts)
        if self.fault == "incorrect-break-width":
            width += 1
        width_mm = plan.attrib["size"].split()[0]
        native = ET.SubElement(response, "broken_view", view=view.attrib["kind"], pieces=str(len(cuts) + 1), scale=str(scale),
                               left=str(center_x - width / 2), right=str(center_x + width / 2), center_y=str(center_y),
                               valid="true", sheet_width=width_mm)
        for cut in cuts:
            actual = dict(cut.attrib, visible="true")
            if self.fault == "incorrect-break-gap":
                actual["gap"] = "4"
            if self.fault == "hidden-break-lines":
                actual["visible"] = "false"
            ET.SubElement(native, "break", actual)


@pytest.fixture
def runner(monkeypatch):
    from cadmcp.adapters.nx import adapter

    journal = Journal()
    # Keep simulated NX process calls local to its adapter. Other libraries
    # may run their own environment checks while preparing a drawing.
    monkeypatch.setattr(adapter, "shutil", SimpleNamespace(which=lambda _: "/test/nx/run_journal.exe",
                                                           copyfile=shutil.copyfile))
    monkeypatch.setattr(adapter, "subprocess", SimpleNamespace(run=journal, TimeoutExpired=subprocess.TimeoutExpired))
    return journal


def verify_plate_workflow(svc, target):
    spec = PartSpec.model_validate(fixture("nxaccept")[0])
    svc.change_begin("nxaccept", target=target)
    built = svc.build(spec)
    file = Path(built["file"])
    assert file.suffix == ".prt" and built["rules"]["passed"]
    native = svc.open_existing(str(file), native_readback=True)
    assert native["readonly"] and native["source"] == "cad" and native["bbox_mm"] == pytest.approx([80, 50, 8])
    assert sorted(hole["center_mm"] for hole in native["holes"]) == [[-25, 0], [25, 0]]
    assert all(hole["diameter_mm"] == pytest.approx(7) for hole in native["holes"])
    renamed = svc.set_parameters(spec.name, {"Thickness": 12})
    assert renamed["ok"]
    published = Path(svc.commit("A")["release"]) / file.name
    published_hash = file_digest(published)
    cold = svc.open_existing(str(published), native_readback=True)
    assert cold["bbox_mm"] == pytest.approx([80, 50, 12])
    output = svc.export_release(str(published), "step")
    assert Path(output["file"]).read_bytes().startswith(b"ISO-10303-21;")
    assert output["source_sha256"] == published_hash
    changed = svc.edit_existing(file.name, [{"op": "set_variable", "name": "CADMCP_Thickness", "value": 16},
                                            {"op": "set_variable", "name": "CADMCP_Dia_Mount", "value": 8}])
    assert changed["ok"] and changed["applied"]
    edited = svc.open_existing(str(file), native_readback=True)
    assert edited["volume_mm3"] == pytest.approx((80 * 50 - 2 * math.pi * 4**2) * 16)
    for hole in edited["holes"]:
        assert hole["diameter_mm"] == pytest.approx(8) and hole["depth_bounds_mm"] == pytest.approx([0, 16])
    assert file_digest(published) == published_hash
    return file


@pytest.mark.usefixtures("signed_commits")
def test_nx_plate_workflow_and_foreign_prt_rejection(svc, runner, tmp_path):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    assert adapter.capabilities()["build_drawing"] == "partial"
    verify_plate_workflow(svc, "nx2312")
    non_nx = tmp_path / "creo.prt"
    non_nx.write_bytes(b"foreign format")
    assert adapter.file_version(non_nx) is None
    with pytest.raises(CadError) as error:
        NXAdapter("2406")
    assert error.value.code == TARGET_UNAVAILABLE


def test_nx_hole_coordinates_are_independently_editable_with_signed_values(svc, runner):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    spec = PartSpec.model_validate(fixture("nxsigned")[0])
    svc.change_begin("nxsigned", target="nx2312")
    path = Path(svc.build(spec)["file"])
    moves = {"CADMCP_HoleX_Mount_1": -20, "CADMCP_HoleY_Mount_1": -5, "CADMCP_HoleX_Mount_2": 0}
    controls = {row["name"]: row for row in adapter.inspect(path)["variables"]}
    assert all(controls[name]["kind"] == "signed" for name in moves)
    edits = [{"op": "set_variable", "name": name, "value": value} for name, value in moves.items()]
    result = svc.edit_existing(path.name, edits)
    assert result["ok"] and result["applied"]
    native = adapter.read_native(path)
    assert [hole["center_mm"] for hole in native["holes"]] == [[-20, -5], [0, 0]]
    assert all(hole["depth_bounds_mm"] == [0, 8] and hole["diameter_mm"] == 7 for hole in native["holes"])


def test_nx_hole_move_requires_redetailing_when_shared_ordinate_splits(svc, runner, tmp_path):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    spec = PartSpec.model_validate(fixture("nxsplit")[0])
    svc.change_begin("nxsplit", target="nx2312")
    path = Path(svc.build(spec)["file"])
    drawing = Path(svc.build(DrawingSpec(model=spec.name))["file"])
    original = file_digest(drawing)
    edits = parse_edits([{"op": "set_variable", "name": "CADMCP_HoleY_Mount_2", "value": 5}])
    assert adapter.apply_edits(path, edits)["regen"]["status"] == "ok"
    assert adapter.refresh(drawing)["status"] == "errors"
    pdf = tmp_path / "drawing.pdf"
    with pytest.raises(CadError, match="valid associative annotations"):
        adapter.export(drawing, "pdf", pdf)
    assert file_digest(drawing) == original and not pdf.exists()


def add_simulated_nx_note(drawing, identifier, text):
    doc = json.loads(drawing.read_text(encoding="utf-8"))
    plan = ET.fromstring(doc["plan"])
    note = ET.SubElement(plan, "note", id=identifier, origin="80 55")
    ET.SubElement(note, "line").text = text
    drawing.write_text(json.dumps({**doc, "plan": ET.tostring(plan, encoding="unicode")}), encoding="utf-8")


@pytest.mark.usefixtures("signed_commits")
def test_nx_registered_hole_move_reissues_split_ordinates_and_dependents(svc, runner):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    plate, pad, assembly = fixture("nxreissue")
    plate["parameters"]["RowStart"] = -25
    plate["features"][0]["pattern"]["origin"][0] = "RowStart"

    svc.change_begin("nxreissue", target="nx2312")
    specs = (PartSpec.model_validate(plate), DrawingSpec(model=plate["name"]),
             PartSpec.model_validate(pad), DrawingSpec(model=pad["name"]),
             AssemblySpec.model_validate(assembly), DrawingSpec(model=assembly["name"]))
    originals = [Path(svc.build(spec)["file"]) for spec in specs]
    unchanged_drawing = originals[3]
    add_simulated_nx_note(unchanged_drawing, "pad-inspection", "Inspect pad after deburring")
    add_simulated_nx_note(originals[1], "plate-inspection", "Check both hole centres after deburring")
    check_assemblies(svc)
    release = Path(svc.commit("A")["release"])
    archived = {file: file_digest(file) for file in release.iterdir() if file.is_file()}
    svc = CadService(svc.policy, [Target("nx2312", adapter)])
    server = init(svc)

    async def resume():
        response = await server.call_tool("cad_change_begin", {"project": "nxreissue", "base_revision": "A"})
        assert not response.is_error
        return response.structured_content

    first_call = len(runner.calls)
    session = anyio.run(resume)
    assert session["ok"] and session["base_revision"] == "A" and session["spec_sha256_verified"]
    work = Path(session["workspace"]) / "work"
    path, drawing, _, _, assembled, assembly_drawing = [work / file.name for file in originals]
    assert all(file_digest(work / file.name) == archived[release / file.name] for file in originals)
    assert not any(call.tag.startswith("build") for call in runner.calls[first_call:])
    assert set(session["restored_models"]) == {file.stem for file in originals}
    assert set(model["name"] for model in svc.rollback()["models"]) == set(session["restored_models"])

    async def revise(dry_run):
        response = await server.call_tool("cad_move_plate_holes", {"name": plate["name"], "dry_run": dry_run,
                                                                  "moves": [{"group": "Mount", "index": 2, "y": 5}]})
        assert not response.is_error
        return response.structured_content

    plan = anyio.run(revise, True)
    assert plan["ok"] and not plan["applied"] and not any(call.tag == "edit" for call in runner.calls)
    assert plan["planned_dependents"] == [drawing.stem, assembled.stem, assembly_drawing.stem]
    original_ids = [h.attrib["id"] for h in adapter._read(path).findall("hole")]
    old_drawing = adapter._read(drawing)
    note = old_drawing.find("note[@id='plate-inspection']")
    shared = old_drawing.find("dimension[@ref='ord:top.y=25']")
    first_call = len(runner.calls)
    result = anyio.run(revise, False)
    assert result.get("applied") and result["rebuilt_dependents"] == plan["planned_dependents"], result
    assert sum(call.tag == "edit" for call in runner.calls[first_call:]) == 1
    assert sum(call.tag == "revise_plate_drawing" for call in runner.calls[first_call:]) == 1
    assert not any(call.tag == "build_drawing" and Path(call.attrib["source"]).name == path.name
                   for call in runner.calls[first_call:])
    assert [h.attrib["id"] for h in adapter._read(path).findall("hole")] == original_ids
    assert [h["center_mm"] for h in adapter.read_native(path)["holes"]] == [[-25, 0], [25, 5]]
    native = adapter.read_native(drawing)
    ys = {dim["name"]: dim["value_mm"] for dim in native["dimensions"]
          if dim["name"].startswith("ord:top.y=") and dim["associative"]}
    assert ys == {"ord:top.y=0": 0, "ord:top.y=25": 25, "ord:top.y=30": 30} and native["dangling"] == 0
    assert next(d["id"] for d in native["dimensions"] if d["name"] == "ord:top.y=25") == shared.attrib["id"]
    after = adapter._read(drawing).find("note[@id='plate-inspection']")
    assert ET.tostring(after) == ET.tostring(note)
    assert [view["type"] for view in svc.get_model(drawing.stem)["spec"]["views"]] == native["views"]
    assert adapter.read_native(assembly_drawing)["references"] == [str(assembled)]
    spec = PartSpec.model_validate_json(path.with_name(plate["name"] + ".spec.json").read_bytes())
    hole = spec.features[0]
    assert hole.position_overrides == {2: (None, 5)} and hole.pattern.origin == ("RowStart", 0)
    changed_param = spec.model_copy(update={"parameters": {**spec.parameters, "RowStart": -20}})
    assert [h.uv for h in resolve_part(changed_param).holes[0].instances] == [(-20, 0), (30, 5)]
    assert svc.validate()["gates"]["drawings_no_error"]
    check_assemblies(svc)
    revision_b = Path(svc.commit("B")["release"])
    record = json.loads((revision_b / "change_report.json").read_text(encoding="utf-8"))
    assert record["base_revision"] == "A"
    assert record["spec_sha256"][f"{plate['name']}.spec.json"] == file_digest(revision_b / f"{plate['name']}.spec.json")
    pad_drawing = adapter.read_native(revision_b / unchanged_drawing.name)
    assert "Inspect pad after deburring" in pad_drawing["notes"]
    assert "Check both hole centres after deburring" in adapter.read_native(revision_b / drawing.name)["notes"]
    pdf = Path(svc.export_release(str(revision_b / drawing.name), "pdf")["file"])
    step = Path(svc.export_release(str(revision_b / path.name), "step")["file"])
    assert pdf.read_bytes().startswith(b"%PDF-") and step.read_bytes().startswith(b"ISO-10303-21;")
    assert all(file_digest(file) == digest for file, digest in archived.items())


@pytest.mark.parametrize("change", ["native", "spec", "reference", "legacy"])
@pytest.mark.usefixtures("signed_commits")
def test_nx_restore_checks_release_integrity_and_keeps_previous_session_on_error(svc, runner, change):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    spec = PartSpec.model_validate(fixture("restore")[0])
    initial = svc.change_begin("restore", target="nx2312")
    native = Path(svc.build(spec)["file"])
    drawing = Path(svc.build(DrawingSpec(model=spec.name))["file"])
    archive = Path(svc.commit("A")["release"])
    manifest = archive / "change_report.json"
    report = json.loads(manifest.read_text(encoding="utf-8"))
    if change == "native":
        with (archive / native.name).open("ab") as out:
            out.write(b"invalid")
    elif change == "spec":
        (archive / f"{spec.name}.spec.json").write_text(spec.model_dump_json(indent=3), encoding="utf-8")
    else:
        if change == "reference":
            report["release_references"][drawing.name]["internal"] = []
        else:
            del report["spec_sha256"]
        manifest.write_text(json.dumps(report), encoding="utf-8")
    if change == "legacy":
        restored = svc.change_begin("restore", base_revision="A")
        assert restored["ok"] and not restored["spec_sha256_verified"]
        assert set(restored["restored_models"]) == {native.stem, drawing.stem}
    else:
        before = set(svc.policy.workspace_root.iterdir())
        with pytest.raises(CadError) as error:
            svc.change_begin("restore", base_revision="A")
        assert error.value.code == CHECKS_NOT_PASSED
        assert svc.change_status()["change_id"] == initial["change_id"]
        assert set(svc.policy.workspace_root.iterdir()) == before


@pytest.mark.parametrize(("fault", "message"), [
    ("detach-dimension", "nominal associative dimension"),
    ("cold-plate-note-loss", "changed existing drawing annotations"),
])
def test_nx_registered_hole_move_restores_plate_spec_and_drawing_if_reissue_fails(svc, runner, fault, message):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    spec = PartSpec.model_validate(fixture("nxrecover")[0])
    svc.change_begin("nxrecover", target="nx2312")
    path = Path(svc.build(spec)["file"])
    drawing = Path(svc.build(DrawingSpec(model=spec.name))["file"])
    add_simulated_nx_note(drawing, "plate-inspection", "Keep the manufacturing inspection note")
    hashes = {file: file_digest(file) for file in (path, drawing, path.with_name(spec.name + ".spec.json"))}

    with pytest.raises(CadError, match="breaks through") as error:
        svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=1, x=-39)])
    assert error.value.code == SPEC_INVALID and not any(call.tag == "edit" for call in runner.calls)

    runner.fault = fault
    with pytest.raises(CadError, match=message):
        svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=1, y=-5)])
    assert any(call.tag == "edit" for call in runner.calls)
    assert all(file_digest(file) == digest for file, digest in hashes.items())
    assert svc.get_model(spec.name)["spec"]["features"][0]["position_overrides"] == {}
    runner.fault = ""
    assert svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=1, y=-5)])["applied"]


@pytest.mark.parametrize(("value", "fault", "message"), [
    (-37, "", "breaks through a plate edge"),
    (18, "", "overlapping or tangent holes"),
    (-20, "ignore-hole-position", "full-depth Mount hole"),
    (-20, "unsaved-hole-position", "full-depth Mount hole"),
    (-20, "replaced-hole-feature", "original native hole features"),
])
def test_nx_does_not_publish_an_invalid_native_hole_move(svc, runner, value, fault, message):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    spec = PartSpec.model_validate(fixture("nxbadmove")[0])
    svc.change_begin("nxbadmove", target="nx2312")
    path = Path(svc.build(spec)["file"])
    original = file_digest(path)
    runner.fault = fault
    edits = parse_edits([{"op": "set_variable", "name": "CADMCP_HoleX_Mount_1", "value": value}])
    result = adapter.apply_edits(path, edits)
    assert result["regen"]["status"] == "errors" and message in result["regen"]["errors"][0]
    assert result["after"] is None and file_digest(path) == original
    assert any(call.tag == "edit" for call in runner.calls) == bool(fault)


def shaft_fixture(fit=None):
    return PartSpec.model_validate({"name": "nxshaft", "part_no": "NX-S01", "title": "阶梯轴", "material": "45#",
                                    "parameters": {"SeatLength": 20},
                                    "base": {"type": "shaft", "steps": [{"length": "SeatLength", "diameter": 25},
                                                                         {"length": 38, "diameter": 36, "tolerance": fit},
                                                                         {"length": 24, "diameter": 20}]}})


def verify_shaft_workflow(svc, target, fit=None):
    spec = shaft_fixture(fit)
    svc.change_begin("nxshaft", target=target)
    built = svc.build(spec)
    file = Path(built["file"])
    assert built["rules"]["passed"] and file.suffix == ".prt"
    drawing = svc.build(DrawingSpec(model=spec.name))
    drawing_file = Path(drawing["file"])
    assert drawing["rules"]["passed"]

    def read(expected):
        data = svc.open_existing(str(file), native_readback=True)
        assert data["kind"] == "part" and data["base_type"] == "shaft" and data["source"] == "cad"
        assert data["feature_names"][-3:] == ["Base", "ShaftStep_2", "ShaftStep_3"]
        assert data["bbox_mm"] == pytest.approx([max(d for _, _, d in expected)] * 2 + [expected[-1][1]], abs=0.002)
        assert data["volume_mm3"] == pytest.approx(sum((end - start) * math.pi * d**2 / 4 for start, end, d in expected))
        for step, surface, (start, end, diameter) in zip(data["shaft_steps"], data["shaft_surfaces"], expected, strict=True):
            assert step["axial_bounds_mm"] == pytest.approx([start, end])
            assert step["length_mm"] == pytest.approx(end - start) and step["diameter_mm"] == pytest.approx(diameter)
            assert surface["axial_bounds_mm"] == pytest.approx([start, end]) and surface["diameter_mm"] == pytest.approx(diameter)

    def read_drawing(path, source, end, first, second_diameter):
        drawing = svc.open_existing(str(path), native_readback=True)
        assert drawing["kind"] == "drawing" and drawing["views"] == ["front"]
        assert drawing["references"] == [str(source)] and drawing["dangling"] == 0
        assert len(drawing["centerlines"]) == 1
        axis = drawing["centerlines"][0]
        assert axis["name"] == "shaft_axis" and axis["view"] == "front" and axis["associative"]
        assert axis["axial_bounds_mm"] == pytest.approx([0, end])
        dims = {dim["name"]: dim for dim in drawing["dimensions"]}
        assert len(dims) == 7 and all(dim["associative"] and dim["nominal"] and dim["view"] == "front" for dim in dims.values())
        assert dims["overall_z"]["value_mm"] == pytest.approx(end) and dims["step0_len"]["value_mm"] == pytest.approx(first)
        assert dims["step1_dia"]["value_mm"] == pytest.approx(second_diameter) and dims["step1_dia"]["prefix"] == "<O>"
        reference_dims = [dim for ref, dim in dims.items() if ref.endswith("_len") and dim.get("prefix") == "("]
        assert len(reference_dims) == 1 and reference_dims[0]["suffix"] == ")"
        if fit == "k6":
            expected_upper = 0.018 if second_diameter == 36 else 0.015
            assert dims["step1_dia"]["fit"] == {"code": "k6", "mode": "deviations", "upper_mm": expected_upper,
                                                "lower_mm": 0.002, "decimals": 3}
        return drawing

    read([(0, 20, 25), (20, 58, 36), (58, 82, 20)])
    read_drawing(drawing_file, file, 82, 20, 36)
    changed = svc.set_parameters(spec.name, {"SeatLength": 22})
    assert changed["ok"] and drawing["name"] in changed["rebuilt_dependents"]
    read([(0, 22, 25), (22, 60, 36), (60, 84, 20)])
    release = Path(svc.commit("A")["release"])
    archived_model, archived_drw = release / file.name, release / drawing_file.name
    old = read_drawing(archived_drw, archived_model, 84, 22, 36)
    assert old["revision_rows"] == 1 and "版本 A" in old["notes"]
    hashes = {path: file_digest(path) for path in (archived_model, archived_drw)}
    for path, fmt, signature in ((archived_model, "step", b"ISO-10303-21;"), (archived_drw, "pdf", b"%PDF-")):
        exported = svc.export_release(str(path), fmt)
        assert exported["source_sha256"] == hashes[path] and Path(exported["file"]).read_bytes().startswith(signature)

    after_diameter = 28 if fit else 40
    edit = svc.edit_existing(file.name, [{"op": "set_variable", "name": "CADMCP_ShaftL1", "value": 25},
                                         {"op": "set_variable", "name": "CADMCP_ShaftD2", "value": after_diameter}])
    assert edit["ok"] and edit["applied"]
    assert any(row["file"] == drawing_file.name and row["status"] == "ok" for row in edit["refreshed"]), edit["refreshed"]
    read([(0, 25, 25), (25, 63, after_diameter), (63, 87, 20)])
    edited = read_drawing(drawing_file, file, 87, 25, after_diameter)
    fields = lambda drawing: {(dim["name"], dim["view"], dim["kind"]) for dim in drawing["dimensions"]}
    assert fields(edited) == fields(old)
    assert {path: file_digest(path) for path in hashes} == hashes
    output = Path(svc.export(spec.name, "step")["file"])
    assert output.read_bytes().startswith(b"ISO-10303-21;")


@pytest.mark.usefixtures("signed_commits")
def test_nx_stepped_shaft_drawing_updates_and_exports(svc, runner):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    assert adapter.capabilities()["build_part.shaft"] == "partial"
    verify_shaft_workflow(svc, "nx2312")


def hollow_shaft_fixture(fit=None):
    data = shaft_fixture().model_dump()
    data["title"] = "空心阶梯轴"
    data["parameters"]["Bore"] = 10
    data["base"]["bores"] = [{"diameter": "Bore", "tolerance": fit}]
    return PartSpec.model_validate(data)


def verify_hollow_shaft_workflow(svc, target):
    spec = hollow_shaft_fixture("H7")
    svc.change_begin("nxhollowshaft", target=target)
    built = svc.build(spec)
    assert built["rules"]["passed"]
    source = Path(built["file"])
    built_drawing = svc.build(DrawingSpec(model=spec.name))
    drawing = Path(built_drawing["file"])
    assert built_drawing["rules"]["passed"]

    def verify_section(path, model, length, bore):
        data = svc.open_existing(str(path), native_readback=True)
        assert data["references"] == [str(model)] and data["dangling"] == 0
        section, = data["sections"]
        assert section["view"] == "front" and section["hatched"] and section["offset_mm"] == pytest.approx(0)
        assert data["centerlines"][0]["axial_bounds_mm"] == pytest.approx([0, length])
        dims = {dim["name"]: dim for dim in data["dimensions"]}
        hole = dims["bore0_dia"]
        assert hole["associative"] and hole["nominal"] and hole["prefix"] == "<O>" and hole["suffix"] == "H7"
        assert hole["value_mm"] == pytest.approx(bore) and hole["section_wall_heights_mm"] == pytest.approx([-bore / 2, bore / 2])
        assert hole["fit"] == {"code": "H7", "mode": "deviations", "upper_mm": 0.015 if bore == 10 else 0.018,
                               "lower_mm": 0, "decimals": 3}
        assert dims["overall_z"]["value_mm"] == pytest.approx(length)

    def verify_geometry(seat, bore):
        data = svc.open_existing(str(source), native_readback=True)
        length = seat + 62
        assert data["source"] == "cad" and data["base_type"] == "shaft"
        assert "ThroughBore" in data["feature_names"]
        hole, = data["holes"]
        assert hole["name"] == "BORE1" and hole["center_mm"] == pytest.approx([0, 0])
        assert hole["diameter_mm"] == pytest.approx(bore) and hole["depth_bounds_mm"] == pytest.approx([0, length])
        assert data["bbox_mm"] == pytest.approx([36, 36, length])
        assert data["shaft_surfaces"] == [
            {"axial_bounds_mm": pytest.approx([start, end]), "diameter_mm": pytest.approx(diameter)}
            for start, end, diameter in [(0, seat, 25), (0, length, bore), (seat, seat + 38, 36), (seat + 38, length, 20)]
        ]
        volume = sum(math.pi * (diameter**2 - bore**2) / 4 * width
                     for width, diameter in [(seat, 25), (38, 36), (24, 20)])
        assert data["volume_mm3"] == pytest.approx(volume, rel=1e-6, abs=0.03)

    verify_geometry(20, 10)
    verify_section(drawing, source, 82, 10)
    changed = svc.set_parameters(spec.name, {"SeatLength": 22})
    assert changed["ok"] and built_drawing["name"] in changed["rebuilt_dependents"]
    verify_geometry(22, 10)
    verify_section(drawing, source, 84, 10)
    release = Path(svc.commit("A")["release"])
    published_model, published_drawing = release / source.name, release / drawing.name
    verify_section(published_drawing, published_model, 84, 10)
    original = {path: file_digest(path) for path in (published_model, published_drawing)}
    for path, fmt, prefix in ((published_model, "step", b"ISO-10303-21;"), (published_drawing, "pdf", b"%PDF-")):
        exported = svc.export_release(str(path), fmt)
        assert exported["source_sha256"] == original[path] and Path(exported["file"]).read_bytes().startswith(prefix)
    edit = svc.edit_existing(source.name, [{"op": "set_variable", "name": "CADMCP_ShaftL1", "value": 25},
                                            {"op": "set_variable", "name": "CADMCP_BoreD1", "value": 12}])
    assert edit["ok"] and edit["applied"]
    assert any(row["file"] == drawing.name and row["status"] == "ok" for row in edit["refreshed"]), edit["refreshed"]
    verify_geometry(25, 12)
    verify_section(drawing, source, 87, 12)
    assert {path: file_digest(path) for path in original} == original
    output = Path(svc.export(spec.name, "step")["file"])
    assert output.read_bytes().startswith(b"ISO-10303-21;")


@pytest.mark.usefixtures("signed_commits")
def test_nx_through_bore_updates_with_shaft_length_and_exports(svc, runner):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    verify_hollow_shaft_workflow(svc, "nx2312")


@pytest.mark.parametrize("fault", ["missing-shaft-section", "off-axis-section", "missing-section-hatch", "short-section-wall", "wrong-bore-witness"])
def test_nx_rejects_invalid_section_during_rebuild_and_pdf_export(svc, runner, fault):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    spec = hollow_shaft_fixture()
    svc.change_begin("nxhollowshaft", target="nx2312")
    source = Path(svc.build(spec)["file"])
    built = svc.build(DrawingSpec(model=spec.name))
    drawing = Path(built["file"])
    pdf = Path(svc.export(built["name"], "pdf")["file"])
    original = {path: file_digest(path) for path in (source, drawing, pdf)}
    runner.fault = fault
    with pytest.raises(CadError, match="valid associative annotations"):
        svc.export(built["name"], "pdf")
    assert {path: file_digest(path) for path in original} == original
    with pytest.raises(CadError, match="planned longitudinal section|detached native annotations") as error:
        svc.set_parameters(spec.name, {"Bore": 11})
    assert error.value.code == NATIVE_ERROR
    assert all(file_digest(path) == original[path] for path in (drawing, pdf))
    with pytest.raises(CadError, match="needs rebuild"):
        svc.export(built["name"], "pdf")


@pytest.mark.parametrize("fault", ["shallow-bore", "off-center-bore"])
def test_nx_rejects_invalid_bore_before_replacing_native_file(svc, runner, fault):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    spec = hollow_shaft_fixture()
    svc.change_begin("nxhollowshaft", target="nx2312")
    source = Path(svc.build(spec)["file"])
    digest = file_digest(source)
    runner.fault = fault
    with pytest.raises(CadError, match="full-depth coaxial shaft bore") as error:
        svc.set_parameters(spec.name, {"Bore": 11})
    assert error.value.code == NATIVE_ERROR and file_digest(source) == digest


def test_nx_rejects_native_edit_that_would_reduce_bore_wall_below_minimum(svc, runner):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    svc.change_begin("nxhollowshaft", target="nx2312")
    source = Path(svc.build(hollow_shaft_fixture())["file"])
    digest = file_digest(source)
    edited = adapter.apply_edits(source, [SimpleNamespace(op="set_variable", name="CADMCP_BoreD1", value=19)])
    assert edited["regen"]["status"] == "errors" and "radial wall" in edited["regen"]["errors"][0]
    assert file_digest(source) == digest and all(call.tag != "edit" for call in runner.calls)


def long_shaft_fixture(two_breaks=False):
    raw = shaft_fixture().model_dump()
    if two_breaks:
        raw["parameters"]["SeatLength"] = 190
    raw["parameters"]["Span"] = 340
    raw["base"]["steps"][1]["length"] = "Span"
    return PartSpec.model_validate(raw)


def verify_broken_shaft_workflow(svc, target):
    svc.change_begin("nxbroken", target=target)
    spec = long_shaft_fixture()
    part = Path(svc.build(spec)["file"])
    drawing = Path(svc.build(DrawingSpec(model=spec.name))["file"])

    def read(path, source, full_length, model_break):
        data = svc.open_existing(str(path), native_readback=True)
        assert data["references"] == [str(source)] and data["views"] == ["front"] and data["dangling"] == 0
        assert len(data["broken_views"]) == 1
        view = data["broken_views"][0]
        assert view["piece_count"] == 2 and view["valid"]
        low, high = view["sheet_bounds_x_mm"]
        assert high - low == pytest.approx((full_length - model_break[1] + model_break[0]) * view["scale"] + 8, abs=0.25)
        assert view["breaks"][0]["axial_bounds_mm"] == pytest.approx(model_break, abs=0.002)
        assert view["breaks"][0]["visible"] and view["breaks"][0]["gap_mm"] == pytest.approx(8.0, abs=0.15)
        dims = {dim["name"]: dim for dim in data["dimensions"]}
        assert dims["overall_z"]["value_mm"] == pytest.approx(full_length, abs=0.025)
        middle_length = 340 if model_break[1] == 324 else 350
        assert dims["step1_len"]["value_mm"] == pytest.approx(middle_length, abs=0.025)
        assert all(dim["associative"] and dim["nominal"] for dim in dims.values())
        assert data["centerlines"][0]["axial_bounds_mm"] == pytest.approx([0, full_length], abs=0.025)

    read(drawing, part, 384, (56, 324))
    changed = svc.set_parameters(spec.name, {"Span": 350})
    assert drawing.stem in changed["rebuilt_dependents"]
    release = Path(svc.commit("A")["release"])
    archived = release / drawing.name
    read(archived, release / part.name, 394, (56, 334))
    digest = file_digest(archived)
    pdf = svc.export_release(str(archived), "pdf")
    assert pdf["source_sha256"] == digest and Path(pdf["file"]).read_bytes().startswith(b"%PDF-")
    edited = svc.edit_existing(part.name, [{"op": "set_variable", "name": "CADMCP_ShaftL3", "value": 29}])
    assert [(row["file"], row["status"]) for row in edited["refreshed"]] == [(drawing.name, "ok")]
    read(drawing, part, 399, (56, 334))
    assert file_digest(archived) == digest


@pytest.mark.usefixtures("signed_commits")
def test_nx_shaft_break_keeps_true_dimensions_through_release_and_native_edit(svc, runner):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    verify_broken_shaft_workflow(svc, "nx2312")
    request = next(call for call in runner.calls if call.tag == "build_drawing")
    total = request.find("dimension[@ref='overall_z']")
    first, second = (float(total.attrib[key].split()[0]) for key in ("first", "second"))
    assert second - first == pytest.approx(384 * float(request.find("view").attrib["scale"]), abs=0.025)


def test_nx_shaft_multiple_native_breaks_and_explicit_full_view(svc, runner):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    spec = long_shaft_fixture(two_breaks=True)
    svc.change_begin("nxbroken", target="nx2312")
    svc.build(spec)
    shortened = adapter.read_native(Path(svc.build(DrawingSpec(model=spec.name))["file"]))
    view = shortened["broken_views"][0]
    assert view["piece_count"] == 3
    assert [row["axial_bounds_mm"] for row in view["breaks"]] == [[25, 165], [226, 494]]
    assert shortened["dangling"] == 0
    full = adapter.read_native(Path(svc.build(DrawingSpec(model=spec.name, name="full_view", broken_view=False))["file"]))
    assert full["broken_views"] == [] and full["dangling"] == 0


@pytest.mark.parametrize("fault", ["missing-native-break", "incorrect-break-width", "incorrect-break-gap",
                                 "hidden-break-lines", "projected-shaft-length"])
def test_nx_break_verification_preserves_drawing_and_pdf(svc, runner, tmp_path, fault):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    spec = long_shaft_fixture()
    svc.change_begin("nxbroken", target="nx2312")
    svc.build(spec)
    drawing = Path(svc.build(DrawingSpec(model=spec.name))["file"])
    pdf = tmp_path / "broken.pdf"
    adapter.export(drawing, "pdf", pdf)
    previous = [file_digest(path) for path in (drawing, pdf)]
    runner.fault = fault
    assert adapter.read_native(drawing)["dangling"] > 0
    assert adapter.refresh(drawing)["status"] == "errors"
    with pytest.raises(CadError, match="valid associative annotations"):
        adapter.export(drawing, "pdf", pdf)
    assert [file_digest(path) for path in (drawing, pdf)] == previous


def test_nx_existing_view_break_cannot_hide_an_axial_shoulder_after_edit(svc, runner):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    spec = long_shaft_fixture()
    svc.change_begin("nxbroken", target="nx2312")
    part = Path(svc.build(spec)["file"])
    drawing = Path(svc.build(DrawingSpec(model=spec.name))["file"])
    original = file_digest(drawing)
    edited = svc.edit_existing(part.name, [{"op": "set_variable", "name": "CADMCP_ShaftL2", "value": 300}])
    assert edited["refreshed"][0]["status"] == "errors"
    assert file_digest(drawing) == original and adapter.read_native(drawing)["dangling"] > 0


@pytest.mark.usefixtures("signed_commits")
def test_nx_shaft_fit_deviations_update_when_diameter_crosses_a_band(svc, runner):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    verify_shaft_workflow(svc, "nx2312", "k6")
    values = [update.attrib for call in runner.calls for update in call.findall("update_fit")]
    assert values == [{"ref": "step1_dia", "nominal": "28.0", "mode": "deviations", "code": "k6",
                       "upper_mm": "0.015", "lower_mm": "0.002", "decimals": "3"}]
    compiled = next(call for call in runner.calls if call.tag == "build_drawing")
    front = compiled.find("view")
    fit_dim = compiled.find("dimension[@ref='step1_dia']")
    assert float(fit_dim.attrib["origin"].split()[1]) > float(front.attrib["origin"].split()[1]) + 18 * float(front.attrib["scale"])


def test_nx_blocks_pdf_until_a_stale_native_shaft_fit_is_repaired(svc, runner, tmp_path):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    svc.change_begin("nxshaft", target="nx2312")
    spec = shaft_fixture("k6")
    model = Path(svc.build(spec)["file"])
    drawing = Path(svc.build(DrawingSpec(model=spec.name))["file"])
    pdf = tmp_path / "shaft.pdf"
    adapter.export(drawing, "pdf", pdf)
    hashes = tuple(file_digest(path) for path in (drawing, pdf))
    changes = [SimpleNamespace(op="set_variable", name="CADMCP_ShaftD2", value=28)]
    assert adapter.apply_edits(model, changes)["regen"]["status"] == "ok"

    stale = adapter.read_native(drawing)
    assert stale["dangling"] > 0
    with pytest.raises(CadError, match="valid associative annotations"):
        adapter.export(drawing, "pdf", pdf)
    runner.fault = "ignore-fit-refresh"
    assert adapter.refresh(drawing, [model])["status"] == "errors"
    assert tuple(file_digest(path) for path in (drawing, pdf)) == hashes

    runner.fault = ""
    assert adapter.refresh(drawing, [model])["status"] == "ok"
    repaired = adapter.read_native(drawing)
    assert repaired["dangling"] == 0 and file_digest(drawing) != hashes[0]
    adapter.export(drawing, "pdf", pdf)


@pytest.mark.parametrize(("code", "upper", "lower", "decimals"), [("h6", 0.0, -0.013, 3),
                                                                   ("g6", -0.007, -0.020, 3),
                                                                   ("js6", 0.0065, -0.0065, 4)])
def test_nx_native_shaft_fit_preserves_deviation_sign_and_precision(svc, runner, code, upper, lower, decimals):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    svc.change_begin("nxshaft", target="nx2312")
    raw = shaft_fixture().model_dump()
    raw["base"]["steps"][0]["tolerance"] = code
    spec = PartSpec.model_validate(raw)
    svc.build(spec)
    drawing = Path(svc.build(DrawingSpec(model=spec.name))["file"])
    dim = next(row for row in adapter.read_native(drawing)["dimensions"] if row["name"] == "step0_dia")
    assert dim["fit"] == {"code": code, "mode": "deviations", "upper_mm": upper, "lower_mm": lower, "decimals": decimals}


@pytest.mark.parametrize("fault", ["missing-shaft-centerline", "short-shaft-centerline", "detached-shaft-centerline",
                                 "stale-shaft-dimension", "missing-shaft-diameter-symbol", "missing-native-fit",
                                 "swap-fit-sign", "cast-fit-precision"])
def test_nx_shaft_drawing_blocks_invalid_refresh_and_pdf(svc, runner, tmp_path, fault):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    svc.change_begin("nxshaft", target="nx2312")
    spec = shaft_fixture("k6") if "fit" in fault else shaft_fixture()
    svc.build(spec)
    drawing = Path(svc.build(DrawingSpec(model=spec.name))["file"])
    output = tmp_path / "shaft.pdf"
    adapter.export(drawing, "pdf", output)
    hashes = [file_digest(path) for path in (drawing, output)]

    runner.fault = fault
    assert adapter.read_native(drawing)["dangling"] > 0
    assert adapter.regenerate(drawing)["status"] == "errors"
    assert adapter.refresh(drawing)["status"] == "errors"
    with pytest.raises(CadError, match="valid associative annotations"):
        adapter.export(drawing, "pdf", output)
    assert [file_digest(path) for path in (drawing, output)] == hashes


def test_nx_shaft_drawing_requires_verified_numeric_fit_limits(svc, runner):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    svc.change_begin("nxshaft", target="nx2312")
    spec = shaft_fixture("h12")
    svc.build(spec)
    with pytest.raises(CadError, match="no verified limits") as error:
        svc.build(DrawingSpec(model=spec.name))
    assert error.value.code == CAPABILITY_UNSUPPORTED and all(call.tag != "build_drawing" for call in runner.calls)
    file = Path(svc.build(DrawingSpec(model=spec.name, fit_deviations=False))["file"])
    shaft_dim = next(row for row in adapter.read_native(file)["dimensions"] if row["name"] == "step1_dia")
    assert shaft_dim["fit"] == {"mode": "code", "code": "h12"}


def test_nx_preserves_editable_steps_with_identical_adjacent_diameters(svc, runner):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    part = shaft_fixture().model_dump()
    part["base"]["steps"][1]["diameter"] = 25
    svc.change_begin("nxshaft", target="nx2312")
    file = Path(svc.build(PartSpec.model_validate(part))["file"])
    data = adapter.read_native(file)
    assert [row["axial_bounds_mm"] for row in data["shaft_steps"]] == [[0, 20], [20, 58], [58, 82]]
    assert [row["axial_bounds_mm"] for row in data["shaft_surfaces"]] == [[0, 58], [58, 82]]


@pytest.mark.parametrize(("fault", "message"), [("shaft-wrong-surface", "cylindrical profile"),
                                               ("shaft-stale-origin", "axis location"),
                                               ("shaft-missing-control", "editable length or diameter")])
def test_nx_rejects_unverified_shaft_geometry_before_replacing_native_file(svc, runner, fault, message):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    spec = shaft_fixture()
    svc.change_begin("nxshaft", target="nx2312")
    file = Path(svc.build(spec)["file"])
    original = file_digest(file)
    runner.fault = fault
    with pytest.raises(CadError, match=message) as error:
        svc.set_parameters(spec.name, {"SeatLength": 22})
    assert error.value.code == NATIVE_ERROR and file_digest(file) == original


def test_nx_native_shaft_edit_preserves_source_if_later_steps_do_not_move(svc, runner):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    svc.change_begin("nxshaft", target="nx2312")
    source = Path(svc.build(shaft_fixture())["file"])
    original = file_digest(source)
    runner.fault = "shaft-edit-stale-origin"
    edited = adapter.apply_edits(source, [SimpleNamespace(op="set_variable", name="CADMCP_ShaftL1", value=25)])
    assert edited["regen"]["status"] == "errors" and any("axis location" in error for error in edited["regen"]["errors"])
    assert file_digest(source) == original


def test_nx_shaft_step_export_preserves_delivery_on_invalid_solid(svc, runner):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    svc.change_begin("nxshaft", target="nx2312")
    spec = shaft_fixture()
    svc.build(spec)
    output = Path(svc.export(spec.name, "step")["file"])
    previous = file_digest(output)
    runner.fault = "shaft-wrong-surface"
    with pytest.raises(CadError, match="cylindrical profile"):
        svc.export(spec.name, "step")
    assert file_digest(output) == previous


def test_nx_rejects_unsupported_shaft_geometry(svc, runner):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    part = shaft_fixture().model_dump()
    part["base"]["chamfer"] = 1
    svc.change_begin("nxshaft", target="nx2312")
    with pytest.raises(CadError, match="square shoulders") as error:
        svc.build(PartSpec.model_validate(part))
    assert error.value.code == CAPABILITY_UNSUPPORTED
    assert all(call.tag != "build_shaft" for call in runner.calls)


def test_nx_partial_hole_or_worker_timeout_preserves_the_old_native_file(svc, runner):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    spec = PartSpec.model_validate(fixture("nxreject")[0])
    svc.change_begin("nxreject", target="nx2312")
    file = Path(svc.build(spec)["file"])
    original = file_digest(file)
    runner.fault = "shallow"
    with pytest.raises(CadError) as error:
        svc.set_parameters(spec.name, {"Thickness": 12})
    assert error.value.code == NATIVE_ERROR and "full-depth" in error.value.message
    assert file_digest(file) == original
    runner.fault = "timeout"
    with pytest.raises(CadError) as error:
        adapter.read_native(file)
    assert error.value.code == CAD_TIMEOUT


def build_fixture(svc, target, *, pad_count=1):
    plate, pad, assembly = fixture("nxasm", pad_count=pad_count)
    assembly["components"].reverse()
    svc.change_begin("nxassembly", target=target)
    for raw in (plate, pad):
        svc.build(PartSpec.model_validate(raw))
    built = svc.build(AssemblySpec.model_validate(assembly))
    return plate, pad, assembly, Path(built["file"])


def verify_assembly_workflow(svc, target):
    plate, pad, assembly, work_file = build_fixture(svc, target)
    rotated = "nxasm_rotated"
    svc.build(AssemblySpec(name=rotated, part_no="ACP-03", title="旋转总装", components=[{
        "id": "fixture", "source": f"asm:{assembly['name']}",
        "place": {"to": "ASM.CS_Origin", "rotate": [0, 0, 90], "offset": [10, 5, 0]},
    }]))
    initial = svc.interference(assembly["name"])
    assert initial["method"] == "exact" and initial["count"] == 0
    svc.set_parameters(assembly["name"], {"Seat": -4})
    overlap = svc.interference(assembly["name"])
    assert overlap["method"] == "exact" and overlap["interferences"] == [{"components": ["base", "pad"]}]
    svc.set_parameters(assembly["name"], {"Seat": -6})
    assert svc.interference(assembly["name"])["count"] == 0
    assert {assembly["name"], rotated} <= set(svc.set_parameters(plate["name"], {"Thickness": 12})["rebuilt_dependents"])

    check_assemblies(svc)
    release = Path(svc.commit("A")["release"])
    manifest = json.loads((release / "change_report.json").read_text(encoding="utf-8"))["release_references"]
    assert manifest[work_file.name]["internal"] == sorted(f"{s['name']}.prt" for s in (plate, pad))
    assert manifest[f"{rotated}.prt"]["internal"] == [work_file.name]
    published = release / work_file.name
    digest = file_digest(published)
    native = svc.open_existing(str(published), native_readback=True)
    assert native["kind"] == "assembly" and native["bbox_mm"] == pytest.approx([80, 50, 18])
    assert sorted((row["type"], row["components"]) for row in native["constraints"]) == [("bond", ["base", "pad"]), ("fix", ["base"])]
    assert {Path(c["file"]) for c in native["components"]} == {release / f"{raw['name']}.prt" for raw in (plate, pad)}
    assert next(c for c in native["components"] if c["instance"] == "pad")["transform"][2][3] == pytest.approx(-6)
    assert Path(svc.export_release(str(release / f"{rotated}.prt"), "step")["file"]).read_bytes().startswith(b"ISO-10303-21;")

    adapter = svc.targets[target].adapter
    moved = release.parent.parent / "relocated"
    shutil.copytree(release, moved)
    root = adapter.read_native(moved / f"{rotated}.prt")
    assert root["references"] == [str(moved / work_file.name)]
    assert root["bbox_mm"] == pytest.approx([50, 80, 18], abs=0.01)
    assert root["components"][0]["transform"][1] == pytest.approx([1, 0, 0, 5])
    assert {Path(ref).parent for ref in adapter.read_native(moved / work_file.name)["references"]} == {moved}

    edits = [{"op": "set_variable", "name": "CADMCP_Thickness", "value": 16}]
    applied = svc.edit_existing(f"{plate['name']}.prt", edits)
    assert applied["ok"] and applied["applied"]
    assert adapter.read_native(work_file)["bbox_mm"][2] == pytest.approx(22)
    assert adapter.read_native(work_file.with_name(f"{rotated}.prt"))["bbox_mm"][2] == pytest.approx(22)
    assert file_digest(published) == digest


def verify_drawing_workflow(svc, target):
    plate, _, assembly, _ = build_fixture(svc, target, pad_count=2)
    part = svc.build(DrawingSpec(model=plate["name"], title_block={"designer": "CADMCP"}))
    layout = svc.build(DrawingSpec(model=assembly["name"]))
    assert part["rules"]["passed"] and layout["rules"]["passed"]
    part_draw, assembly_draw = Path(part["file"]), Path(layout["file"])
    resized = svc.set_parameters(plate["name"], {"Thickness": 12})
    assert {part["name"], layout["name"]} <= set(resized["rebuilt_dependents"])
    check_assemblies(svc)
    release = Path(svc.commit("A")["release"])

    def measurements(path, expected, values):
        native = svc.open_existing(str(path), native_readback=True)
        assert native["kind"] == "drawing" and native["source"] == "cad" and native["references"] == [str(expected)]
        assert native["view_count"] >= 2 and native["dangling"] == 0
        dimensions = {d["name"]: d for d in native["dimensions"]}
        for ref, nominal in values.items():
            dim = dimensions[ref]
            assert dim["associative"] and dim["nominal"] and dim["value_mm"] == pytest.approx(nominal)
        return native

    archived = {path.name: release / path.name for path in (part_draw, assembly_draw)}
    hashes = {name: file_digest(path) for name, path in archived.items()}
    part_dims = {"overall_x": 80, "overall_y": 50, "overall_z": 12, "Mount": 7,
                 "ord:top.x=15": 15, "ord:top.x=65": 65, "ord:top.y=25": 25}
    original = measurements(archived[part_draw.name], release / f"{plate['name']}.prt", part_dims)
    annotations = next(d for d in original["dimensions"] if d["name"] == "Mount")
    assert annotations["prefix"] == "2×" and annotations["suffix"] == "通"
    assert original["revision_rows"] == 1 and "版本 A" in original["notes"]
    assembly_model = f"{assembly['name']}.prt"
    original_assembly = measurements(archived[assembly_draw.name], release / assembly_model, {"overall_z": 20})
    assert {row["part_no"]: row["qty"] for row in original_assembly["parts_list"]} == {"ACP-01": "1", "ACP-02": "2"}
    assert all(row["material"] == "AL6061-T6" for row in original_assembly["parts_list"])
    found = {b["part_no"]: b for b in original_assembly["balloons"]}
    assert found.keys() == {"ACP-01", "ACP-02"}
    assert found["ACP-01"]["instance"] == "base" and found["ACP-02"]["instance"].startswith("pad")
    assert all(b["associated"] and b["item"] == next(row["item"] for row in original_assembly["parts_list"]
                                                     if row["part_no"] == code) for code, b in found.items())
    moved = release.parent / "moved-drawings"
    shutil.copytree(release, moved)
    cold = svc.targets[target].adapter.read_native(moved / assembly_draw.name)
    assert cold["references"] == [str(moved / assembly_model)] and cold["dangling"] == 0
    assert cold["parts_list"] == original_assembly["parts_list"] and cold["balloons"] == original_assembly["balloons"]
    for name, path in archived.items():
        evidence = svc.export_release(str(path), "pdf")
        assert evidence["source_sha256"] == hashes[name]
        assert Path(evidence["file"]).read_bytes().startswith(b"%PDF-")

    edit = svc.edit_existing(f"{plate['name']}.prt", [{"op": "set_variable", "name": "CADMCP_Thickness", "value": 16},
                                                   {"op": "set_variable", "name": "CADMCP_Dia_Mount", "value": 8},
                                                   {"op": "set_variable", "name": "CADMCP_HoleX_Mount_1", "value": -20}])
    assert edit["ok"] and edit["applied"]
    after = measurements(part_draw, part_draw.with_name(f"{plate['name']}.prt"),
                         {**part_dims, "overall_z": 16, "Mount": 8, "ord:top.x=15": 20})
    assert {(d["name"], d["kind"], d["view"], d["id"]) for d in after["dimensions"]} == {
        (d["name"], d["kind"], d["view"], d["id"]) for d in original["dimensions"]}
    refreshed = measurements(assembly_draw, assembly_draw.with_name(assembly_model), {"overall_z": 24})
    assert refreshed["parts_list"] == original_assembly["parts_list"] and refreshed["balloons"] == original_assembly["balloons"]
    assert {name: file_digest(path) for name, path in archived.items()} == hashes


@pytest.mark.usefixtures("signed_commits")
def test_nx_plate_and_assembly_drawings_update_and_export(svc, runner):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    verify_drawing_workflow(svc, "nx2312")


def submitted_specs(pad_count):
    plate, pad, assembly = fixture("author", pad_count=pad_count)
    shaft = acceptance_shaft_fixture("author")
    plate["parameters"].update(StockWidth=80, HolePitch=50)
    plate["base"]["profile"]["width"] = "StockWidth"
    holes = plate["features"][0]
    del holes["pattern"]
    holes["positions"] = [["-HolePitch/2", 0], ["HolePitch/2", 0]]
    models = dict(plate=plate, pad=pad, assembly=assembly, shaft=shaft)
    return {**models, "drawings": {role: {"name": f"{role}_shop", "model": model["name"], "sheet": "A3",
                                         "title_block": {"designer": "Author"}, "broken_view": False}
                                    for role, model in models.items()}}


@pytest.mark.parametrize("generated", [False, True], ids=["submitted-json", "author-evidence"])
@pytest.mark.usefixtures("signed_commits")
def test_nx_acceptance_uses_submitted_parameters_and_drawing_names(svc, runner, tmp_path, generated):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    output = tmp_path / "evidence"
    output.mkdir()
    path = tmp_path / "from-author.json"
    raw = submitted_specs(2)
    raw["plate"]["features"][0]["positions"].reverse()
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    report = {"steps": [], "native_files": []}
    if generated:
        author_output = tmp_path / "author"
        brief = (ROOT / "docs" / "COMMERCIAL_BRIEF.md").read_text(encoding="utf-8")
        text = path.read_text(encoding="utf-8")
        response = {"model": "model", "choices": [{"finish_reason": "stop", "message": {"content": text}}]}
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))) as client:
            origin = author_submission(brief, cad="nx", model="model", base_url="http://localhost/v1", output=author_output, client=client)
        assert origin["status"] == "accepted"
        submission = read_authored_submission(author_output, output, report)
    else:
        submission = read_submission(path, output, report)
    sources = anyio.run(workflow, init(svc), "nx2312", output, report, submission)
    assert report["specification"]["source"] == ("model" if generated else "submitted")
    assert report["specification"]["sha256"] == file_digest(path)
    assert (output / report["specification"]["file"]).read_bytes() == path.read_bytes()
    assert len(report["submitted_builds"]) == 8
    plate_proof = report["submitted_builds"]["plate_shop"]
    assert plate_proof["normalized_fields"]["title_block"]["designer"] == "AI"
    assert set(report["submitted_builds"]) == {row["name"] for row in report["native_files"]}
    for row in report["submitted_builds"].values():
        spec = row["saved_specification"]
        assert file_digest(output / spec["file"]) == spec["sha256"]
    assert {row["name"] for row in report["native_files"] if row["kind"] == "drawing"} == {
        "plate_shop", "pad_shop", "assembly_shop", "shaft_shop"}
    assert all(row["sheet_size_mm"] == [420, 297] for row in report["native_files"] if row["kind"] == "drawing")
    planned = report["assembly_balloon_instances"]
    assert planned == {"ACP-01": "base", "ACP-02": "pad#2"}
    assert {row["part_no"]: row["instance"] for row in report["native_readback"]["assembly_shop"]["balloons"]} == planned
    applied = next(step["args"]["spec"] for step in report["steps"] if step["tool"] == "cad_build_part")
    assert applied["parameters"]["StockWidth"] == 80 and applied["features"][0]["positions"][1][0] == "-HolePitch/2"
    assert sources["shaft_drawing"].name == "shaft_shop.prt"
    exercise_nx_native_edit(adapter, sources, output, report)
    record_step_artifacts(report, sources, output)
    assert {(row["stage"], row["role"]) for row in report["step_artifacts"]} == {
        ("release", "assembly"), ("release", "shaft"), ("native-edit", "shaft")}
    assert report["native_edit"]["verified"]

    restarted = CadService(svc.policy, [Target("nx2312", adapter)])
    reissue = anyio.run(exercise_published_reissue, init(restarted), "nx2312", output, report, sources)
    assert reissue["base_revision"] == "A" and reissue["revision"] == "B"
    assert reissue["edit"]["changes"][0]["index"] == 1
    assert sorted(Path(item["file"]).suffix for item in reissue["deliverables"]) == [".pdf", ".pdf", ".step"]
    assert reissue["native_readback"]["plate_shop"]["revision_rows"] == 2
    for name, row in reissue["released_specifications"].items():
        released_a = report["released_specifications"][name]
        assert row["previous_sha256"] == released_a["sha256"]
        assert released_a["previous_sha256"] == report["submitted_builds"][name]["saved_specification"]["sha256"]
        assert file_digest(output / row["file"]) == row["sha256"]
    verify_delivered_package(adapter, output / "revision-b", reissue)
    assert reissue["delivered_package"]["verified"]


@pytest.mark.parametrize(("override", "message"), [
    ({"role": "plate", "parameter": "HolePitch", "value": 52}, "centered at X"),
    ({"role": "plate", "parameter": "Thickness", "value": 10}, "centered 80"),
    ({"role": "assembly", "parameter": "Seat", "value": -7}, "Seat = -8"),
])
def test_wrong_work_order_is_rejected_before_native_writes(svc, runner, tmp_path, override, message):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    data = submitted_specs(2)
    data[override["role"]]["parameters"][override["parameter"]] = override["value"]
    report = {"steps": [], "native_files": []}
    with pytest.raises(ValueError, match=message):
        anyio.run(workflow, init(svc), "nx2312", tmp_path, report, CommercialSubmission.model_validate(data))
    assert [step["tool"] for step in report["steps"]] == ["cad_list_targets", "cad_get_capabilities"]
    assert [operation.tag for operation in runner.calls] == ["probe"]


def test_acceptance_submission_checks_target_variant_and_portable_names():
    one_pad = submitted_specs(1)
    submission = CommercialSubmission.model_validate(one_pad)
    submission.check_work_order(1)
    with pytest.raises(ValueError, match="2 pad occurrence"):
        submission.check_work_order(2)
    one_pad["drawings"]["plate"]["name"] = "PAD_SHOP"
    with pytest.raises(ValueError, match="distinct"):
        CommercialSubmission.model_validate(one_pad)
    one_pad["drawings"]["plate"]["name"] = "../plate"
    with pytest.raises(ValueError, match="portable CAD filename"):
        CommercialSubmission.model_validate(one_pad)


@pytest.mark.parametrize("fault", [None, "recreated-hole-dimension", "stale-shaft-fit", "stale-hole-ordinate", "replaced-ordinate"])
@pytest.mark.usefixtures("signed_commits")
def test_nx_commercial_acceptance_collects_mcp_and_native_edit_evidence(svc, runner, tmp_path, monkeypatch, fault):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    server = init(svc)
    output = tmp_path / "evidence"
    output.mkdir()
    report = {"steps": [], "native_files": []}
    sources = anyio.run(workflow, server, "nx2312", output, report)
    assert report["target"]["adapter"] == "nxopen-journal"
    assert len(report["native_files"]) == 8
    assert {path.name for path in (output / "released-native").iterdir()} == {Path(row["path"]).name for row in report["native_files"]}
    assert all(file_digest(output / row["evidence_file"]) == row["sha256"] for row in report["native_files"])
    if fault is None:
        verify_delivered_package(adapter, output, report)
        assert report["delivered_package"]["verified"]
        assert report["delivered_package"]["files"][sources["assembly_drawing"].name]["references"] == [sources["assembly"].name]
    assert Counter(Path(row["file"]).suffix for row in report["deliverables"]) == {".pdf": 4, ".step": 2}
    assert all(Path(row["file"]).parent == output and file_digest(Path(row["file"])) == row["sha256"]
               for row in report["deliverables"])
    assert [step["result"]["count"] for step in report["steps"] if step["tool"] == "cad_check_interference"] == [2, 0]
    published_shaft = report["native_readback"][sources["shaft"].stem]
    published_drawing = report["native_readback"][sources["shaft_drawing"].stem]
    assert published_shaft["bbox_mm"] == [36, 36, 84] and published_drawing["references"] == [str(sources["shaft"])]
    assert published_drawing["sections"][0]["hatched"] and published_drawing["revision_rows"] == 1
    if fault:
        read_native = adapter.read_native

        def altered_readback(path):
            result = read_native(path)
            for dim in result.get("dimensions", ()):
                if fault == "recreated-hole-dimension" and dim["kind"] == "diameter" and dim["value_mm"] == 8:
                    dim["name"] = "recreated-hole"
                if fault == "stale-shaft-fit" and dim["name"] == "bore0_dia" and dim["value_mm"] == 12:
                    dim["fit"]["upper_mm"] = 0.015
            return result

        monkeypatch.setattr(adapter, "read_native", altered_readback)
        if fault in {"stale-hole-ordinate", "replaced-ordinate"}:
            runner.fault = fault
        message = {"recreated-hole-dimension": "original drawing dimension did not survive",
                   "stale-shaft-fit": "bore fit or wall association differs",
                   "stale-hole-ordinate": "lost associative annotations",
                   "replaced-ordinate": "lost associative annotations"}[fault]
        with pytest.raises(RuntimeError, match=message):
            exercise_nx_native_edit(adapter, sources, output, report)
        assert not report["native_edit"]["verified"]
        assert all(file_digest(Path(row["path"])) == row["sha256"] for row in report["native_files"])
        return

    exercise_nx_native_edit(adapter, sources, output, report)
    evidence = report["native_edit"]
    assert evidence["verified"]
    assert [row["value_mm"] for row in evidence["assembly_height"]] == [18, 22]
    assert [row["value_mm"] for row in evidence["hole_diameter"]] == [7, 8]
    assert [row["value_mm"] for row in evidence["hole_x_ordinate"]] == [15, 20]
    assert len({row["id"] for row in evidence["hole_x_ordinate"]}) == 1
    assert [row["value_mm"] for row in evidence["shaft_length"]] == [84, 87]
    assert [row["value_mm"] for row in evidence["shaft_bore"]] == [10, 12]
    assert [row["fit"]["upper_mm"] for row in evidence["shaft_bore"]] == [0.015, 0.018]
    assert Counter(Path(row["file"]).suffix for row in evidence["shaft_deliverables"]) == {".pdf": 1, ".step": 1}
    assert all(Path(row["file"]).parent == output / "native-edit" and file_digest(Path(row["file"])) == row["sha256"]
               and file_digest(Path(row["source_file"])) == row["source_sha256"] for row in evidence["shaft_deliverables"])
    assert evidence["after"]["plate"]["file"] == str(output / "native-edit" / sources["plate"].name)
    assert all(file_digest(Path(row["path"])) == row["sha256"] for row in report["native_files"])


@pytest.mark.parametrize(("table", "balloons"), [(False, True), (True, False)])
def test_nx_parts_list_and_balloons_are_independent_drawing_options(svc, runner, table, balloons):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    _, _, assembly, _ = build_fixture(svc, "nx2312")
    built = svc.build(DrawingSpec(model=assembly["name"], bom_table=table, balloons=balloons))
    result = adapter.read_native(Path(built["file"]))
    assert bool(result["parts_list"]) is table and bool(result["balloons"]) is balloons
    assert result["dangling"] == 0


@pytest.mark.parametrize(("fault", "message"), [("fractional-qty", "parts-list values differ"),
                                                ("wrong-leader", "balloons point to different occurrences"),
                                                ("unlinked-list", "missing or detached native annotations")])
def test_nx_does_not_replace_drawing_with_unverified_bom(svc, runner, fault, message):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    _, _, assembly, _ = build_fixture(svc, "nx2312", pad_count=2)
    spec = DrawingSpec(model=assembly["name"])
    drawing = Path(svc.build(spec)["file"])
    previous = file_digest(drawing)
    runner.fault = fault
    with pytest.raises(CadError, match=message):
        svc.build(spec)
    assert file_digest(drawing) == previous


@pytest.mark.parametrize("fault", ["removed-balloon", "unlinked-list"])
def test_nx_rejects_bad_assembly_annotations_on_refresh_and_pdf(svc, runner, tmp_path, fault):
    adapter = NXAdapter("2312")
    svc.targets["nx2312"] = Target("nx2312", adapter)
    _, _, assembly, _ = build_fixture(svc, "nx2312")
    drawing = Path(svc.build(DrawingSpec(model=assembly["name"]))["file"])
    original, out = file_digest(drawing), tmp_path / "drawing.pdf"
    runner.fault = fault
    assert adapter.regenerate(drawing)["status"] == "errors"
    assert adapter.refresh(drawing)["status"] == "errors"
    assert file_digest(drawing) == original
    with pytest.raises(CadError, match="valid associative annotations"):
        adapter.export(drawing, "pdf", out)
    assert not out.exists()


@pytest.mark.usefixtures("signed_commits")
def test_nx_rejects_archiving_a_bom_that_breaks_when_reopened(svc, runner):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    _, _, assembly, _ = build_fixture(svc, "nx2312")
    svc.build(DrawingSpec(model=assembly["name"]))
    runner.fault = "cold-list"
    check_assemblies(svc)
    with pytest.raises(CadError, match="NX release drawing .* lost its drawing views or valid associative annotations"):
        svc.commit("A")
    assert not (svc.policy.release_root / "nxassembly" / "A").exists()


_RELEASE_NOTE = "Inspect machined faces after deburring"


def verify_release_drawing(svc, target, add_note, *, fault=""):
    adapter = svc.targets[target].adapter
    _, _, assembly, master = build_fixture(svc, target, pad_count=2)
    spec = DrawingSpec(model=assembly["name"], revisions=[{"rev": "DRAFT", "description": "Preliminary"}])
    built = svc.build(spec)
    assert built["rules"]["passed"]
    working = Path(built["file"])
    add_note(working)
    before = adapter.read_native(working)
    note = next(note for note in before["note_details"] if _RELEASE_NOTE in note["lines"])
    assert note["id"] and note["kind"] == ""
    assert before["revision_rows"] == 1
    pdf = adapter.export(working, "pdf", working.with_suffix(".pdf"))
    spec_file = working.with_name(f"{built['name']}.spec.json")
    hashes = {path: file_digest(path) for path in (working, master, pdf, spec_file)}
    check_assemblies(svc)
    if fault:
        with pytest.raises(CadError, match=fault):
            svc.commit("A", description="Ready for production", by="QA")
        assert not (svc.policy.release_root / "nxassembly" / "A").exists()
        assert {path: file_digest(path) for path in hashes} == hashes
        return

    check_assemblies(svc)
    committed = svc.commit("A", description="Ready for production", by="QA")
    release = Path(committed["release"])
    archive = release / committed["published_files"][built["name"]]
    after = adapter.read_native(archive)
    assert after["revision"] == "A" and after["revision_rows"] == 1
    assert after["revision_table_editable"]
    assert not any("QA" in line for line in after["notes"])  # 更改人没签过，不进图纸
    assert after["revision_table"] == [[label for label, _ in REV_COLUMNS],
                                      ["A", "首次发布", committed["revision_entry"]["date"], "张工"]]  # 批准栏是签署人
    assert note in after["note_details"]
    for field in ("dimensions", "balloons", "parts_list"):
        assert before[field] == after[field]
    assert after["references"] == [str(release / master.name)]
    assert {path: file_digest(path) for path in hashes} == hashes
    assert file_digest(archive.with_suffix(".pdf")) != hashes[pdf]
    report = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    record = report["release_references"][archive.name]
    assert record["revision_stamped"] == "A" and record["work_sha256"] == hashes[working]
    assert svc.export_release(str(archive), "pdf")["source_sha256"] == record["sha256"] == file_digest(archive)


@pytest.mark.parametrize(("legacy", "fault", "message"), [
    (False, "", ""),
    (True, "", ""),
    (False, "cold-note-loss", "lost or changed existing drawing annotations"),
    (False, "cold-revision", "native revision table contents did not persist"),
    (False, "cold-locked-revision", "native revision table contents did not persist"),
])
@pytest.mark.usefixtures("signed_commits")
def test_nx_stamps_archive_and_preserves_working_drawing(svc, runner, legacy, fault, message):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))

    def add_note(path):
        native = json.loads(path.read_text(encoding="utf-8"))
        plan = ET.fromstring(native["plan"])
        note = ET.SubElement(plan, "note", id="manual-note", origin="80 55")
        ET.SubElement(note, "line").text = _RELEASE_NOTE
        if legacy:
            plan.remove(plan.find("revision_table"))
            record = ET.SubElement(plan, "note", kind="revisions", origin="35 48")
            ET.SubElement(record, "line").text = "更改记录"
            ET.SubElement(record, "line").text = "DRAFT   Preliminary"
        native["plan"] = ET.tostring(plan, encoding="unicode")
        path.write_text(json.dumps(native), encoding="utf-8")
        runner.fault = fault

    verify_release_drawing(svc, "nx2312", add_note, fault=message)
    assert sum(request.tag == "build_drawing" for request in runner.calls) == 1
    assert sum(request.tag == "stamp_drawing" for request in runner.calls) == 1


@pytest.mark.parametrize(("fault", "message"), [("detach-dimension", "nominal associative dimension"),
                                                ("wrong-hole-quantity", "changed the native hole label")])
def test_nx_does_not_save_drawing_with_unverified_annotations(svc, runner, fault, message):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    plate, _, _, work_file = build_fixture(svc, "nx2312")
    runner.fault = fault
    with pytest.raises(CadError, match=message):
        svc.build(DrawingSpec(model=plate["name"]))
    assert not work_file.with_name(f"{plate['name']}_DRW.prt").exists()


@pytest.mark.usefixtures("signed_commits")
def test_nx_nested_assembly_references_edit_and_release(svc, runner):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    verify_assembly_workflow(svc, "nx2312")


@pytest.mark.parametrize(("fault", "message"), [("solver", "constraints did not solve"), ("wrong-pose", "references and placements")])
def test_nx_assembly_rejects_incorrect_native_state_before_publish(svc, runner, fault, message):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    _, _, spec, file = build_fixture(svc, "nx2312")
    original = file_digest(file)
    runner.fault = fault
    with pytest.raises(CadError, match=message):
        svc.set_parameters(spec["name"], {"Seat": -6})
    assert file_digest(file) == original


@pytest.mark.usefixtures("signed_commits")
def test_nx_assembly_rejects_release_linked_to_the_work_directory(svc, runner):
    svc.targets["nx2312"] = Target("nx2312", NXAdapter("2312"))
    build_fixture(svc, "nx2312")
    runner.fault = "cold-reference"
    check_assemblies(svc)
    with pytest.raises(CadError, match="release references do not match"):
        svc.commit("A")
    assert not (svc.policy.release_root / "nxassembly" / "A").exists()


@pytest.fixture
def native_nx(tmp_path):
    config = os.environ.get("CADMCP_NX_TEST_CONFIG")
    if not config:
        pytest.skip("set CADMCP_NX_TEST_CONFIG to run against a licensed Siemens NX installation")
    policy = tmp_path / "policy.yaml"
    policy.write_text("{}\n", encoding="utf-8")
    service = CadService.from_config(config, str(policy), str(tmp_path / "workspace"))
    target = next((t.id for t in service.targets.values() if t.adapter.cad == "nx"), None)
    assert target is not None, service.list_targets()
    return service, target


def test_native_nx_plate_from_spec_to_published_step(native_nx):
    verify_plate_workflow(*native_nx)


def test_native_nx_stepped_shaft_drawing_edition_and_export(native_nx):
    verify_shaft_workflow(*native_nx, fit="k6")


def test_native_nx_hollow_shaft_edition_and_export(native_nx):
    verify_hollow_shaft_workflow(*native_nx)


def test_native_nx_broken_shaft_drawing_edition_and_export(native_nx):
    verify_broken_shaft_workflow(*native_nx)


def test_native_nx_nested_assembly_from_spec_to_published_step(native_nx):
    verify_assembly_workflow(*native_nx)


def test_native_nx_drawing_from_spec_to_pdf(native_nx):
    verify_drawing_workflow(*native_nx)


def native_inspection_note_writer(adapter, tmp_path):
    journal = tmp_path / "local_inspection_note.vb"
    journal.write_text("""Option Strict On
Imports System
Imports System.IO
Imports NXOpen
Imports NXOpen.UF

Module LocalInspectionNote
    Sub Main()
        Dim active As Session = Session.GetSession()
        Dim source As String = Environment.GetEnvironmentVariable("CADMCP_TEST_NX_DRAWING")
        Dim options As LoadOptions = active.Parts.LoadOptions
        options.ComponentLoadMethod = LoadOptions.LoadMethod.SearchDirectories
        options.SetSearchDirectories(New String() {Path.GetDirectoryName(source)}, New Boolean() {False})
        options.PartLoadOption = LoadOptions.LoadOption.FullyLoad
        Dim loading As PartLoadStatus = Nothing
        Dim drawing As Part = DirectCast(active.Parts.OpenBaseDisplay(source, loading), Part)
        Using state As PartLoadStatus = loading
            If state.NumberUnloadedParts <> 0 Then Throw New IOException("Drawing did not load its model")
        End Using
        drawing.DraftingDrawingSheets.ToArray()(0).Open()
        Dim note As Tag = Tag.Null
        UFSession.GetUFSession().Drf.CreateNote(1, New String() {Environment.GetEnvironmentVariable("CADMCP_TEST_NX_NOTE")},
                                               New Double() {80.0, 55.0, 0.0}, 0, note)
        Using saving As PartSaveStatus = drawing.Save(BasePart.SaveComponents.False, BasePart.CloseAfterSave.False)
            If saving.NumberUnsavedParts <> 0 OrElse saving.NumberUnsavedObjects <> 0 Then
                Throw New IOException("Note was not saved")
            End If
        End Using
    End Sub
End Module
""", encoding="utf-8")

    def add_note(path):
        result = subprocess.run([adapter.runner, str(journal)], cwd=tmp_path, capture_output=True, timeout=adapter.timeout,
                                env={**os.environ, "CADMCP_TEST_NX_DRAWING": str(path), "CADMCP_TEST_NX_NOTE": _RELEASE_NOTE})
        assert result.returncode == 0, (result.stdout, result.stderr)

    return add_note


def test_native_nx_revision_preserves_manual_note(native_nx, tmp_path):
    svc, target = native_nx
    verify_release_drawing(svc, target, native_inspection_note_writer(svc.targets[target].adapter, tmp_path))


def test_native_nx_plate_hole_revision_preserves_manual_note(native_nx, tmp_path):
    svc, target = native_nx
    adapter = svc.targets[target].adapter
    project = "nx_plate_note"
    spec = PartSpec.model_validate(fixture(project)[0])
    svc.change_begin(project, target=target)
    svc.build(spec)
    drawing = svc.build(DrawingSpec(model=spec.name))
    native_inspection_note_writer(adapter, tmp_path)(Path(drawing["file"]))
    release = Path(svc.commit("A")["release"])
    archive = release / Path(drawing["file"]).name
    original = file_digest(archive)
    svc.change_begin(project, base_revision="A")
    path = Path(svc.get_model(drawing["name"])["file"])
    before = adapter._read(path)
    note = next(row for row in before.findall("note") if row.findtext("line") == _RELEASE_NOTE)
    result = svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=2, y=5)])
    assert result["applied"], result
    after = adapter._read(path)
    assert ET.tostring(after.find(f"note[@id='{note.attrib['id']}']")) == ET.tostring(note)
    for ref, nominal in (("ord:top.y=25", 25), ("ord:top.y=30", 30)):
        row = after.find(f"dimension[@ref='{ref}']")
        assert row is not None and row.get("associative") == "true" and float(row.attrib["value"]) == pytest.approx(nominal)
    revision_b = Path(svc.commit("B")["release"])
    issued = revision_b / archive.name
    output = Path(svc.export_release(str(issued), "pdf")["file"])
    assert output.read_bytes().startswith(b"%PDF-") and file_digest(archive) == original
