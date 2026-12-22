"""假 cadmcp_tk：本地线程起 JSON-lines TCP 服务，按 docs/CREO_TOOLKIT.md §3 的命令表校验请求。

- 未知命令 → UNKNOWN_CMD；args 含文档该命令 args 列未出现的键 → BAD_ARGS（防止 Python 端与协议漂移）。
- 与 C++ 端一致：drw.section kind=local 缺 boundary → BAD_ARGS；ordinate 缺 orient=h|v → BAD_ARGS。
- `fail` 集合中的命令一律返回 ok=false。
"""
from __future__ import annotations

import json
import math
import re
import socket
import threading
from pathlib import Path
from typing import Any

from fake_creopyson import FakeCreoClient, document_name, write_iteration

from cadmcp.detailing import SHEETS
from cadmcp.ir.assembly_resolve import invert_rigid, matmul

DOC = Path(__file__).resolve().parent.parent / "docs" / "CREO_TOOLKIT.md"
COMMON = {"asm": {"asm"}, "model": {"model", "feature"}, "feat": {"model", "feature"}, "datum": {"model", "feature"},
          "drw": {"drawing"}, "ping": set()}


def doc_schema() -> dict[str, set[str]]:
    text = DOC.read_text(encoding="utf-8").split("## 3. 命令", 1)[1].split("\n## 4", 1)[0]
    out: dict[str, set[str]] = {}
    for line in text.splitlines():
        m = re.match(r"\|\s*`([a-z]+(?:\.\w+)?)`\s*\|(.*)\|\s*$", line)
        if m:
            out[m.group(1)] = set(re.findall(r"`([A-Za-z_]\w*)`", m.group(2).split("→")[0]))
    return out


class FakeToolkit:
    def __init__(self):
        self.drawing_projections = {}
        self.schema = doc_schema()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail: set[str] = set()
        self.interference: list[dict[str, Any]] = []  # asm.interference 返回的干涉对
        self.model_types: dict[str, str] = {}
        self.assembly_occurrences: dict[str, list[dict[str, Any]]] = {}
        self.assembly_datums: dict[str, dict[str, dict[str, Any]]] = {}
        self.part_datums: dict[str, dict[str, dict[str, Any]]] = {}
        self.notes: dict[str, list[dict[str, Any]]] = {}
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.tolerances: dict[tuple[str, str, int], dict[str, Any]] = {}
        self.datum_tags: dict[tuple[str, str, int], str] = {}
        self.surface_finishes: dict[tuple[str, str, int], dict[str, Any]] = {}
        self.hole_table_geometry = {}
        self.modified: set[str] = set()
        self.feature_dimensions: dict[str, dict[str, dict[str, Any]]] = {}
        self.plate_features: dict[str, dict[str, Any]] = {}
        self.shaft_sections = {}
        self.shaft_views = {}
        self.shaft_dimensions = {}
        self.ordinate_members: dict[int, tuple[str, str, str]] = {}
        self.deleted_ordinates: set[int] = set()
        self.plate_pitches: dict[str, dict[int, dict[str, Any]]] = {}
        self.creo: FakeCreoClient | None = None  # optional shared session for rebuild tests
        self.skip_save = False
        self._next_id = 100
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self) -> None:
        self.srv.close()

    def cmds(self) -> list[str]:
        return [c for c, _ in self.calls]

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn: socket.socket) -> None:
        buf = b""
        with conn:
            while True:
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf:
                    line, _, buf = buf.partition(b"\n")
                    req = json.loads(line)
                    conn.sendall(json.dumps(self._handle(req), ensure_ascii=False).encode("utf-8") + b"\n")

    def _err(self, rid, code, msg):
        return {"id": rid, "ok": False, "code": code, "error": msg}

    def _handle(self, req: dict[str, Any]) -> dict[str, Any]:
        rid, cmd, args = req["id"], req["cmd"], req.get("args") or {}
        self.calls.append((cmd, args))
        if cmd not in self.schema:
            return self._err(rid, "UNKNOWN_CMD", cmd)
        allowed = self.schema[cmd] | COMMON.get(cmd.split(".")[0], set())
        extra = set(args) - allowed
        if extra:
            return self._err(rid, "BAD_ARGS", f"{cmd}: 文档未定义的参数 {sorted(extra)}")
        if cmd in self.fail:
            return self._err(rid, "PRO_TK_GENERAL_ERROR", f"{cmd} failed")
        if self.creo is not None and cmd in ("asm.new", "model.new_part"):
            ext = "asm" if cmd == "asm.new" else "prt"
            name = f"{args['name'].lower()}.{ext}"
            if name in self.creo.resident:
                return self._err(rid, "PRO_TK_E_FOUND", f"{name} already exists in session")
            if cmd == "model.new_part" and args["name"] in self.model_types:
                self.creo.parameters.pop(name, None)
                self.creo.dimensions.pop(name, None)
                self.creo.relations.pop(name, None)
            self.creo.resident[name] = (self.creo.cwd or Path.cwd()) / name
        if cmd == "drw.section" and args.get("kind") == "local" and len(args.get("boundary") or []) < 3:
            return self._err(rid, "BAD_ARGS", "local 需要 boundary")
        if cmd == "drw.dim" and args.get("kind") == "ordinate" and args.get("orient") not in ("h", "v"):
            return self._err(rid, "BAD_ARGS", "ordinate 须给 orient=h|v")
        return {"id": rid, "ok": True, "result": self._result(cmd, args)}

    @staticmethod
    def _carry_assembly_placements(rows, affected, delta):
        for row in rows:
            follows = any(item["type"] == 6 and len(path) == 1 and path[0] in affected
                          for item in row["constraints"] if (path := item.get("target_path")))
            if row["id"] in affected or follows:
                row["transform"] = matmul(delta, row["transform"])
                affected.add(row["id"])

    def _result(self, cmd: str, a: dict[str, Any]) -> dict[str, Any]:
        if "drawing" in a:
            a = {**a, "drawing": document_name(a["drawing"]).removesuffix(".drw")}
        if cmd == "ping":
            return {"creo": "10.0.0.0", "toolkit": "fake"}
        if cmd == "asm.new":
            self.model_types[a["name"]] = "asm"
            self.assembly_occurrences[a["name"].casefold()] = []
            self.assembly_datums[a["name"].casefold()] = {}
            return {"name": a["name"]}
        if cmd == "asm.offset_csys":
            asm = a["asm"].casefold()
            datums = self.assembly_datums[asm]
            datum = datums.get(a["name"])
            if "id" not in a:
                if datum is not None:
                    return {"id": None}
                self._next_id += 1
                datums[a["name"]] = {"id": self._next_id, "geometry_id": self._next_id + 10000, "frame": a["frame"]}
                return {"id": self._next_id}
            if datum is None or datum["id"] != a["id"]:
                return {"id": None}
            delta = matmul(a["frame"], invert_rigid(datum["frame"]))
            datum["frame"] = a["frame"]
            rows = self.assembly_occurrences[asm]
            attached = {row["id"] for row in rows if any(item.get("target_feature_id") == datum["id"] for item in row["constraints"])}
            self._carry_assembly_placements(rows, attached, delta)
            return {"id": datum["id"]}
        if cmd == "asm.add_component":
            if self.creo is not None:
                name = f"{a['asm'].lower()}.asm"
                self.creo.dependencies.setdefault(name, set()).add(document_name(Path(a["file"]).name).casefold())
            self._next_id += 1
            rows = self.assembly_occurrences[a["asm"].casefold()]
            constraint = {"type": 13, "attributes": 0}
            if csys := a.get("csys"):
                target = next((row for row in rows if row["instance"] == csys["target"]), None)
                if target is not None or csys["target"] is None:
                    constraint = {"type": 6, "attributes": 0, "target_path": [target["id"]] if target else [], "target_datum": 90}
                    if target is None and (datum := self.assembly_datums[a["asm"].casefold()].get(csys["target_ref"])):
                        constraint.update(target_feature_id=datum["id"], target_datum=datum["geometry_id"])
            rows.append({"id": self._next_id, "instance": a["name"], "model": Path(document_name(Path(a["file"]).name)).stem,
                         "transform": a["transform"], "constraints": [constraint]})
            return {"id": self._next_id, "placement": "csys" if constraint["type"] == 6 else "fixed"}
        if cmd == "asm.move_fixed":
            rows = self.assembly_occurrences[a["asm"].casefold()]
            moved = next((row for row in rows if row["id"] == a["id"] and row["constraints"] == [{"type": 13, "attributes": 0}]), None)
            if moved is None:
                return {"id": None}
            delta = matmul(a["transform"], invert_rigid(moved["transform"]))
            self._carry_assembly_placements(rows, {moved["id"]}, delta)
            return {"id": moved["id"]}
        if cmd == "asm.occurrences":
            rows = self.assembly_occurrences[a["asm"].casefold()]
            occurrences = []
            # Export ProMatrix rows in Creo axes, like the real Toolkit command.
            axes, signs = (0, 2, 1), (1, 1, -1)
            for row in rows:
                ir = row["transform"]
                matrix = [[ir[axes[j]][axes[i]] * signs[i] * signs[j] for j in range(3)] + [0.] for i in range(3)]
                matrix.append([ir[axis][3] * sign for axis, sign in zip(axes, signs, strict=True)] + [1.])
                occurrence = {**row, "transform": matrix}
                if not a.get("include_constraints"):
                    occurrence.pop("constraints")
                elif not a.get("include_coordinate_targets"):
                    occurrence["constraints"] = [{k: v for k, v in item.items() if k not in {"target_path", "target_datum", "target_feature_id"}}
                                                 for item in row["constraints"]]
                occurrences.append(occurrence)
            features = [{"id": row["id"], "name": row["instance"], "type": 1, "status": 1} for row in rows]
            features += [{"id": row["id"], "name": name, "type": 2, "status": 1}
                         for name, row in self.assembly_datums[a["asm"].casefold()].items()]
            return {"occurrences": occurrences, "features": features}
        if cmd == "asm.interference":
            return {"pairs": list(self.interference)}
        if cmd == "model.new_part":
            self.model_types[a["name"]] = "prt"
            self.feature_dimensions[a["name"].casefold()] = {}
            self.plate_features[a["name"].casefold()] = {}
            self.part_datums[a["name"].casefold()] = {}
            self.shaft_sections.pop(a["name"].casefold(), None)
            return {"name": a["name"]}
        if cmd == "model.param_set" and self.creo is not None:
            model = f"{a['name'].lower()}.{self.model_types.get(a['name'], 'prt')}"
            self.creo.parameters.setdefault(model, {})[a["param"]] = {
                "name": a["param"], "value": a["value"], "type": a["type"].upper()}
        if cmd == "model.regenerate":
            if self.creo is not None:
                self.creo.file_regenerate(file_=f"{a['name'].casefold()}.prt")
            return {"status": "ok", "failed": []}
        if cmd == "model.shaft_geometry":
            return self._shaft_geometry(a["name"])
        if cmd == "model.plate_holes":
            return self._plate_geometry(a["name"], a["features"])
        if cmd == "model.shaft_section":
            self.shaft_sections[a["name"].casefold()] = a["section"]
            return {"section": a["section"]}
        if cmd == "model.save":
            path = Path(a.get("dir") or ".") / f"{a['name'].lower()}.{self.model_types.get(a['name'], 'prt')}"
            if not self.skip_save and a.get("dir"):
                written = write_iteration(path)
                if self.creo is not None:
                    self.creo.resident[path.name] = written
            return {"path": str(path)}
        if cmd == "model.feature_status":
            return {"features": [{"name": x.get("feature"), "id": i, "type": c, "status": "active"}
                                 for i, (c, x) in enumerate(self.calls) if c.startswith(("feat.", "datum."))]}
        if cmd == "model.modified":
            return {"modified": a["name"].casefold() in self.modified}
        if cmd in {"datum.csys", "datum.csys_readback"}:
            model = document_name(a["model"]).casefold()
            if model.endswith(".asm"):
                return self.assembly_datums[model.removesuffix(".asm")].get(a["feature"], {})
            datums = self.part_datums[model.removesuffix(".prt")]
            existing = datums.get(a["feature"])
            if cmd == "datum.csys_readback":
                return existing or {}
            if "id" in a and (existing is None or a["id"] != existing["id"]):
                return {"id": None}
            if existing is None:
                self._next_id += 1
                existing = datums[a["feature"]] = {"id": self._next_id, "geometry_id": self._next_id + 10000}
            x, y, origin = (a[key] for key in ("x_dir", "y_dir", "origin"))
            z = [x[(i + 1) % 3] * y[(i + 2) % 3] - x[(i + 2) % 3] * y[(i + 1) % 3] for i in range(3)]
            existing["frame"] = [list(row) for row in zip(x, y, z, origin, strict=True)] + [[0, 0, 0, 1]]
            return {"id": existing["id"]}
        if cmd == "feat.cosmetic_thread":  # 每个孔一个螺纹特征；假服务按 1 个
            self._next_id += 1
            return {"id": self._next_id, "features": [self._next_id]}
        if cmd.startswith(("feat.", "datum.")):
            self._next_id += 1
            result = {"id": self._next_id}
            if a.get("report_dimension"):
                symbol = f"d{self._next_id}"
                result["dimension"] = symbol
                if self.creo is not None:
                    file = a["model"].lower() + ".prt"
                    scale = 25.4 if self.creo.length_unit == "inch" else 1
                    self.creo.dimensions.setdefault(file, {})[symbol] = a.get("depth", a.get("offset")) / scale
            if a.get("report_diameters"):
                result["diameters"] = []
                diameters = ([a["diameter"]] * len(a["points"]) if cmd == "feat.hole" else
                             [2 * row["r"] for row in a["entities"] if row["type"] == "circle"])
                for diameter in diameters:
                    self._next_id += 1
                    symbol = f"d{self._next_id}"
                    result["diameters"].append(symbol)
                    if self.creo is not None:
                        file = a["model"].lower() + ".prt"
                        scale = 25.4 if self.creo.length_unit == "inch" else 1
                        self.creo.dimensions.setdefault(file, {})[symbol] = diameter / scale
            if datums := a.get("position_datums"):
                result["positions"] = []
                for x, y, _ in a["points"]:
                    dimensions = []
                    for value, lower in zip((x, y), (datums["x"][0], datums["y"][1])):
                        self._next_id += 1
                        symbol = f"d{self._next_id}"
                        dimensions.append(symbol)
                        if self.creo is not None:
                            file = a["model"].lower() + ".prt"
                            scale = 25.4 if self.creo.length_unit == "inch" else 1
                            self.creo.dimensions.setdefault(file, {})[symbol] = (value - lower) / scale
                    result["positions"].append(dimensions)
            if a.get("report_dimension") or a.get("report_diameters"):
                self.feature_dimensions[a["model"].casefold()][a["feature"]] = result
            if cmd == "feat.hole" or (cmd == "feat.extrude" and a["feature"] == "Base"):
                self.plate_features[a["model"].casefold()][a["feature"]] = (a, result)
            return result
        if cmd == "drw.table":
            self._next_id += 1
            header = [col["title"] for col in a["columns"]]
            rows = [*reversed(a["rows"]), header] if a.get("header_bottom") else [header, *a["rows"]]
            self.tables.setdefault(a["drawing"].casefold(), []).append({"id": self._next_id, "rows": rows,
                                                                       "displayed_rows": rows, "note_ids": []})
            if header == ["孔号", "X", "Y", "规格"]:
                x, y = a["origin"]
                box = [x, y, x + sum(col["width"] for col in a["columns"]), y + len(rows) * a["row_height"]]
                ids = list(range(self._next_id + 1, self._next_id + 1 + 4 * len(rows)))
                self.hole_table_geometry[self._next_id] = box, ids
                self._next_id = ids[-1]
                return {"id": ids[0] - 1, "rows": len(rows), "cols": len(header)}
            return {"id": self._next_id, "rows": len(rows), "cols": len(header)}
        if cmd == "drw.delete_table":
            tables = self.tables[a["drawing"].casefold()]
            selected = next(table for table in tables if table["id"] == a["id"])
            tables.remove(selected)
            return {"id": a["id"]}
        if cmd == "drw.datum":
            self._next_id += 1
            self.datum_tags[a["drawing"].casefold(), a["view"], self._next_id] = a["label"]
            return {"id": self._next_id, "label": a["label"], "attached": True, "shown": True}
        if cmd == "drw.gtol":
            self._next_id += 1
            reading = {"id": self._next_id, "type": a["type"], "value_mm": a["value"], "diameter": a["diameter"],
                       "datums": a["datums"], "attached": a["at"] is not None, "shown": True}
            self.tolerances[a["drawing"].casefold(), a["view"], self._next_id] = reading
            return reading
        if cmd == "drw.gtol_readback":
            return self.tolerances[a["drawing"].casefold(), a["view"], a["id"]]
        if cmd == "drw.surface_finish":
            self._next_id += 1
            reading = {"id": self._next_id, "roughness_text": str(a["ra"]), "attached": a["at"] is not None, "shown": True}
            self.surface_finishes[a["drawing"].casefold(), a["view"], self._next_id] = reading
            return reading
        if cmd == "drw.readback":
            n = lambda c: sum(1 for k, _ in self.calls if k == c)  # noqa: E731
            return {"dims": n("drw.dim"), "notes": n("drw.note"), "symbols": n("drw.datum") + n("drw.gtol")
                    + n("drw.surface_finish"), "views": self.creo.drawing_list_views(drawing=a["drawing"].casefold() + ".drw") if self.creo else [],
                    "tables": self.tables.get(a["drawing"].casefold(), [])}
        if cmd == "drw.sheet_sizes":
            paper = self.creo.drawing_paper.get(a["drawing"].casefold() + ".drw", SHEETS["A3"])
            return {"sheet_sizes_mm": [paper]}
        if cmd == "drw.projection":
            drawing = a["drawing"].casefold().removesuffix(".drw")
            if "projection" in a:
                assert a["projection"] in ("first_angle", "third_angle")
                self.drawing_projections[drawing] = a["projection"]
            return {"projection": self.drawing_projections.get(drawing, "third_angle")}
        if cmd == "drw.regenerate":
            return {"sheet_count": 1}
        if cmd == "drw.shaft_view":
            drawing = a["drawing"].casefold()
            model = a["model"].casefold().removesuffix(".prt")
            assert self.shaft_sections[model] == a["section"]
            self.shaft_views[drawing] = {"name": a["section"], "view": a["view"], "count": 1, "full": True, "planar": True,
                                         "view_normal": True, "axis_right": True, "cut_bodies": 1, "hatched_bodies": 1}
            self.shaft_dimensions[drawing] = []
            self.notes[drawing] = []
            self.creo.views.append(a["view"])
            return {"view": a["view"]}
        if cmd == "drw.dim" and "shaft_rims" in a:
            drawing = a["drawing"].casefold()
            bindings = [self._bind_rim(drawing, rim) for rim in a["shaft_rims"]]
            self._next_id += 1
            self.shaft_dimensions[drawing].append({**a, "rim_refs": bindings, "id": self._next_id})
            return {"id": self._next_id}
        if cmd == "drw.dim" and a["kind"] == "ordinate":
            if "base_from" in a:
                assert self.ordinate_members[a["base_from"]][2] == a["view"]
            self._next_id += 1
            return {"id": self._next_id}
        if cmd == "drw.dim" and "pitch" in a:
            self._next_id += 1
            drawing = a["drawing"].casefold()
            model, = self.creo.dependencies[drawing + ".drw"]
            group_key = "CADMCP_PLATE_GROUP_" + a["symbol"].removeprefix("CADMCP_PITCH_")
            group, _, _ = json.loads(self.creo.parameters[model][group_key]["value"])
            centers = self._plate_centers(model, group)
            axis = int(a["orient"] == "v")
            indices = sorted(range(len(centers)), key=lambda i: centers[i][axis])
            self.plate_pitches.setdefault(drawing, {})[self._next_id] = {**a, "id": self._next_id, "group": group,
                                                                         "axis": axis, "ends": [indices[0], indices[-1]]}
            return {"id": self._next_id}
        if cmd == "drw.dim":
            self._next_id += 1
            return {"id": self._next_id}
        if cmd == "drw.delete_plate_pitch":
            pitch = self.plate_pitches[a["drawing"].casefold()].pop(a["id"])
            assert pitch["view"] == a["view"]
            return {"id": a["id"]}
        if cmd == "drw.delete_ordinate":
            assert self.ordinate_members[a["id"]][2] == a["view"]
            self.deleted_ordinates.add(a["id"])
            return {"id": a["id"]}
        if cmd == "drw.note":
            self._next_id += 1
            drawing = a["drawing"].casefold()
            row = {**a, "id": self._next_id}
            if "shaft_rim" in a:
                row["rim_ref"] = self._bind_rim(drawing, a["shaft_rim"])
            if a.get("plate_table_mark") and "leader_to" in a:
                row["hole_ref"] = self._pick_plate_hole(drawing, a["view"], a["leader_to"])
            self.notes.setdefault(drawing, []).append(row)
            return {"id": self._next_id}
        if cmd == "drw.plate_hole_table":
            drawing = a["drawing"].casefold()
            table = next(row for row in self.tables[drawing] if row["id"] == a["id"])
            for edit in a["cells"]:
                cells = table["rows"][edit["row"] - 1]
                assert cells[0] == edit["tag"] and edit["column"] in (2, 3)
                assert cells[edit["column"] - 1] == edit["before"]
                cells[edit["column"] - 1] = edit["after"]
            notes = []
            for item in a["notes"]:
                note = next(row for row in self.notes[drawing] if row["id"] == item["id"])
                if "at" in item:
                    note["at"] = item["at"]
                leaders = []
                if "hole_ref" in note:
                    model, group, index = note["hole_ref"]
                    face = self._plate_geometry(model, [group])["groups"][group]["cylinders"][index * 2]
                    leaders.append({"center_mm": face["origin_mm"][:2], "diameter_mm": face["diameter_mm"],
                                    "view": note["view"]})
                notes.append({"id": note["id"], "text": note["text"], "at_mm": note["at"], "leaders": leaders})
            box, cell_ids = self.hole_table_geometry[table["id"]]
            return {**table, "notes": notes, "box_mm": box, "cell_ids": cell_ids}
        if cmd == "drw.update_note":
            note = next(row for row in self.notes[a["drawing"].casefold()] if row["id"] == a["id"])
            note["text"] = a["text"]
            return {"id": note["id"]}
        if cmd == "drw.annotations":
            drawing = a["drawing"].casefold()
            rows, axial = [], []
            for note in self.notes.get(drawing, ()):
                symbolic = note["text"]
                text, diameters, rims = symbolic, [], []
                match = re.search(r"&(CADMCP_\w+):att_mdl", symbolic)
                if self.creo is not None and match:
                    model, = self.creo.dependencies[drawing + ".drw"]
                    parameter = self.creo.parameters.get(model, {}).get(match[1])
                    if parameter:
                        text = symbolic.replace(match[0], f"{parameter['value']:g}")
                    scale = 25.4 if self.creo.length_unit == "inch" else 1
                    for line in self.creo.relations.get(model, ()):
                        symbol, _, rhs = line.partition(" = ")
                        if rhs.startswith(match[1] + "["):
                            diameters.append(self.creo.dimensions[model][symbol] * scale)
                    if "rim_ref" in note:
                        z, diameter = self._measure_rim(drawing, note["rim_ref"])
                        rims.append({"diameter_mm": diameter, "axial_mm": z, "view": note["view"]})
                rows.append({"id": note["id"], "text": text, "symbolic_text": symbolic,
                             "circular_leader_diameters_mm": diameters[:1], "circular_leaders": rims})
            for dim in self.shaft_dimensions.get(drawing, ()):
                at = [self._measure_rim(drawing, ref)[0] for ref in dim["rim_refs"]]
                axial.append({"id": dim["id"], "drawing_owned": True, "name": dim["symbol"], "view": dim["view"], "kind": "linear",
                              "value_mm": abs(at[1] - at[0]), "nominal": True, "associative": True})
            axial.extend(self._plate_ordinates(drawing))
            for pitch in self.plate_pitches.get(drawing, {}).values():
                model, = self.creo.dependencies[drawing + ".drw"]
                centers = self._plate_centers(model, pitch["group"])
                ends = [centers[index] for index in pitch["ends"]]
                axis = pitch["axis"]
                axial.append({"id": pitch["id"], "name": pitch["symbol"], "kind": "linear", "view": pitch["view"],
                              "value_mm": abs(ends[0][axis] - ends[1][axis]), "pitch_ends_mm": ends, **pitch["pitch"],
                              "nominal": True, "associative": True, "drawing_owned": True})
            out = {"note_details": rows, "note_texts": [row["text"] for row in rows], "dimensions": axial, "drawing_units": "mm"}
            if a.get("section_view"):
                out["shaft_section"] = self.shaft_views[drawing].copy()
            return out
        if cmd == "drw.annotation_references":
            items = []
            for (drawing, view, native_id), label in self.datum_tags.items():
                if drawing == a["drawing"].casefold():
                    items.append({"kind": "datum", "sheet": 1, "id": native_id, "owner": drawing, "view_id": 0,
                                  "references": 1, "dangling": False, "content": {"label": label},
                                  "targets": [f"{view}:datum-edge:{native_id}"]})
            for (drawing, view, native_id), frame in self.tolerances.items():
                if drawing != a["drawing"].casefold() or not frame["shown"]:
                    continue
                targets = [f"{view}:edge:{native_id}"] if frame["attached"] else []
                content = {field: frame[field] for field in ("type", "value_mm", "diameter", "datums")}
                items.append({"kind": "gtol", "sheet": 1, "id": native_id, "references": len(targets),
                              "dangling": False, "targets": targets, "content": content, "tolerance": content.copy()})
            for (drawing, view, native_id), finish in self.surface_finishes.items():
                if drawing != a["drawing"].casefold() or not finish["shown"]:
                    continue
                targets = [f"{view}:roughness-edge:{native_id}"] if finish["attached"] else []
                items.append({"kind": "surface_finish", "sheet": 1, "id": native_id, "references": len(targets),
                              "dangling": False, "targets": targets, "content": {"roughness_text": finish["roughness_text"]}})
            return {"items": items}
        return {}

    def _shaft_surfaces(self, drawing):
        model, = self.creo.dependencies[drawing + ".drw"]
        return self._shaft_geometry(model.removesuffix(".prt"))["cylinders"]

    def _bind_rim(self, drawing, rim):
        z, diameter = rim
        for index, surface in enumerate(self._shaft_surfaces(drawing)):
            if math.isclose(surface["diameter_mm"], diameter, abs_tol=1e-6):
                for end, value in enumerate(surface["span_mm"]):
                    if math.isclose(value, z, abs_tol=1e-6):
                        return index, end
        raise ValueError(f"Unknown shaft rim {rim}")

    def _measure_rim(self, drawing, ref):
        index, end = ref
        surface = self._shaft_surfaces(drawing)[index]
        return surface["span_mm"][end], surface["diameter_mm"]

    def _plate_centers(self, model, group):
        rows = self._plate_geometry(model.removesuffix(".prt"), [group])["groups"][group]["cylinders"]
        return [row["origin_mm"][:2] for row in rows[::2]]

    def _pick_plate_hole(self, drawing, view, point):
        creo = self.creo
        file, = creo.dependencies[drawing + ".drw"]
        model = file.removesuffix(".prt")
        groups = [json.loads(param["value"])[0] for key, param in creo.parameters[file].items()
                  if key.startswith("CADMCP_PLATE_GROUP_")]
        native = self._plate_geometry(model, groups)["groups"]
        loc = creo.drawing_get_view_loc(view=view, drawing=drawing + ".drw")
        scale = creo.drawing_get_view_scale(view=view, drawing=drawing + ".drw")
        mm = 25.4 if creo.length_unit == "inch" else 1
        bbox = creo.boxes[file]
        cx = (bbox["xmin"] + bbox["xmax"]) * mm / 2
        cy = -(bbox["zmin"] + bbox["zmax"]) * mm / 2
        direction = -1 if view == "V_BOTTOM" else 1
        candidates = []
        for group in groups:
            for index, face in enumerate(native[group]["cylinders"][::2]):
                x, y = face["origin_mm"][:2]
                center = loc["x"] + (x - cx) * scale * direction, loc["y"] + (y - cy) * scale
                candidates.append((abs(math.dist(center, point) - face["diameter_mm"] * scale / 2),
                                   (model, group, index)))
        distance, selected = min(candidates)
        assert distance < 0.05
        return selected

    def _plate_ordinates(self, drawing):
        if self.creo is None:
            return []
        creo = self.creo
        params = creo.parameters.get(drawing + ".drw", {})
        ords = {key: json.loads(row["value"]) for key, row in params.items() if key.startswith("CADMCP_PLATE_ORD_")}
        if not ords:
            return []
        file, = creo.dependencies[drawing + ".drw"]
        groups = {driver.removeprefix("CADMCP_DIA_"): name for name, driver, _ in
                  (json.loads(row["value"]) for key, row in creo.parameters[file].items() if key.startswith("CADMCP_PLATE_GROUP_"))}
        model = self._plate_geometry(file.removesuffix(".prt"), groups.values())["groups"]
        scale = 25.4 if creo.length_unit == "inch" else 1
        box = creo.boxes[file]
        mins = {"x": box["xmin"] * scale, "-x": -box["xmax"] * scale,
                "y": -box["zmax"] * scale, "-y": box["zmin"] * scale}
        dimensions = []
        for key, (axis, control, view) in ords.items():
            native_id, member = map(int, key.removeprefix("CADMCP_PLATE_ORD_").split("_"))
            if member != 1 or native_id in self.deleted_ordinates:
                continue  # The original annotation remains attached to one selected circle.
            axis, control, view = self.ordinate_members.setdefault(native_id, (axis, control, view))
            stem, index = control.split("_", 2)[2].rsplit("_", 1)
            face = model[groups[stem]]["cylinders"][2 * (int(index) - 1)]
            value = face["origin_mm"]["xy".index(axis[-1])]
            projected = -value if axis.startswith("-") else value
            dimensions.append({"id": native_id, "name": f"ad{native_id}", "kind": "ordinate", "view": view,
                               "value_mm": projected - mins[axis], "drawing_owned": True, "nominal": True, "associative": True})
        return dimensions

    def _plate_geometry(self, name, groups):
        features = self.plate_features[name.casefold()]
        base, controls = features["Base"]
        creo = self.creo
        assert creo is not None
        file = name.casefold() + ".prt"
        scale = 25.4 if creo.length_unit == "inch" else 1
        dims = creo.dimensions[file]
        thickness = dims[controls["dimension"]] * scale if "dimension" in controls else base["depth"]
        points = [point for row in base["entities"] for point in (row["p1"], row["p2"])]
        xmin, ymin = map(min, zip(*points))
        xmax, ymax = map(max, zip(*points))
        creo.boxes[file] = {"xmin": xmin / scale, "xmax": xmax / scale, "ymin": 0., "ymax": thickness / scale,
                            "zmin": -ymax / scale, "zmax": -ymin / scale}
        result = {}
        area = (xmax - xmin) * (ymax - ymin)
        for name in groups:
            cut, controls = features[name]
            cylinders = []
            for index, ((x, y, _), symbol) in enumerate(zip(cut["points"], controls["diameters"], strict=True)):
                if controls.get("positions"):
                    sx, sy = controls["positions"][index]
                    x, y = xmin + dims[sx] * scale, ymin + dims[sy] * scale
                diameter = dims[symbol] * scale
                for _ in range(2):
                    cylinders.append({"axis": [0, 0, 1], "origin_mm": [x, y, 0], "diameter_mm": diameter, "internal": True,
                                      "span_mm": [0, thickness], "area_mm2": math.pi * diameter * thickness / 2})
                area -= math.pi * (diameter / 2)**2
            result[name] = {"id": controls["id"], "dimensions": controls["diameters"], "cylinders": cylinders}
        creo.volumes[file] = area * thickness / scale**3
        return {"groups": result}

    def _shaft_geometry(self, name):
        if self.creo is None:
            return {}
        features = self.feature_dimensions[name.casefold()]
        file = f"{name.casefold()}.prt"
        scale = 25.4 if self.creo.length_unit == "inch" else 1
        dims = self.creo.dimensions[file]
        cylinders = []

        def cylinder(diameter, start, end, internal=False):
            return {"axis": [0, 0, 1], "origin_mm": [0, 0, start], "diameter_mm": diameter * scale,
                    "span_mm": [start * scale, end * scale], "internal": internal}

        for feature, symbols in features.items():
            if "dimension" in symbols and "diameters" in symbols:
                start = 0 if feature == "Base" else dims[features["CADMCP_SHAFT_START_" + feature.removeprefix("ShaftStep")]["dimension"]]
                cylinders.append(cylinder(dims[symbols["diameters"][0]], start, start + dims[symbols["dimension"]]))
        end = max(row["span_mm"][1] for row in cylinders)
        radius = max(row["diameter_mm"] for row in cylinders) / (2 * scale)
        self.creo.boxes[file] = {"xmin": -radius, "xmax": radius, "ymin": 0, "ymax": end / scale,
                                 "zmin": -radius, "zmax": radius}
        for symbols in features.values():
            if "diameters" in symbols and "dimension" not in symbols:
                cylinders.append(cylinder(dims[symbols["diameters"][0]], 0, end / scale, internal=True))
        volume = math.pi / 4 * sum(row["diameter_mm"] ** 2 * (row["span_mm"][1] - row["span_mm"][0])
                                  * (-1 if row["internal"] else 1) for row in cylinders)
        self.creo.volumes[file] = volume / scale ** 3
        end_datum = dims[features["MP_End1"]["dimension"]] * scale
        return {"cylinders": cylinders, "end_datum": {"normal": [0, 0, 1], "origin_mm": [0, 0, end_datum]}}
