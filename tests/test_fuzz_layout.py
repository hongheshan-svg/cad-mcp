"""随机规格回归（fuzz 发现的排布冲突）：剖切符号字母与引线/尺寸文字、轴测图区不放文字、坐标尺寸数字摊开。"""
import json

import pytest

from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.render_svg import render

SPECS = [
    '{"name": "F10", "part_no": "F-10", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 200}, "thickness": 8}, "features": [{"feature": "hole", "name": "H0", "type": "tapped", "size": "M8", "positions": [[-25, 0], [25, 0]], "depth": 8}, {"feature": "hole", "name": "H1", "type": "counterbore", "size": "M4", "positions": [[-9, -23]]}]}',
    '{"name": "F90", "part_no": "F-90", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 120}, "thickness": 30}, "features": [{"feature": "hole", "name": "H0", "type": "clearance", "size": "M10", "positions": [[-25, -35], [-25, 35], [25, -35], [25, 35]]}, {"feature": "hole", "name": "H1", "type": "counterbore", "size": "M4", "positions": [[13, 16]]}, {"feature": "hole", "name": "H2", "type": "tapped", "size": "M6", "positions": [[2, -4]], "depth": "through"}, {"feature": "hole", "name": "H3", "type": "simple", "size": 8, "positions": [[-25, 0], [25, 0]], "tolerance": "H7"}]}',
    '{"name": "F134", "part_no": "F-134", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 300, "height": 60}, "thickness": 10}, "features": [{"feature": "hole", "name": "H0", "type": "countersink", "size": "M6", "positions": [[-135, 0], [135, 0]]}, {"feature": "hole", "name": "H1", "type": "countersink", "size": "M4", "positions": [[56, 12]]}, {"feature": "hole", "name": "H2", "type": "tapped", "size": "M8", "positions": [[-101, 2]], "depth": "through"}, {"feature": "pocket", "name": "P", "face": "top", "depth": 5, "profile": {"shape": "rect", "width": 75, "height": 15, "center": [0, 0], "corner_radius": 3}}]}',
    '{"name": "F217", "part_no": "F-217", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 80, "height": 200}, "thickness": 15}, "features": [{"feature": "hole", "name": "H0", "type": "clearance", "size": "M10", "positions": [[-5, -70]]}, {"feature": "hole", "name": "H1", "type": "countersink", "size": "M4", "positions": [[7, 64]]}, {"feature": "hole", "name": "H2", "type": "simple", "size": 10, "positions": [[-20, 0], [20, 0]], "tolerance": "H7"}]}',
    '{"name": "F101", "part_no": "F-101", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 60, "height": 80}, "thickness": 30}, "features": [{"feature": "hole", "name": "H0", "type": "countersink", "size": "M6", "positions": [[-15, -25], [-15, 25], [15, -25], [15, 25]]}, {"feature": "pocket", "name": "P", "face": "top", "depth": 15, "profile": {"shape": "rect", "width": 15, "height": 20, "center": [0, 0]}}]}',
    '{"name": "F149", "part_no": "F-149", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 200}, "thickness": 30}, "features": [{"feature": "hole", "name": "H0", "type": "counterbore", "size": "M4", "positions": [[-25, -75], [-25, 75], [25, -75], [25, 75]]}, {"feature": "hole", "name": "H1", "type": "simple", "size": 12, "positions": [[0, 56]]}]}',
    '{"name": "F234", "part_no": "F-234", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 150, "height": 200}, "thickness": 8}, "features": [{"feature": "hole", "name": "H0", "type": "countersink", "size": "M4", "positions": [[14, 12]]}, {"feature": "hole", "name": "H1", "type": "tapped", "size": "M4", "positions": [[-6, 11]], "depth": 8}, {"feature": "hole", "name": "H2", "type": "counterbore", "size": "M4", "positions": [[-38, 0], [38, 0]]}]}',
    '{"name": "F261", "part_no": "F-261", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 60, "height": 120}, "thickness": 8}, "features": [{"feature": "hole", "name": "H0", "type": "clearance", "size": "M5", "positions": [[-8, -35]]}, {"feature": "hole", "name": "H1", "type": "simple", "size": 5, "positions": [[-15, 0], [15, 0]]}, {"feature": "hole", "name": "H2", "type": "simple", "size": 10, "positions": [[-15, -45], [-15, 45], [15, -45], [15, 45]], "tolerance": "H7"}, {"feature": "pocket", "name": "P", "face": "top", "depth": 4, "profile": {"shape": "rect", "width": 15, "height": 30, "center": [0, 0], "corner_radius": 3}}]}',
    '{"name": "F278", "part_no": "F-278", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 80}, "thickness": 8}, "features": [{"feature": "hole", "name": "H0", "type": "counterbore", "size": "M8", "positions": [[-30, 0], [30, 0]]}, {"feature": "hole", "name": "H1", "type": "counterbore", "size": "M5", "positions": [[-30, -20], [-30, 20], [30, -20], [30, 20]]}, {"feature": "pocket", "name": "P", "face": "top", "depth": 4, "profile": {"shape": "rect", "width": 25, "height": 20, "center": [0, 0]}}]}',
    '{"name": "F118", "part_no": "F-118", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 300, "height": 40}, "thickness": 10}, "features": [{"feature": "hole", "name": "H0", "type": "tapped", "size": "M10", "positions": [[103, -1]], "depth": "through"}, {"feature": "hole", "name": "H1", "type": "tapped", "size": "M5", "positions": [[-140, -10], [-140, 10], [140, -10], [140, 10]], "depth": 10}, {"feature": "hole", "name": "H2", "type": "tapped", "size": "M10", "positions": [[-105, -1]], "depth": "through"}, {"feature": "hole", "name": "H3", "type": "clearance", "size": "M10", "positions": [[-65, 5]]}]}',
    '{"name": "S28", "part_no": "S-28", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 50, "diameter": 30, "tolerance": "js6"}, {"length": 25, "diameter": 40}, {"length": 25, "diameter": 35, "tolerance": "h7"}, {"length": 60, "diameter": 32}], "center_holes": {"type": "B"}, "cross_holes": [{"step": 3, "diameter": 6}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 18}]}',
    '{"name": "S52", "part_no": "S-52", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 80, "diameter": 20, "tolerance": "h7"}, {"length": 25, "diameter": 30}, {"length": 30, "diameter": 35}, {"length": 30, "diameter": 30}, {"length": 80, "diameter": 27, "tolerance": "h7"}]}, "features": [{"feature": "thread", "name": "T0", "step": 0, "size": "M20"}, {"feature": "keyway", "name": "K1", "step": 1, "length": 18}]}',
    '{"name": "S57", "part_no": "S-57", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 60, "diameter": 52}, {"length": 25, "diameter": 60}, {"length": 50, "diameter": 52}, {"length": 60, "diameter": 47}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 18}, {"feature": "keyway", "name": "K3", "step": 3, "length": 45}]}',
    '{"name": "SM9", "part_no": "SM-9", "title": "测试钣金", "material": "SPCC", "category": "sheet_metal", "base": {"type": "sheet_metal", "profile": {"shape": "rect", "width": 200, "height": 200}, "thickness": 1.5, "flanges": [{"edge": "right", "length": 20}, {"edge": "back", "length": 10}, {"edge": "left", "length": 40}, {"edge": "front", "length": 40}]}, "features": [{"feature": "hole", "name": "H", "type": "simple", "size": 6, "positions": [[-50, -50], [-50, 50], [50, -50], [50, 50]]}]}',
    '{"name": "SM25", "part_no": "SM-25", "title": "测试钣金", "material": "SPCC", "category": "sheet_metal", "base": {"type": "sheet_metal", "profile": {"shape": "rect", "width": 200, "height": 40}, "thickness": 2, "flanges": [{"edge": "left", "length": 40}, {"edge": "right", "length": 10}]}, "features": [{"feature": "hole", "name": "H", "type": "clearance", "size": "M5", "positions": [[-90, 0], [90, 0]]}]}',
    '{"name": "SM144", "part_no": "SM-144", "title": "测试钣金", "material": "SPCC", "category": "sheet_metal", "base": {"type": "sheet_metal", "profile": {"shape": "rect", "width": 100, "height": 60}, "thickness": 1.5, "flanges": [{"edge": "back", "length": 20}, {"edge": "left", "length": 40}, {"edge": "front", "length": 30}, {"edge": "right", "length": 20}]}, "features": []}',
    '{"name": "WF0", "part_no": "WF-0", "title": "测试焊接架", "material": "Q235", "category": "weldment", "base": {"type": "weldment", "members": [{"name": "P1", "section": "SHS40x3", "start": [-480.0, -80.0, 6], "end": [-480.0, -80.0, 494]}, {"name": "P2", "section": "SHS40x3", "start": [480.0, -80.0, 6], "end": [480.0, -80.0, 494]}, {"name": "P3", "section": "SHS40x3", "start": [480.0, 80.0, 6], "end": [480.0, 80.0, 494]}, {"name": "P4", "section": "SHS40x3", "start": [-480.0, 80.0, 6], "end": [-480.0, 80.0, 494]}, {"name": "BXFT", "section": "SHS40x3", "start": [-460.0, -80.0, 474.0], "end": [460.0, -80.0, 474.0]}, {"name": "BXBT", "section": "SHS40x3", "start": [-460.0, 80.0, 474.0], "end": [460.0, 80.0, 474.0]}, {"name": "BYLT", "section": "SHS40x3", "start": [-480.0, -60.0, 474.0], "end": [-480.0, 60.0, 474.0]}, {"name": "BYRT", "section": "SHS40x3", "start": [480.0, -60.0, 474.0], "end": [480.0, 60.0, 474.0]}], "plates": [{"name": "FOOT1", "size": [80, 80], "thickness": 6, "center": [-480.0, -80.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 11, "positions": [[-28.0, -28.0]]}]}, {"name": "FOOT2", "size": [80, 80], "thickness": 6, "center": [480.0, -80.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 14, "positions": [[28.0, -28.0]]}]}, {"name": "FOOT3", "size": [80, 80], "thickness": 6, "center": [480.0, 80.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 11, "positions": [[28.0, 28.0]]}]}, {"name": "FOOT4", "size": [80, 80], "thickness": 6, "center": [-480.0, 80.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 14, "positions": [[-28.0, 28.0]]}]}, {"name": "TOP", "size": [1000, 200], "thickness": 6, "center": [0, 0, 497.0], "machined": false, "holes": [{"name": "M", "type": "tapped", "size": "M6", "positions": [[-440, -60], [-440, 60], [440, -60], [440, 60]]}]}], "end_caps": false}}',
    '{"name": "WF2", "part_no": "WF-2", "title": "测试焊接架", "material": "Q235", "category": "weldment", "base": {"type": "weldment", "members": [{"name": "P1", "section": "SHS60x4", "start": [-370.0, -120.0, 0], "end": [-370.0, -120.0, 500]}, {"name": "P2", "section": "SHS60x4", "start": [370.0, -120.0, 0], "end": [370.0, -120.0, 500]}, {"name": "P3", "section": "SHS60x4", "start": [370.0, 120.0, 0], "end": [370.0, 120.0, 500]}, {"name": "P4", "section": "SHS60x4", "start": [-370.0, 120.0, 0], "end": [-370.0, 120.0, 500]}, {"name": "BXFT", "section": "SHS60x4", "start": [-340.0, -120.0, 470.0], "end": [340.0, -120.0, 470.0]}, {"name": "BXBT", "section": "SHS60x4", "start": [-340.0, 120.0, 470.0], "end": [340.0, 120.0, 470.0]}, {"name": "BYLT", "section": "SHS60x4", "start": [-370.0, -90.0, 470.0], "end": [-370.0, 90.0, 470.0]}, {"name": "BYRT", "section": "SHS60x4", "start": [370.0, -90.0, 470.0], "end": [370.0, 90.0, 470.0]}], "plates": [], "end_caps": false}}',
    '{"name": "WF4", "part_no": "WF-4", "title": "测试焊接架", "material": "Q235", "category": "weldment", "base": {"type": "weldment", "members": [{"name": "P1", "section": "SHS60x4", "start": [-170.0, -270.0, 8], "end": [-170.0, -270.0, 800]}, {"name": "P2", "section": "SHS60x4", "start": [170.0, -270.0, 8], "end": [170.0, -270.0, 800]}, {"name": "P3", "section": "SHS60x4", "start": [170.0, 270.0, 8], "end": [170.0, 270.0, 800]}, {"name": "P4", "section": "SHS60x4", "start": [-170.0, 270.0, 8], "end": [-170.0, 270.0, 800]}, {"name": "BXFT", "section": "SHS60x4", "start": [-140.0, -270.0, 770.0], "end": [140.0, -270.0, 770.0]}, {"name": "BXBT", "section": "SHS60x4", "start": [-140.0, 270.0, 770.0], "end": [140.0, 270.0, 770.0]}, {"name": "BYLT", "section": "SHS60x4", "start": [-170.0, -240.0, 770.0], "end": [-170.0, 240.0, 770.0]}, {"name": "BYRT", "section": "SHS60x4", "start": [170.0, -240.0, 770.0], "end": [170.0, 240.0, 770.0]}], "plates": [{"name": "FOOT1", "size": [120, 120], "thickness": 8, "center": [-170.0, -270.0, 4.0], "holes": [{"name": "H", "type": "simple", "size": 11, "positions": [[-48.0, -48.0]]}]}, {"name": "FOOT2", "size": [120, 120], "thickness": 8, "center": [170.0, -270.0, 4.0], "holes": [{"name": "H", "type": "simple", "size": 14, "positions": [[48.0, -48.0]]}]}, {"name": "FOOT3", "size": [120, 120], "thickness": 8, "center": [170.0, 270.0, 4.0], "holes": [{"name": "H", "type": "simple", "size": 18, "positions": [[48.0, 48.0]]}]}, {"name": "FOOT4", "size": [120, 120], "thickness": 8, "center": [-170.0, 270.0, 4.0], "holes": [{"name": "H", "type": "simple", "size": 18, "positions": [[-48.0, 48.0]]}]}], "end_caps": true}}',
    '{"name": "S18", "part_no": "S-18", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 15, "diameter": 22}, {"length": 30, "diameter": 25, "tolerance": "h7"}, {"length": 30, "diameter": 30}, {"length": 80, "diameter": 40}, {"length": 30, "diameter": 30}, {"length": 20, "diameter": 25, "tolerance": "k6"}], "cross_holes": [{"step": 5, "diameter": 8}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 22}, {"feature": "keyway", "name": "K2", "step": 2, "length": 22}]}',
    '{"name": "S46", "part_no": "S-46", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 20, "diameter": 30, "tolerance": "js6"}, {"length": 25, "diameter": 40}, {"length": 80, "diameter": 35, "tolerance": "f7"}, {"length": 10, "diameter": 27, "tolerance": "js6"}], "cross_holes": [{"step": 2, "diameter": 8}]}, "features": [{"feature": "groove", "name": "G0", "type": "undercut", "step": 0}, {"feature": "groove", "name": "G3", "type": "undercut", "step": 3}]}',
    '{"name": "S15", "part_no": "S-15", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 30, "diameter": 45}, {"length": 60, "diameter": 50, "tolerance": "k6"}, {"length": 50, "diameter": 55}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 22}, {"feature": "keyway", "name": "K2", "step": 2, "length": 36}]}',
    '{"name": "S19", "part_no": "S-19", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 25, "diameter": 32, "tolerance": "h7"}, {"length": 50, "diameter": 37}, {"length": 10, "diameter": 42}, {"length": 10, "diameter": 52, "tolerance": "f7"}, {"length": 50, "diameter": 60, "tolerance": "k6"}], "center_holes": {"type": "B"}, "cross_holes": [{"step": 2, "diameter": 8}]}, "features": []}',
    '{"name": "S55", "part_no": "S-55", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 50, "diameter": 42, "tolerance": "m6"}, {"length": 15, "diameter": 45, "tolerance": "k6"}, {"length": 80, "diameter": 55}, {"length": 15, "diameter": 60}]}, "features": [{"feature": "groove", "name": "G0", "type": "undercut", "step": 0}, {"feature": "groove", "name": "G1", "type": "circlip", "step": 1}, {"feature": "groove", "name": "G2", "type": "circlip", "step": 2}, {"feature": "groove", "name": "G3", "type": "undercut", "step": 3}]}',
    '{"name": "S58", "part_no": "S-58", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 25, "diameter": 40, "tolerance": "js6"}, {"length": 25, "diameter": 45}, {"length": 30, "diameter": 35, "tolerance": "m6"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 18}, {"feature": "keyway", "name": "K1", "step": 1, "length": 18}, {"feature": "keyway", "name": "K2", "step": 2, "length": 22}]}',
    '{"name": "S53", "part_no": "S-53", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 10, "diameter": 27, "tolerance": "k6"}, {"length": 20, "diameter": 32, "tolerance": "h7"}, {"length": 10, "diameter": 37, "tolerance": "h7"}, {"length": 10, "diameter": 47}, {"length": 10, "diameter": 50, "tolerance": "m6"}], "center_holes": {"type": "B"}, "cross_holes": [{"step": 0, "diameter": 4}]}, "features": [{"feature": "groove", "name": "G1", "type": "grinding", "step": 1}, {"feature": "groove", "name": "G3", "type": "grinding", "step": 3}]}',
    '{"name": "S109", "part_no": "S-109", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 20, "diameter": 17}, {"length": 40, "diameter": 27}, {"length": 20, "diameter": 30}, {"length": 20, "diameter": 35}, {"length": 25, "diameter": 27, "tolerance": "k6"}], "cross_holes": [{"step": 2, "diameter": 4}]}, "features": [{"feature": "groove", "name": "G2", "type": "grinding", "step": 2}, {"feature": "groove", "name": "G3", "type": "undercut", "step": 3}]}',
    '{"name": "S125", "part_no": "S-125", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 80, "diameter": 49}, {"length": 40, "diameter": 52, "tolerance": "m6"}, {"length": 15, "diameter": 57}, {"length": 15, "diameter": 60}]}, "features": [{"feature": "groove", "name": "G2", "type": "undercut", "step": 2}, {"feature": "groove", "name": "G3", "type": "grinding", "step": 3}]}',
    '{"name": "S36", "part_no": "S-36", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 15, "diameter": 22}, {"length": 40, "diameter": 27}, {"length": 10, "diameter": 35}, {"length": 20, "diameter": 40}, {"length": 15, "diameter": 50, "tolerance": "js6"}, {"length": 50, "diameter": 45}]}, "features": [{"feature": "groove", "name": "G0", "type": "grinding", "step": 0}, {"feature": "groove", "name": "G4", "type": "grinding", "step": 4}, {"feature": "keyway", "name": "K5", "step": 5, "length": 36}]}',
    '{"name": "S131", "part_no": "S-131", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 40, "diameter": 52}, {"length": 50, "diameter": 60}, {"length": 40, "diameter": 55}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 28}, {"feature": "keyway", "name": "K2", "step": 2, "length": 28}]}',
    '{"name": "WF1", "part_no": "WF-1", "title": "测试焊接架", "material": "Q235", "category": "weldment", "base": {"type": "weldment", "members": [{"name": "P1", "section": "SHS60x4", "start": [-120.0, -70.0, 6], "end": [-120.0, -70.0, 294]}, {"name": "P2", "section": "SHS60x4", "start": [120.0, -70.0, 6], "end": [120.0, -70.0, 294]}, {"name": "P3", "section": "SHS60x4", "start": [120.0, 70.0, 6], "end": [120.0, 70.0, 294]}, {"name": "P4", "section": "SHS60x4", "start": [-120.0, 70.0, 6], "end": [-120.0, 70.0, 294]}, {"name": "BXFT", "section": "SHS60x4", "start": [-90.0, -70.0, 264.0], "end": [90.0, -70.0, 264.0]}, {"name": "BXBT", "section": "SHS60x4", "start": [-90.0, 70.0, 264.0], "end": [90.0, 70.0, 264.0]}, {"name": "BYLT", "section": "SHS60x4", "start": [-120.0, -40.0, 264.0], "end": [-120.0, 40.0, 264.0]}, {"name": "BYRT", "section": "SHS60x4", "start": [120.0, -40.0, 264.0], "end": [120.0, 40.0, 264.0]}], "plates": [{"name": "FOOT1", "size": [100, 100], "thickness": 6, "center": [-120.0, -70.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 18, "positions": [[-38.0, -38.0]]}]}, {"name": "FOOT2", "size": [100, 100], "thickness": 6, "center": [120.0, -70.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 11, "positions": [[38.0, -38.0]]}]}, {"name": "FOOT3", "size": [100, 100], "thickness": 6, "center": [120.0, 70.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 14, "positions": [[38.0, 38.0]]}]}, {"name": "FOOT4", "size": [100, 100], "thickness": 6, "center": [-120.0, 70.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 14, "positions": [[-38.0, 38.0]]}]}, {"name": "TOP", "size": [300, 200], "thickness": 6, "center": [0, 0, 297.0], "machined": false, "holes": [{"name": "M", "type": "tapped", "size": "M10", "positions": [[-110, -60], [-110, 60], [110, -60], [110, 60]]}]}], "end_caps": true}}',
    '{"name": "WF9", "part_no": "WF-9", "title": "测试焊接架", "material": "Q235", "category": "weldment", "base": {"type": "weldment", "members": [{"name": "P1", "section": "SHS60x4", "start": [-370.0, -270.0, 6], "end": [-370.0, -270.0, 794]}, {"name": "P2", "section": "SHS60x4", "start": [370.0, -270.0, 6], "end": [370.0, -270.0, 794]}, {"name": "P3", "section": "SHS60x4", "start": [370.0, 270.0, 6], "end": [370.0, 270.0, 794]}, {"name": "P4", "section": "SHS60x4", "start": [-370.0, 270.0, 6], "end": [-370.0, 270.0, 794]}, {"name": "BXFT", "section": "SHS60x4", "start": [-340.0, -270.0, 764.0], "end": [340.0, -270.0, 764.0]}, {"name": "BXBT", "section": "SHS60x4", "start": [-340.0, 270.0, 764.0], "end": [340.0, 270.0, 764.0]}, {"name": "BYLT", "section": "SHS60x4", "start": [-370.0, -240.0, 764.0], "end": [-370.0, 240.0, 764.0]}, {"name": "BYRT", "section": "SHS60x4", "start": [370.0, -240.0, 764.0], "end": [370.0, 240.0, 764.0]}, {"name": "BXFL", "section": "SHS60x4", "start": [-340.0, -270.0, 86], "end": [340.0, -270.0, 86]}, {"name": "BXBL", "section": "SHS60x4", "start": [-340.0, 270.0, 86], "end": [340.0, 270.0, 86]}, {"name": "BYLL", "section": "SHS60x4", "start": [-370.0, -240.0, 86], "end": [-370.0, 240.0, 86]}, {"name": "BYRL", "section": "SHS60x4", "start": [370.0, -240.0, 86], "end": [370.0, 240.0, 86]}], "plates": [{"name": "FOOT1", "size": [120, 120], "thickness": 6, "center": [-370.0, -270.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 11, "positions": [[-48.0, -48.0]]}]}, {"name": "FOOT2", "size": [120, 120], "thickness": 6, "center": [370.0, -270.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 11, "positions": [[48.0, -48.0]]}]}, {"name": "FOOT3", "size": [120, 120], "thickness": 6, "center": [370.0, 270.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 14, "positions": [[48.0, 48.0]]}]}, {"name": "FOOT4", "size": [120, 120], "thickness": 6, "center": [-370.0, 270.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 18, "positions": [[-48.0, 48.0]]}]}, {"name": "TOP", "size": [800, 600], "thickness": 6, "center": [0, 0, 797.0], "machined": true, "holes": [{"name": "M", "type": "tapped", "size": "M6", "positions": [[-360, -260], [-360, 260], [360, -260], [360, 260]]}]}], "end_caps": false}}',
    '{"name": "S22", "part_no": "S-22", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 20, "diameter": 42, "tolerance": "m6"}, {"length": 50, "diameter": 47}, {"length": 80, "diameter": 55, "tolerance": "m6"}, {"length": 80, "diameter": 60}, {"length": 10, "diameter": 55}, {"length": 25, "diameter": 45, "tolerance": "k6"}], "cross_holes": [{"step": 0, "diameter": 4}]}, "features": [{"feature": "groove", "name": "G0", "type": "undercut", "step": 0}, {"feature": "groove", "name": "G4", "type": "circlip", "step": 4}]}',
    '{"name": "S148", "part_no": "S-148", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 20, "diameter": 50, "tolerance": "f7"}, {"length": 40, "diameter": 60}, {"length": 25, "diameter": 55, "tolerance": "h7"}, {"length": 50, "diameter": 45}], "center_holes": {"type": "B"}, "cross_holes": [{"step": 1, "diameter": 8}]}, "features": [{"feature": "groove", "name": "G0", "type": "circlip", "step": 0}, {"feature": "keyway", "name": "K2", "step": 2, "length": 18}]}',
    '{"name": "S99", "part_no": "S-99", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 50, "diameter": 40}, {"length": 20, "diameter": 50, "tolerance": "m6"}, {"length": 15, "diameter": 60, "tolerance": "k6"}, {"length": 20, "diameter": 55}, {"length": 60, "diameter": 45}, {"length": 50, "diameter": 40}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 36}, {"feature": "groove", "name": "G1", "type": "grinding", "step": 1}, {"feature": "groove", "name": "G2", "type": "grinding", "step": 2}, {"feature": "groove", "name": "G3", "type": "undercut", "step": 3}, {"feature": "keyway", "name": "K4", "step": 4, "length": 45}, {"feature": "groove", "name": "G5", "type": "circlip", "step": 5}]}',
    '{"name": "S102", "part_no": "S-102", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 30, "diameter": 27, "tolerance": "m6"}, {"length": 25, "diameter": 30, "tolerance": "k6"}, {"length": 15, "diameter": 35}], "cross_holes": [{"step": 1, "diameter": 6}]}, "features": [{"feature": "groove", "name": "G0", "type": "undercut", "step": 0}]}',
    '{"name": "S104", "part_no": "S-104", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 20, "diameter": 45}, {"length": 50, "diameter": 50}, {"length": 50, "diameter": 45}, {"length": 30, "diameter": 37}], "center_holes": {"type": "B"}}, "features": [{"feature": "groove", "name": "G0", "type": "undercut", "step": 0}, {"feature": "keyway", "name": "K1", "step": 1, "length": 36}, {"feature": "keyway", "name": "K3", "step": 3, "length": 22}]}',
    '{"name": "S98", "part_no": "S-98", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 80, "diameter": 25, "tolerance": "m6"}, {"length": 25, "diameter": 30}, {"length": 25, "diameter": 25}, {"length": 10, "diameter": 15}, {"length": 15, "diameter": 12, "tolerance": "k6"}, {"length": 50, "diameter": 12, "tolerance": "k6"}], "center_holes": {"type": "B"}}, "features": [{"feature": "groove", "name": "G0", "type": "grinding", "step": 0}, {"feature": "groove", "name": "G4", "type": "circlip", "step": 4}]}',
    '{"name": "S140", "part_no": "S-140", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 30, "diameter": 55, "tolerance": "f7"}, {"length": 25, "diameter": 60, "tolerance": "m6"}], "center_holes": {"type": "B"}}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 22}, {"feature": "keyway", "name": "K1", "step": 1, "length": 18}]}',
    '{"name": "S102", "part_no": "S-102", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 25, "diameter": 55, "tolerance": "h7"}, {"length": 80, "diameter": 50}, {"length": 25, "diameter": 47, "tolerance": "f7"}], "center_holes": {"type": "B"}}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 18}]}',
    '{"name": "S50", "part_no": "S-50", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 80, "diameter": 27}, {"length": 60, "diameter": 32}, {"length": 20, "diameter": 35}, {"length": 30, "diameter": 40, "tolerance": "m6"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 56}, {"feature": "keyway", "name": "K1", "step": 1, "length": 45}, {"feature": "keyway", "name": "K3", "step": 3, "length": 22}]}',
    '{"name": "S105", "part_no": "S-105", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 15, "diameter": 42, "tolerance": "m6"}, {"length": 40, "diameter": 50, "tolerance": "f7"}, {"length": 15, "diameter": 42}, {"length": 25, "diameter": 37, "tolerance": "m6"}, {"length": 15, "diameter": 29, "tolerance": "js6"}], "cross_holes": [{"step": 4, "diameter": 4}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 28}, {"feature": "groove", "name": "G2", "type": "grinding", "step": 2}, {"feature": "keyway", "name": "K3", "step": 3, "length": 18}]}',
    '{"name": "S32", "part_no": "S-32", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 80, "diameter": 42, "tolerance": "js6"}, {"length": 25, "diameter": 47, "tolerance": "h7"}, {"length": 25, "diameter": 55}, {"length": 30, "diameter": 52}, {"length": 30, "diameter": 47, "tolerance": "m6"}], "cross_holes": [{"step": 0, "diameter": 5}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 18}, {"feature": "keyway", "name": "K2", "step": 2, "length": 18}]}',
    '{"name": "S78", "part_no": "S-78", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 15, "diameter": 35}, {"length": 30, "diameter": 40, "tolerance": "js6"}, {"length": 30, "diameter": 35}, {"length": 80, "diameter": 25, "tolerance": "h7"}]}, "features": [{"feature": "groove", "name": "G0", "type": "grinding", "step": 0}, {"feature": "keyway", "name": "K1", "step": 1, "length": 22}]}',
    '{"name": "S58", "part_no": "S-58", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 50, "diameter": 45, "tolerance": "f7"}, {"length": 30, "diameter": 40, "tolerance": "k6"}], "center_holes": {"type": "B"}}, "features": [{"feature": "groove", "name": "G1", "type": "circlip", "step": 1}]}',
    '{"name": "S93", "part_no": "S-93", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 10, "diameter": 12, "tolerance": "h7"}, {"length": 25, "diameter": 14}, {"length": 50, "diameter": 22}, {"length": 50, "diameter": 30, "tolerance": "f7"}, {"length": 20, "diameter": 40}], "cross_holes": [{"step": 3, "diameter": 8}]}, "features": [{"feature": "groove", "name": "G0", "type": "grinding", "step": 0}, {"feature": "groove", "name": "G1", "type": "undercut", "step": 1}, {"feature": "groove", "name": "G2", "type": "circlip", "step": 2}, {"feature": "groove", "name": "G3", "type": "circlip", "step": 3}, {"feature": "groove", "name": "G4", "type": "circlip", "step": 4}]}',
    '{"name": "SM7", "part_no": "SM-7", "title": "测试钣金", "material": "SPCC", "category": "sheet_metal", "base": {"type": "sheet_metal", "profile": {"shape": "rect", "width": 60, "height": 40}, "thickness": 2, "flanges": [{"edge": "front", "length": 40}, {"edge": "right", "length": 30}, {"edge": "back", "length": 20}]}, "features": []}',
    '{"name": "SM25", "part_no": "SM-25", "title": "测试钣金", "material": "SPCC", "category": "sheet_metal", "base": {"type": "sheet_metal", "profile": {"shape": "rect", "width": 60, "height": 200}, "thickness": 3, "flanges": [{"edge": "back", "length": 10}, {"edge": "right", "length": 20}]}, "features": [{"feature": "hole", "name": "H", "type": "simple", "size": 6, "positions": [[-15, 0], [15, 0]]}]}',
    '{"name": "SM57", "part_no": "SM-57", "title": "测试钣金", "material": "SPCC", "category": "sheet_metal", "base": {"type": "sheet_metal", "profile": {"shape": "rect", "width": 80, "height": 200}, "thickness": 3, "flanges": [{"edge": "back", "length": 10}, {"edge": "left", "length": 40}, {"edge": "front", "length": 15}, {"edge": "right", "length": 30}]}, "features": [{"feature": "hole", "name": "H", "type": "clearance", "size": "M5", "positions": [[0, 0]]}]}',
    '{"name": "S94", "part_no": "S-94", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 10, "diameter": 42}, {"length": 25, "diameter": 45, "tolerance": "f7"}, {"length": 50, "diameter": 35}, {"length": 40, "diameter": 30}]}, "features": [{"feature": "groove", "name": "G0", "type": "grinding", "step": 0}, {"feature": "keyway", "name": "K1", "step": 1, "length": 18}, {"feature": "keyway", "name": "K3", "step": 3, "length": 28}]}',
    '{"name": "S143", "part_no": "S-143", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 15, "diameter": 32, "tolerance": "k6"}, {"length": 50, "diameter": 40}, {"length": 30, "diameter": 32, "tolerance": "m6"}, {"length": 50, "diameter": 22, "tolerance": "js6"}]}, "features": [{"feature": "keyway", "name": "K2", "step": 2, "length": 22}, {"feature": "keyway", "name": "K3", "step": 3, "length": 36}]}',
    '{"name": "S19", "part_no": "S-19", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 80, "diameter": 60}, {"length": 60, "diameter": 50, "tolerance": "h7"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 56}, {"feature": "keyway", "name": "K1", "step": 1, "length": 45}]}',
    '{"name": "S44", "part_no": "S-44", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 15, "diameter": 30}, {"length": 80, "diameter": 20}, {"length": 50, "diameter": 15, "tolerance": "h7"}, {"length": 20, "diameter": 12, "tolerance": "js6"}, {"length": 60, "diameter": 12, "tolerance": "f7"}, {"length": 30, "diameter": 12, "tolerance": "h7"}], "cross_holes": [{"step": 0, "diameter": 8}]}, "features": [{"feature": "groove", "name": "G3", "type": "circlip", "step": 3}]}',
    '{"name": "S17", "part_no": "S-17", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 10, "diameter": 27}, {"length": 10, "diameter": 30, "tolerance": "m6"}]}, "features": []}',
    '{"name": "S100", "part_no": "S-100", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 15, "diameter": 25}, {"length": 15, "diameter": 30, "tolerance": "h7"}]}, "features": [{"feature": "groove", "name": "G0", "type": "circlip", "step": 0}]}',
    '{"name": "F62", "part_no": "F-62", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 200, "height": 120}, "thickness": 30}, "features": [{"feature": "hole", "name": "H0", "type": "tapped", "size": "M4", "positions": [[-27, 25]], "depth": "through"}, {"feature": "hole", "name": "H1", "type": "tapped", "size": "M8", "positions": [[-70, 0], [70, 0]], "depth": "through"}, {"feature": "hole", "name": "H2", "type": "tapped", "size": "M6", "positions": [[-39, 9]], "depth": 12}]}',
    '{"name": "F102", "part_no": "F-102", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 200}, "thickness": 10}, "features": [{"feature": "hole", "name": "H0", "type": "countersink", "size": "M4", "positions": [[-11, 38]]}, {"feature": "hole", "name": "H1", "type": "clearance", "size": "M5", "positions": [[-25, -75], [-25, 75], [25, -75], [25, 75]]}, {"feature": "hole", "name": "H2", "type": "countersink", "size": "M4", "positions": [[15, -52]]}]}',
    '{"name": "S30", "part_no": "S-30", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 20, "diameter": 37}, {"length": 60, "diameter": 42}, {"length": 15, "diameter": 47, "tolerance": "js6"}, {"length": 25, "diameter": 52, "tolerance": "m6"}, {"length": 15, "diameter": 60, "tolerance": "js6"}], "cross_holes": [{"step": 4, "diameter": 5}]}, "features": [{"feature": "keyway", "name": "K3", "step": 3, "length": 18}]}',
    '{"name": "T", "part_no": "T", "title": "凸台板", "material": "Q235", "surface_treatment": "发黑", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 80}, "thickness": 10}, "features": [{"feature": "boss", "name": "B", "face": "top", "height": 15, "profile": {"shape": "circle", "diameter": 30, "center": [0, 0]}}, {"feature": "hole", "name": "T1", "type": "tapped", "size": "M8", "depth": 14, "positions": [[0, 0]]}, {"feature": "hole", "name": "C", "type": "clearance", "size": "M6", "at": 10, "positions": [[-35, 25], [35, 25], [-35, -25], [35, -25]]}]}',
    '{"name": "T", "part_no": "T", "title": "凸台板", "material": "Q235", "surface_treatment": "发黑", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 160, "height": 128}, "thickness": 10}, "features": [{"feature": "boss", "name": "B", "face": "top", "height": 15, "profile": {"shape": "circle", "diameter": 30, "center": [0, 0]}}, {"feature": "hole", "name": "T1", "type": "tapped", "size": "M8", "depth": 14, "positions": [[0, 0]]}, {"feature": "hole", "name": "C", "type": "clearance", "size": "M6", "at": 10, "positions": [[-35, 25], [35, 25], [-35, -25], [35, -25]]}]}',
    '{"name": "R", "part_no": "R", "title": "凸台板", "material": "Q235", "surface_treatment": "发黑", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 200, "height": 120}, "thickness": 15}, "features": [{"feature": "hole", "name": "H0", "type": "counterbore", "size": "M8", "at": 15, "positions": [[-70, -40], [70, -40], [-70, 40], [70, 40]]}, {"feature": "hole", "name": "H1", "type": "tapped", "size": "M6", "depth": 12, "positions": [[-15, 0], [15, 0]]}, {"feature": "boss", "name": "B", "height": 10, "profile": {"shape": "rect", "width": 60, "height": 48, "center": [0, 0], "corner_radius": 3}}]}',
    '{"name": "T", "part_no": "T", "title": "凸台型腔板", "material": "Q235", "surface_treatment": "发黑", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 160, "height": 100}, "thickness": 15}, "features": [{"feature": "boss", "name": "B", "height": 10, "profile": {"shape": "circle", "diameter": 30, "center": [-40, 0]}}, {"feature": "pocket", "name": "P", "face": "top", "depth": 6, "profile": {"shape": "rect", "width": 40, "height": 30, "center": [40, 0], "corner_radius": 4}}, {"feature": "hole", "name": "T1", "type": "tapped", "size": "M6", "depth": 10, "thread_depth": 8, "positions": [[60, 40], [-60, 40], [60, -40], [-60, -40]]}, {"feature": "hole", "name": "T2", "type": "tapped", "size": "M8", "depth": 14, "thread_depth": 10, "positions": [[-40, 0]]}]}',
    '{"name": "F140", "part_no": "F-140", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 200}, "thickness": 30}, "features": [{"feature": "hole", "name": "H0", "type": "countersink", "size": "M6", "positions": [[-25, 0], [25, 0]]}, {"feature": "hole", "name": "H1", "type": "simple", "size": 12, "positions": [[-25, -75], [-25, 75], [25, -75], [25, 75]]}, {"feature": "pocket", "name": "P", "face": "top", "depth": 15, "profile": {"shape": "rect", "width": 25, "height": 50, "center": [0, 0], "corner_radius": 3}}]}',
    '{"name": "F131", "part_no": "F-131", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 80, "height": 200}, "thickness": 15}, "features": [{"feature": "hole", "name": "H0", "type": "countersink", "size": "M5", "positions": [[-20, -80], [-20, 80], [20, -80], [20, 80]]}, {"feature": "hole", "name": "H1", "type": "tapped", "size": "M8", "positions": [[18, 43]], "depth": "through"}, {"feature": "hole", "name": "H2", "type": "clearance", "size": "M6", "positions": [[-6, 79]]}, {"feature": "hole", "name": "H3", "type": "counterbore", "size": "M4", "positions": [[-18, 9]]}]}',
    '{"name": "F10", "part_no": "F-10", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 200}, "thickness": 8}, "features": [{"feature": "hole", "name": "H0", "type": "tapped", "size": "M8", "positions": [[-25, 0], [25, 0]], "depth": 8}, {"feature": "hole", "name": "H1", "type": "counterbore", "size": "M4", "positions": [[-9, -23]]}, {"feature": "boss", "name": "B", "height": 15, "profile": {"shape": "rect", "width": 40, "height": 32, "center": [0, 0], "corner_radius": 3}}]}',
    '{"name": "F3", "part_no": "F-3", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 150, "height": 200}, "thickness": 30}, "features": [{"feature": "hole", "name": "H0", "type": "counterbore", "size": "M8", "positions": [[-38, 0], [38, 0]]}, {"feature": "hole", "name": "H1", "type": "countersink", "size": "M8", "positions": [[28, -50]]}, {"feature": "hole", "name": "H2", "type": "clearance", "size": "M8", "positions": [[-18, 22]]}]}',
    '{"name": "S", "part_no": "S", "title": "侧孔板", "material": "45#", "surface_treatment": "发黑", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 120, "height": 80}, "thickness": 30}, "features": [{"feature": "hole", "name": "H1", "type": "clearance", "size": "M8", "positions": [[-40, -25], [40, -25], [-40, 25], [40, 25]]}, {"feature": "hole", "name": "F1", "face": "front", "type": "tapped", "size": "M6", "depth": 15, "positions": [[-30, 15], [30, 15]]}, {"feature": "hole", "name": "R1", "face": "right", "type": "tapped", "size": "M8", "depth": 20, "positions": [[0, 15]]}]}',
    '{"name": "WF20", "part_no": "WF-20", "title": "测试焊接架", "material": "Q235", "category": "weldment", "base": {"type": "weldment", "members": [{"name": "P1", "section": "SHS50x4", "start": [-375.0, -275.0, 6], "end": [-375.0, -275.0, 794]}, {"name": "P2", "section": "SHS50x4", "start": [375.0, -275.0, 6], "end": [375.0, -275.0, 794]}, {"name": "P3", "section": "SHS50x4", "start": [375.0, 275.0, 6], "end": [375.0, 275.0, 794]}, {"name": "P4", "section": "SHS50x4", "start": [-375.0, 275.0, 6], "end": [-375.0, 275.0, 794]}, {"name": "BXFT", "section": "SHS50x4", "start": [-350.0, -275.0, 769.0], "end": [350.0, -275.0, 769.0]}, {"name": "BXBT", "section": "SHS50x4", "start": [-350.0, 275.0, 769.0], "end": [350.0, 275.0, 769.0]}, {"name": "BYLT", "section": "SHS50x4", "start": [-375.0, -250.0, 769.0], "end": [-375.0, 250.0, 769.0]}, {"name": "BYRT", "section": "SHS50x4", "start": [375.0, -250.0, 769.0], "end": [375.0, 250.0, 769.0]}], "plates": [{"name": "FOOT1", "size": [90, 90], "thickness": 6, "center": [-375.0, -275.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 14, "positions": [[-33.0, -33.0]]}]}, {"name": "FOOT2", "size": [90, 90], "thickness": 6, "center": [375.0, -275.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 11, "positions": [[33.0, -33.0]]}]}, {"name": "FOOT3", "size": [90, 90], "thickness": 6, "center": [375.0, 275.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 14, "positions": [[33.0, 33.0]]}]}, {"name": "FOOT4", "size": [90, 90], "thickness": 6, "center": [-375.0, 275.0, 3.0], "holes": [{"name": "H", "type": "simple", "size": 11, "positions": [[-33.0, 33.0]]}]}, {"name": "TOP", "size": [800, 600], "thickness": 6, "center": [0, 0, 797.0], "machined": true, "holes": []}], "end_caps": false}}',
    '{"name": "WF94", "part_no": "WF-94", "title": "测试焊接架", "material": "Q235", "category": "weldment", "base": {"type": "weldment", "members": [{"name": "P1", "section": "SHS60x4", "start": [-370.0, -270.0, 10], "end": [-370.0, -270.0, 790]}, {"name": "P2", "section": "SHS60x4", "start": [370.0, -270.0, 10], "end": [370.0, -270.0, 790]}, {"name": "P3", "section": "SHS60x4", "start": [370.0, 270.0, 10], "end": [370.0, 270.0, 790]}, {"name": "P4", "section": "SHS60x4", "start": [-370.0, 270.0, 10], "end": [-370.0, 270.0, 790]}, {"name": "BXFT", "section": "SHS60x4", "start": [-340.0, -270.0, 760.0], "end": [340.0, -270.0, 760.0]}, {"name": "BXBT", "section": "SHS60x4", "start": [-340.0, 270.0, 760.0], "end": [340.0, 270.0, 760.0]}, {"name": "BYLT", "section": "SHS60x4", "start": [-370.0, -240.0, 760.0], "end": [-370.0, 240.0, 760.0]}, {"name": "BYRT", "section": "SHS60x4", "start": [370.0, -240.0, 760.0], "end": [370.0, 240.0, 760.0]}], "plates": [{"name": "FOOT1", "size": [100, 100], "thickness": 10, "center": [-370.0, -270.0, 5.0], "holes": [{"name": "H", "type": "simple", "size": 11, "positions": [[-38.0, -38.0]]}]}, {"name": "FOOT2", "size": [100, 100], "thickness": 10, "center": [370.0, -270.0, 5.0], "holes": [{"name": "H", "type": "simple", "size": 11, "positions": [[38.0, -38.0]]}]}, {"name": "FOOT3", "size": [100, 100], "thickness": 10, "center": [370.0, 270.0, 5.0], "holes": [{"name": "H", "type": "simple", "size": 11, "positions": [[38.0, 38.0]]}]}, {"name": "FOOT4", "size": [100, 100], "thickness": 10, "center": [-370.0, 270.0, 5.0], "holes": [{"name": "H", "type": "simple", "size": 14, "positions": [[-38.0, 38.0]]}]}, {"name": "TOP", "size": [800, 600], "thickness": 10, "center": [0, 0, 795.0], "machined": true, "holes": []}], "end_caps": false}}',
    '{"name": "WF138", "part_no": "WF-138", "title": "测试焊接架", "material": "Q235", "category": "weldment", "base": {"type": "weldment", "members": [{"name": "P1", "section": "SHS60x4", "start": [-120.0, -170.0, 10], "end": [-120.0, -170.0, 290]}, {"name": "P2", "section": "SHS60x4", "start": [120.0, -170.0, 10], "end": [120.0, -170.0, 290]}, {"name": "P3", "section": "SHS60x4", "start": [120.0, 170.0, 10], "end": [120.0, 170.0, 290]}, {"name": "P4", "section": "SHS60x4", "start": [-120.0, 170.0, 10], "end": [-120.0, 170.0, 290]}, {"name": "BXFT", "section": "SHS60x4", "start": [-90.0, -170.0, 260.0], "end": [90.0, -170.0, 260.0]}, {"name": "BXBT", "section": "SHS60x4", "start": [-90.0, 170.0, 260.0], "end": [90.0, 170.0, 260.0]}, {"name": "BYLT", "section": "SHS60x4", "start": [-120.0, -140.0, 260.0], "end": [-120.0, 140.0, 260.0]}, {"name": "BYRT", "section": "SHS60x4", "start": [120.0, -140.0, 260.0], "end": [120.0, 140.0, 260.0]}], "plates": [{"name": "FOOT1", "size": [100, 100], "thickness": 10, "center": [-120.0, -170.0, 5.0], "holes": [{"name": "H", "type": "simple", "size": 14, "positions": [[-38.0, -38.0]]}]}, {"name": "FOOT2", "size": [100, 100], "thickness": 10, "center": [120.0, -170.0, 5.0], "holes": [{"name": "H", "type": "simple", "size": 14, "positions": [[38.0, -38.0]]}]}, {"name": "FOOT3", "size": [100, 100], "thickness": 10, "center": [120.0, 170.0, 5.0], "holes": [{"name": "H", "type": "simple", "size": 18, "positions": [[38.0, 38.0]]}]}, {"name": "FOOT4", "size": [100, 100], "thickness": 10, "center": [-120.0, 170.0, 5.0], "holes": [{"name": "H", "type": "simple", "size": 18, "positions": [[-38.0, 38.0]]}]}, {"name": "TOP", "size": [300, 400], "thickness": 10, "center": [0, 0, 295.0], "machined": false, "holes": [{"name": "M", "type": "tapped", "size": "M10", "positions": [[-50, -140], [-50, 140], [50, -140], [50, 140]]}]}], "end_caps": true}}',
    '{"name": "S13", "part_no": "S-13", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 25, "diameter": 27, "tolerance": "m6"}, {"length": 50, "diameter": 30, "tolerance": "js6"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 18}, {"feature": "keyway", "name": "K1", "step": 1, "length": 36}]}',
    '{"name": "S140", "part_no": "S-140", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 30, "diameter": 55, "tolerance": "f7"}, {"length": 25, "diameter": 60, "tolerance": "m6"}], "center_holes": {"type": "B"}}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 22}, {"feature": "keyway", "name": "K1", "step": 1, "length": 18}]}',
    '{"name": "S105", "part_no": "S-105", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 15, "diameter": 42, "tolerance": "m6"}, {"length": 40, "diameter": 50, "tolerance": "f7"}, {"length": 15, "diameter": 42}, {"length": 25, "diameter": 37, "tolerance": "m6"}, {"length": 15, "diameter": 29, "tolerance": "js6"}], "cross_holes": [{"step": 4, "diameter": 4}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 28}, {"feature": "groove", "name": "G2", "type": "grinding", "step": 2}, {"feature": "keyway", "name": "K3", "step": 3, "length": 18}]}',
    '{"name": "S18", "part_no": "S-18", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 10, "diameter": 22, "tolerance": "k6"}, {"length": 80, "diameter": 27}, {"length": 25, "diameter": 30, "tolerance": "js6"}, {"length": 60, "diameter": 35}, {"length": 15, "diameter": 32}], "cross_holes": [{"step": 3, "diameter": 5}]}, "features": [{"feature": "groove", "name": "G0", "type": "grinding", "step": 0}]}',
    '{"name": "S73", "part_no": "S-73", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 10, "diameter": 22, "tolerance": "js6"}, {"length": 30, "diameter": 32}, {"length": 30, "diameter": 37, "tolerance": "k6"}, {"length": 30, "diameter": 45}], "cross_holes": [{"step": 3, "diameter": 5}]}, "features": [{"feature": "keyway", "name": "K2", "step": 2, "length": 22}, {"feature": "groove", "name": "G3", "type": "circlip", "step": 3}]}',
    '{"name": "S138", "part_no": "S-138", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 15, "diameter": 40}, {"length": 15, "diameter": 50}, {"length": 25, "diameter": 42, "tolerance": "h7"}], "cross_holes": [{"step": 0, "diameter": 6}]}, "features": [{"feature": "groove", "name": "G1", "type": "undercut", "step": 1}, {"feature": "keyway", "name": "K2", "step": 2, "length": 18}]}',
    '{"name": "S42", "part_no": "S-42", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 15, "diameter": 12}, {"length": 10, "diameter": 19, "tolerance": "m6"}, {"length": 15, "diameter": 27}, {"length": 80, "diameter": 32, "tolerance": "h7"}, {"length": 80, "diameter": 40}], "center_holes": {"type": "B"}}, "features": [{"feature": "groove", "name": "G0", "type": "circlip", "step": 0}]}',
    '{"name": "S72", "part_no": "S-72", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 10, "diameter": 55, "tolerance": "k6"}, {"length": 20, "diameter": 60}, {"length": 15, "diameter": 52, "tolerance": "k6"}], "center_holes": {"type": "B"}}, "features": [{"feature": "groove", "name": "G1", "type": "grinding", "step": 1}]}',
    '{"name": "S26", "part_no": "S-26", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 15, "diameter": 35, "tolerance": "m6"}, {"length": 15, "diameter": 32, "tolerance": "js6"}, {"length": 30, "diameter": 27}, {"length": 30, "diameter": 22, "tolerance": "f7"}, {"length": 20, "diameter": 17, "tolerance": "f7"}]}, "features": [{"feature": "groove", "name": "G1", "type": "undercut", "step": 1}, {"feature": "groove", "name": "G4", "type": "grinding", "step": 4}]}',
    '{"name": "S128", "part_no": "S-128", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 80, "diameter": 20}, {"length": 60, "diameter": 30}, {"length": 30, "diameter": 27, "tolerance": "k6"}, {"length": 15, "diameter": 19, "tolerance": "m6"}, {"length": 20, "diameter": 12}]}, "features": [{"feature": "groove", "name": "G2", "type": "undercut", "step": 2}]}',
    '{"name": "S141", "part_no": "S-141", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 50, "diameter": 45}, {"length": 60, "diameter": 50}, {"length": 25, "diameter": 55, "tolerance": "m6"}, {"length": 20, "diameter": 52, "tolerance": "h7"}, {"length": 25, "diameter": 47}]}, "features": [{"feature": "groove", "name": "G1", "type": "circlip", "step": 1}, {"feature": "keyway", "name": "K2", "step": 2, "length": 18}, {"feature": "groove", "name": "G4", "type": "undercut", "step": 4}]}',
    '{"name": "S87", "part_no": "S-87", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 10, "diameter": 34}, {"length": 25, "diameter": 42, "tolerance": "f7"}, {"length": 40, "diameter": 47}, {"length": 25, "diameter": 50, "tolerance": "k6"}, {"length": 25, "diameter": 55}, {"length": 10, "diameter": 60, "tolerance": "h7"}]}, "features": [{"feature": "groove", "name": "G0", "type": "grinding", "step": 0}, {"feature": "keyway", "name": "K2", "step": 2, "length": 28}, {"feature": "keyway", "name": "K3", "step": 3, "length": 18}, {"feature": "groove", "name": "G4", "type": "grinding", "step": 4}]}',
    '{"name": "S45", "part_no": "S-45", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 25, "diameter": 25}, {"length": 20, "diameter": 35, "tolerance": "m6"}, {"length": 10, "diameter": 45}, {"length": 20, "diameter": 37, "tolerance": "k6"}], "cross_holes": [{"step": 1, "diameter": 4}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 18}]}',
    '{"name": "S89", "part_no": "S-89", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 20, "diameter": 40, "tolerance": "js6"}, {"length": 30, "diameter": 50}, {"length": 50, "diameter": 55}, {"length": 40, "diameter": 47}], "center_holes": {"type": "B"}, "cross_holes": [{"step": 0, "diameter": 4}]}, "features": [{"feature": "groove", "name": "G0", "type": "circlip", "step": 0}]}',
    '{"name": "S108", "part_no": "S-108", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 80, "diameter": 22}, {"length": 50, "diameter": 30}, {"length": 20, "diameter": 35}, {"length": 30, "diameter": 25, "tolerance": "m6"}, {"length": 50, "diameter": 17, "tolerance": "m6"}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 36}, {"feature": "groove", "name": "G2", "type": "circlip", "step": 2}, {"feature": "keyway", "name": "K3", "step": 3, "length": 22}]}',
    '{"name": "S139", "part_no": "S-139", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 25, "diameter": 19}, {"length": 60, "diameter": 27}, {"length": 15, "diameter": 30}, {"length": 10, "diameter": 40, "tolerance": "js6"}, {"length": 60, "diameter": 45, "tolerance": "js6"}, {"length": 50, "diameter": 50}]}, "features": [{"feature": "groove", "name": "G2", "type": "circlip", "step": 2}, {"feature": "groove", "name": "G3", "type": "circlip", "step": 3}]}',
    '{"name": "S131", "part_no": "S-131", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 80, "diameter": 14}, {"length": 15, "diameter": 17}, {"length": 50, "diameter": 22, "tolerance": "h7"}, {"length": 25, "diameter": 27}, {"length": 60, "diameter": 35}, {"length": 50, "diameter": 30}]}, "features": [{"feature": "groove", "name": "G0", "type": "circlip", "step": 0}, {"feature": "groove", "name": "G1", "type": "circlip", "step": 1}, {"feature": "keyway", "name": "K2", "step": 2, "length": 36}, {"feature": "groove", "name": "G5", "type": "circlip", "step": 5}]}',
    '{"name": "S41", "part_no": "S-41", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 40, "diameter": 12, "tolerance": "f7"}, {"length": 60, "diameter": 12}, {"length": 40, "diameter": 15}, {"length": 50, "diameter": 20, "tolerance": "h7"}, {"length": 15, "diameter": 25, "tolerance": "h7"}, {"length": 20, "diameter": 30, "tolerance": "k6"}]}, "features": [{"feature": "groove", "name": "G2", "type": "circlip", "step": 2}, {"feature": "keyway", "name": "K3", "step": 3, "length": 36}]}',
    '{"name": "S89", "part_no": "S-89", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 15, "diameter": 30, "tolerance": "h7"}, {"length": 40, "diameter": 25, "tolerance": "m6"}, {"length": 10, "diameter": 20, "tolerance": "m6"}, {"length": 60, "diameter": 15}, {"length": 60, "diameter": 12, "tolerance": "m6"}]}, "features": [{"feature": "groove", "name": "G0", "type": "circlip", "step": 0}, {"feature": "groove", "name": "G1", "type": "circlip", "step": 1}, {"feature": "groove", "name": "G2", "type": "undercut", "step": 2}, {"feature": "groove", "name": "G3", "type": "circlip", "step": 3}, {"feature": "thread", "name": "T4", "step": 4, "size": "M12"}]}',
    '{"name": "S23", "part_no": "S-23", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 50, "diameter": 45, "tolerance": "h7"}, {"length": 10, "diameter": 42, "tolerance": "h7"}, {"length": 15, "diameter": 34}, {"length": 15, "diameter": 26, "tolerance": "k6"}]}, "features": [{"feature": "groove", "name": "G1", "type": "grinding", "step": 1}, {"feature": "groove", "name": "G2", "type": "grinding", "step": 2}, {"feature": "groove", "name": "G3", "type": "grinding", "step": 3}]}',
    '{"name": "S87", "part_no": "S-87", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 80, "diameter": 50, "tolerance": "k6"}, {"length": 25, "diameter": 45, "tolerance": "h7"}, {"length": 80, "diameter": 42}, {"length": 25, "diameter": 32, "tolerance": "k6"}, {"length": 40, "diameter": 27, "tolerance": "f7"}, {"length": 80, "diameter": 22}], "center_holes": {"type": "B"}}, "features": [{"feature": "keyway", "name": "K3", "step": 3, "length": 18}, {"feature": "keyway", "name": "K5", "step": 5, "length": 56}]}',
    '{"name": "S133", "part_no": "S-133", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 30, "diameter": 47}, {"length": 10, "diameter": 52, "tolerance": "f7"}, {"length": 80, "diameter": 55}, {"length": 25, "diameter": 60}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 22}, {"feature": "keyway", "name": "K3", "step": 3, "length": 18}]}',
    '{"name": "S135", "part_no": "S-135", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 10, "diameter": 42}, {"length": 50, "diameter": 45, "tolerance": "h7"}, {"length": 60, "diameter": 50, "tolerance": "k6"}, {"length": 25, "diameter": 60}], "cross_holes": [{"step": 0, "diameter": 4}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 36}, {"feature": "keyway", "name": "K3", "step": 3, "length": 18}]}',
    '{"name": "S28", "part_no": "S-28", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 60, "diameter": 32}, {"length": 20, "diameter": 37, "tolerance": "m6"}, {"length": 10, "diameter": 45}, {"length": 80, "diameter": 50, "tolerance": "k6"}, {"length": 40, "diameter": 60, "tolerance": "m6"}, {"length": 15, "diameter": 50, "tolerance": "h7"}]}, "features": [{"feature": "keyway", "name": "K3", "step": 3, "length": 56}, {"feature": "keyway", "name": "K4", "step": 4, "length": 28}, {"feature": "groove", "name": "G5", "type": "grinding", "step": 5}]}',
    '{"name": "S3", "part_no": "S-3", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 40, "diameter": 55}, {"length": 60, "diameter": 60, "tolerance": "k6"}, {"length": 40, "diameter": 50}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 28}, {"feature": "keyway", "name": "K1", "step": 1, "length": 45}]}',
    '{"name": "S23", "part_no": "S-23", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 60, "diameter": 30, "tolerance": "k6"}, {"length": 10, "diameter": 25}, {"length": 50, "diameter": 17}, {"length": 10, "diameter": 14, "tolerance": "m6"}, {"length": 25, "diameter": 12, "tolerance": "k6"}, {"length": 60, "diameter": 12}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 45}, {"feature": "groove", "name": "G1", "type": "circlip", "step": 1}, {"feature": "groove", "name": "G2", "type": "undercut", "step": 2}, {"feature": "groove", "name": "G3", "type": "undercut", "step": 3}]}',
    '{"name": "S55", "part_no": "S-55", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 50, "diameter": 45, "tolerance": "js6"}, {"length": 30, "diameter": 40}, {"length": 15, "diameter": 32}, {"length": 15, "diameter": 27, "tolerance": "f7"}, {"length": 15, "diameter": 22}], "cross_holes": [{"step": 3, "diameter": 4}]}, "features": [{"feature": "groove", "name": "G0", "type": "undercut", "step": 0}, {"feature": "groove", "name": "G2", "type": "grinding", "step": 2}, {"feature": "groove", "name": "G3", "type": "undercut", "step": 3}]}',
    '{"name": "S145", "part_no": "S-145", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 20, "diameter": 45, "tolerance": "f7"}, {"length": 50, "diameter": 50}], "cross_holes": [{"step": 0, "diameter": 4}]}, "features": [{"feature": "groove", "name": "G0", "type": "circlip", "step": 0}]}',
    '{"name": "S5", "part_no": "S-5", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 25, "diameter": 37, "tolerance": "f7"}, {"length": 25, "diameter": 45}, {"length": 20, "diameter": 50, "tolerance": "js6"}], "center_holes": {"type": "B"}, "cross_holes": [{"step": 1, "diameter": 4}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 18}, {"feature": "groove", "name": "G2", "type": "undercut", "step": 2}]}',
    '{"name": "S8", "part_no": "S-8", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 80, "diameter": 42}, {"length": 40, "diameter": 47}, {"length": 30, "diameter": 50, "tolerance": "h7"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 56}, {"feature": "keyway", "name": "K1", "step": 1, "length": 28}, {"feature": "keyway", "name": "K2", "step": 2, "length": 22}]}',
    '{"name": "S123", "part_no": "S-123", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 15, "diameter": 37}, {"length": 50, "diameter": 45, "tolerance": "js6"}, {"length": 50, "diameter": 35}, {"length": 20, "diameter": 25}, {"length": 15, "diameter": 22, "tolerance": "js6"}], "center_holes": {"type": "B"}}, "features": [{"feature": "keyway", "name": "K2", "step": 2, "length": 36}, {"feature": "groove", "name": "G3", "type": "circlip", "step": 3}, {"feature": "groove", "name": "G4", "type": "circlip", "step": 4}]}',
    '{"name": "S115", "part_no": "S-115", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 20, "diameter": 47}, {"length": 30, "diameter": 50, "tolerance": "h7"}, {"length": 15, "diameter": 45, "tolerance": "f7"}], "center_holes": {"type": "B"}}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 22}, {"feature": "groove", "name": "G2", "type": "circlip", "step": 2}]}',
    '{"name": "S18", "part_no": "S-18", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 10, "diameter": 47, "tolerance": "f7"}, {"length": 10, "diameter": 50, "tolerance": "js6"}], "center_holes": {"type": "B"}}, "features": [{"feature": "groove", "name": "G1", "type": "circlip", "step": 1}]}',
    '{"name": "S67", "part_no": "S-67", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 60, "diameter": 12}, {"length": 25, "diameter": 19, "tolerance": "k6"}, {"length": 15, "diameter": 22, "tolerance": "m6"}, {"length": 80, "diameter": 27}, {"length": 20, "diameter": 35}, {"length": 15, "diameter": 27, "tolerance": "k6"}], "cross_holes": [{"step": 5, "diameter": 6}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 18}, {"feature": "groove", "name": "G2", "type": "circlip", "step": 2}, {"feature": "keyway", "name": "K3", "step": 3, "length": 56}]}',
    '{"name": "S147", "part_no": "S-147", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 20, "diameter": 50, "tolerance": "k6"}, {"length": 40, "diameter": 55}, {"length": 30, "diameter": 50, "tolerance": "m6"}, {"length": 40, "diameter": 42}]}, "features": [{"feature": "groove", "name": "G0", "type": "circlip", "step": 0}, {"feature": "keyway", "name": "K2", "step": 2, "length": 22}, {"feature": "groove", "name": "G3", "type": "circlip", "step": 3}]}',
    '{"name": "S52", "part_no": "S-52", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 20, "diameter": 50, "tolerance": "m6"}, {"length": 25, "diameter": 55, "tolerance": "m6"}], "center_holes": {"type": "B"}, "cross_holes": [{"step": 0, "diameter": 4}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 18}]}',
    '{"name": "S88", "part_no": "S-88", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 50, "diameter": 42, "tolerance": "k6"}, {"length": 10, "diameter": 45, "tolerance": "m6"}, {"length": 25, "diameter": 42, "tolerance": "h7"}], "cross_holes": [{"step": 1, "diameter": 6}]}, "features": [{"feature": "keyway", "name": "K2", "step": 2, "length": 18}]}',
    '{"name": "S106", "part_no": "S-106", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 60, "diameter": 27, "tolerance": "m6"}, {"length": 60, "diameter": 32, "tolerance": "f7"}, {"length": 40, "diameter": 37, "tolerance": "js6"}, {"length": 80, "diameter": 42}, {"length": 80, "diameter": 50, "tolerance": "k6"}, {"length": 10, "diameter": 40}], "center_holes": {"type": "B"}}, "features": []}',
    '{"name": "S25", "part_no": "S-25", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 20, "diameter": 55}, {"length": 80, "diameter": 52, "tolerance": "k6"}, {"length": 50, "diameter": 49, "tolerance": "m6"}, {"length": 50, "diameter": 46}, {"length": 25, "diameter": 36, "tolerance": "f7"}, {"length": 20, "diameter": 31}]}, "features": [{"feature": "keyway", "name": "K3", "step": 3, "length": 36}, {"feature": "keyway", "name": "K4", "step": 4, "length": 18}]}',
    '{"name": "S133", "part_no": "S-133", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 25, "diameter": 47, "tolerance": "k6"}, {"length": 60, "diameter": 55, "tolerance": "m6"}, {"length": 10, "diameter": 45, "tolerance": "f7"}, {"length": 20, "diameter": 40}, {"length": 30, "diameter": 32, "tolerance": "h7"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 18}, {"feature": "groove", "name": "G1", "type": "grinding", "step": 1}]}',
    '{"name": "S33", "part_no": "S-33", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 25, "diameter": 35}, {"length": 50, "diameter": 32, "tolerance": "f7"}, {"length": 30, "diameter": 24}, {"length": 25, "diameter": 19, "tolerance": "m6"}, {"length": 20, "diameter": 14, "tolerance": "m6"}]}, "features": [], "auto_precision": true}',
    '{"name": "S1", "part_no": "S-1", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 10, "diameter": 22, "tolerance": "m6"}, {"length": 10, "diameter": 25}, {"length": 50, "diameter": 30}], "bores": [{"diameter": 9, "tolerance": "H7"}]}, "features": []}',
    '{"name": "S111", "part_no": "S-111", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 50, "diameter": 30, "tolerance": "m6"}, {"length": 10, "diameter": 35}, {"length": 30, "diameter": 30}, {"length": 30, "diameter": 20}], "bores": [{"diameter": 10, "tolerance": "H7"}]}, "features": [{"feature": "thread", "name": "T3", "step": 3, "size": "M20"}]}',
    '{"name": "S141", "part_no": "S-141", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 60, "diameter": 40, "tolerance": "k6"}, {"length": 80, "diameter": 45, "tolerance": "m6"}, {"length": 40, "diameter": 37, "tolerance": "h7"}, {"length": 25, "diameter": 27}], "bores": [{"diameter": 14, "length": 82, "tolerance": "H7"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 45}, {"feature": "groove", "name": "G1", "type": "circlip", "step": 1}]}',
    '{"name": "S170", "part_no": "S-170", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 80, "diameter": 40}, {"length": 50, "diameter": 35}, {"length": 20, "diameter": 30}], "bores": [{"diameter": 15, "length": 60, "tolerance": "H7"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 56}]}',
    '{"name": "S124", "part_no": "S-124", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 60, "diameter": 27, "tolerance": "js6"}, {"length": 40, "diameter": 32, "tolerance": "m6"}, {"length": 25, "diameter": 42, "tolerance": "m6"}, {"length": 15, "diameter": 50, "tolerance": "m6"}, {"length": 40, "diameter": 55, "tolerance": "js6"}]}, "features": [{"feature": "keyway", "name": "K4", "step": 4, "length": 28}], "auto_precision": true}',
    '{"name": "S142", "part_no": "S-142", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 40, "diameter": 24}, {"length": 50, "diameter": 27, "tolerance": "js6"}, {"length": 30, "diameter": 32}, {"length": 60, "diameter": 40}, {"length": 60, "diameter": 50}], "bores": [{"diameter": 12, "tolerance": "H7"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 28}, {"feature": "keyway", "name": "K1", "step": 1, "length": 36}, {"feature": "keyway", "name": "K4", "step": 4, "length": 45}], "auto_precision": true}',
    '{"name": "S61", "part_no": "S-61", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 50, "diameter": 17}, {"length": 15, "diameter": 25}, {"length": 15, "diameter": 35, "tolerance": "k6"}], "cross_holes": [{"step": 2, "diameter": 4}], "end_holes": [{"side": "start", "size": "M6", "depth": 9}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 36}], "auto_precision": true}',
    '{"name": "S24", "part_no": "S-24", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 10, "diameter": 47}, {"length": 80, "diameter": 55, "tolerance": "js6"}, {"length": 50, "diameter": 60, "tolerance": "k6"}, {"length": 10, "diameter": 52, "tolerance": "f7"}]}, "features": [{"feature": "keyway", "name": "K2", "step": 2, "length": 36}, {"feature": "groove", "name": "G3", "type": "circlip", "step": 3}]}',
    '{"name": "S85", "part_no": "S-85", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 30, "diameter": 55, "tolerance": "h7"}, {"length": 10, "diameter": 52, "tolerance": "js6"}], "center_holes": {"type": "B"}}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 22}, {"feature": "groove", "name": "G1", "type": "circlip", "step": 1}]}',
    '{"name": "S20", "part_no": "S-20", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 15, "diameter": 42}, {"length": 10, "diameter": 45}, {"length": 10, "diameter": 50}, {"length": 60, "diameter": 60}, {"length": 50, "diameter": 57}, {"length": 20, "diameter": 49}], "center_holes": {"type": "B"}, "cross_holes": [{"step": 4, "diameter": 6}]}, "features": [{"feature": "groove", "name": "G1", "type": "undercut", "step": 1}, {"feature": "groove", "name": "G2", "type": "circlip", "step": 2}, {"feature": "keyway", "name": "K3", "step": 3, "length": 45}]}',
    '{"name": "S20", "part_no": "S-20", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 10, "diameter": 50, "tolerance": "h7"}, {"length": 10, "diameter": 55}, {"length": 60, "diameter": 47}, {"length": 40, "diameter": 44, "tolerance": "js6"}, {"length": 30, "diameter": 41}, {"length": 50, "diameter": 38, "tolerance": "js6"}], "center_holes": {"type": "B"}}, "features": [{"feature": "groove", "name": "G0", "type": "circlip", "step": 0}, {"feature": "keyway", "name": "K2", "step": 2, "length": 45}]}',
    '{"name": "S44", "part_no": "S-44", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 10, "diameter": 30, "tolerance": "h7"}, {"length": 60, "diameter": 25}, {"length": 15, "diameter": 20, "tolerance": "h7"}, {"length": 10, "diameter": 15, "tolerance": "m6"}, {"length": 10, "diameter": 12}]}, "features": [{"feature": "groove", "name": "G1", "type": "grinding", "step": 1}, {"feature": "groove", "name": "G3", "type": "grinding", "step": 3}], "auto_precision": true}',
    '{"name": "S236", "part_no": "S-236", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 25, "diameter": 30, "tolerance": "f7"}, {"length": 60, "diameter": 25, "tolerance": "js6"}], "bores": [{"diameter": 12, "tolerance": "H7"}]}, "features": [], "auto_precision": true}',
    '{"name": "S235", "part_no": "S-235", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 30, "diameter": 35, "tolerance": "k6"}, {"length": 80, "diameter": 27}, {"length": 20, "diameter": 22, "tolerance": "f7"}, {"length": 60, "diameter": 17, "tolerance": "m6"}, {"length": 10, "diameter": 12}], "cross_holes": [{"step": 2, "diameter": 6}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 22}], "auto_precision": true}',
    '{"name": "S94", "part_no": "S-94", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 15, "diameter": 45, "tolerance": "h7"}, {"length": 20, "diameter": 40, "tolerance": "h7"}, {"length": 80, "diameter": 30, "tolerance": "m6"}, {"length": 50, "diameter": 25}, {"length": 80, "diameter": 17}, {"length": 20, "diameter": 12}], "end_holes": [{"side": "start", "size": "M16", "depth": 24}]}, "features": [{"feature": "groove", "name": "G1", "type": "circlip", "step": 1}, {"feature": "groove", "name": "G2", "type": "circlip", "step": 2}, {"feature": "groove", "name": "G5", "type": "undercut", "step": 5}]}',
    '{"name": "S18", "part_no": "S-18", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 15, "diameter": 30}, {"length": 30, "diameter": 35, "tolerance": "h7"}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 22}], "auto_precision": true}',
    '{"name": "S166", "part_no": "S-166", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 25, "diameter": 60, "tolerance": "k6"}, {"length": 80, "diameter": 55, "tolerance": "f7"}, {"length": 80, "diameter": 47, "tolerance": "js6"}], "cross_holes": [{"step": 2, "diameter": 6}], "end_holes": [{"side": "start", "size": "M16", "depth": 24}]}, "features": [], "auto_precision": true}',
    '{"name": "S252", "part_no": "S-252", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 60, "diameter": 47, "tolerance": "m6"}, {"length": 30, "diameter": 50}, {"length": 40, "diameter": 42}, {"length": 50, "diameter": 37, "tolerance": "h7"}, {"length": 80, "diameter": 34}, {"length": 15, "diameter": 31}], "bores": [{"diameter": 16}]}, "features": [{"feature": "groove", "name": "G0", "type": "grinding", "step": 0}], "auto_precision": true}',
    '{"name": "S107", "part_no": "S-107", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 40, "diameter": 30, "tolerance": "f7"}, {"length": 80, "diameter": 25}, {"length": 20, "diameter": 17, "tolerance": "h7"}, {"length": 60, "diameter": 14}], "cross_holes": [{"step": 1, "diameter": 6}], "end_holes": [{"side": "end", "size": "M5", "depth": 8}]}, "features": [], "auto_precision": true}',
    '{"name": "S265", "part_no": "S-265", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 40, "diameter": 40}, {"length": 10, "diameter": 45}, {"length": 80, "diameter": 50, "tolerance": "f7"}, {"length": 60, "diameter": 42, "tolerance": "js6"}], "cross_holes": [{"step": 3, "diameter": 4}], "end_holes": [{"side": "end", "size": "M16", "depth": 24}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 28}], "auto_precision": true}',
    '{"name": "S123", "part_no": "S-123", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 80, "diameter": 27}, {"length": 15, "diameter": 30, "tolerance": "f7"}, {"length": 60, "diameter": 35}, {"length": 30, "diameter": 45}, {"length": 15, "diameter": 42}, {"length": 60, "diameter": 34}], "cross_holes": [{"step": 3, "diameter": 6}], "bores": [{"diameter": 14, "length": 104}]}, "features": [{"feature": "groove", "name": "G3", "type": "undercut", "step": 3}], "auto_precision": true}',
    '{"name": "S135", "part_no": "S-135", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 10, "diameter": 42, "tolerance": "m6"}, {"length": 50, "diameter": 45}], "bores": [{"diameter": 21, "length": 24, "tolerance": "H7"}]}, "features": [{"feature": "groove", "name": "G0", "type": "undercut", "step": 0}], "auto_precision": true}',
    '{"name": "S64", "part_no": "S-64", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 10, "diameter": 27}, {"length": 80, "diameter": 37}, {"length": 50, "diameter": 47}, {"length": 50, "diameter": 55, "tolerance": "js6"}, {"length": 15, "diameter": 50}, {"length": 20, "diameter": 45, "tolerance": "k6"}], "bores": [{"diameter": 8, "length": 90}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 56}, {"feature": "keyway", "name": "K2", "step": 2, "length": 36}], "auto_precision": true}',
    '{"name": "S154", "part_no": "S-154", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 25, "diameter": 36, "tolerance": "h7"}, {"length": 60, "diameter": 44, "tolerance": "h7"}, {"length": 25, "diameter": 47}, {"length": 40, "diameter": 55, "tolerance": "js6"}, {"length": 20, "diameter": 52, "tolerance": "js6"}, {"length": 20, "diameter": 44, "tolerance": "h7"}], "center_holes": {"type": "B"}}, "features": [{"feature": "keyway", "name": "K2", "step": 2, "length": 18}, {"feature": "groove", "name": "G5", "type": "undercut", "step": 5}], "auto_precision": true}',
    '{"name": "S169", "part_no": "S-169", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 15, "diameter": 35}, {"length": 80, "diameter": 25}, {"length": 25, "diameter": 20}, {"length": 50, "diameter": 17, "tolerance": "js6"}, {"length": 40, "diameter": 42}, {"length": 50, "diameter": 12}], "cross_holes": [{"step": 5, "diameter": 5}]}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 56}, {"feature": "groove", "name": "G5", "type": "grinding", "step": 5}, {"feature": "gear", "name": "Z4", "step": 4, "module": 3, "teeth": 12}]}',
    '{"name": "S271", "part_no": "S-271", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 25, "diameter": 47, "tolerance": "k6"}, {"length": 25, "diameter": 56}], "center_holes": {"type": "B"}}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 18}, {"feature": "gear", "name": "Z1", "step": 1, "module": 2, "teeth": 26}]}',
    '{"name": "S73", "part_no": "S-73", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 25, "diameter": 47}, {"length": 15, "diameter": 50}, {"length": 20, "diameter": 47, "tolerance": "m6"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 18, "offset": 2}, {"feature": "groove", "name": "G2", "type": "grinding", "step": 2}]}',
    '{"name": "S224", "part_no": "S-224", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 80, "diameter": 49}, {"length": 40, "diameter": 57}, {"length": 25, "diameter": 60, "tolerance": "js6"}, {"length": 10, "diameter": 55}], "center_holes": {"type": "B"}}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 56}, {"feature": "groove", "name": "G1", "type": "undercut", "step": 1}, {"feature": "keyway", "name": "K2", "step": 2, "length": 18}, {"feature": "groove", "name": "G3", "type": "undercut", "step": 3}], "auto_precision": true}',
    '{"name": "S266", "part_no": "S-266", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 30, "diameter": 20, "tolerance": "js6"}, {"length": 20, "diameter": 42}, {"length": 80, "diameter": 35, "tolerance": "m6"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 22}, {"feature": "keyway", "name": "K2", "step": 2, "length": 56}, {"feature": "gear", "name": "Z1", "step": 1, "module": 3, "teeth": 12}]}',
    '{"name": "S247", "part_no": "S-247", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 60, "diameter": 55}, {"length": 10, "diameter": 45, "tolerance": "js6"}, {"length": 15, "diameter": 35, "tolerance": "h7"}, {"length": 20, "diameter": 32}, {"length": 10, "diameter": 24}], "end_holes": [{"side": "end", "size": "M8", "depth": 12}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 45}, {"feature": "groove", "name": "G4", "type": "grinding", "step": 4}], "auto_precision": true}',
    '{"name": "S46", "part_no": "S-46", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 25, "diameter": 50}, {"length": 30, "diameter": 47, "tolerance": "k6"}, {"length": 10, "diameter": 39, "tolerance": "k6"}], "cross_holes": [{"step": 1, "diameter": 4}], "end_holes": [{"side": "end", "size": "M12", "depth": 18}]}, "features": [{"feature": "groove", "name": "G0", "type": "grinding", "step": 0}], "auto_precision": true}',
    '{"name": "S71", "part_no": "S-71", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 25, "diameter": 30.0}, {"length": 50, "diameter": 22, "tolerance": "k6"}, {"length": 60, "diameter": 19}, {"length": 10, "diameter": 12}]}, "features": [{"feature": "keyway", "name": "K2", "step": 2, "length": 45}, {"feature": "gear", "name": "Z0", "step": 0, "module": 1.5, "teeth": 18}]}',
    '{"name": "S145", "part_no": "S-145", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 30, "diameter": 44}, {"length": 60, "diameter": 47}, {"length": 15, "diameter": 55}, {"length": 30, "diameter": 45}, {"length": 15, "diameter": 40, "tolerance": "k6"}], "end_holes": [{"side": "start", "size": "M16", "depth": 24}]}, "features": [], "auto_precision": true}',
    '{"name": "S76", "part_no": "S-76", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 15, "diameter": 52, "tolerance": "k6"}, {"length": 30, "diameter": 60}, {"length": 10, "diameter": 57, "tolerance": "k6"}], "cross_holes": [{"step": 0, "diameter": 4}], "bores": [{"diameter": 26, "length": 22}]}, "features": [{"feature": "groove", "name": "G0", "type": "undercut", "step": 0}]}',
    '{"name": "S138", "part_no": "S-138", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 15, "diameter": 40}, {"length": 15, "diameter": 50}, {"length": 25, "diameter": 42, "tolerance": "h7"}], "cross_holes": [{"step": 0, "diameter": 6}], "bores": [{"diameter": 16, "length": 22}]}, "features": [{"feature": "groove", "name": "G1", "type": "undercut", "step": 1}, {"feature": "keyway", "name": "K2", "step": 2, "length": 18}]}',
    '{"name": "S182", "part_no": "S-182", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 30, "diameter": 20, "tolerance": "h7"}, {"length": 25, "diameter": 25}, {"length": 15, "diameter": 30, "tolerance": "f7"}, {"length": 15, "diameter": 25}, {"length": 15, "diameter": 17, "tolerance": "m6"}, {"length": 20, "diameter": 12}]}, "features": [], "auto_precision": true}',
    '{"name": "F140", "part_no": "F-140", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 60, "height": 200}, "thickness": 15}, "features": [{"feature": "hole", "name": "PC", "type": "tapped", "size": "M6", "pattern": {"kind": "circular", "radius": 18, "count": 3, "start_angle": 0}}, {"feature": "hole", "name": "SL", "type": "slot", "size": "M6", "slot_length": 16, "slot_angle": 90, "positions": [[-21, 70]]}]}',
    '{"name": "F137", "part_no": "F-137", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 150, "height": 120}, "thickness": 30}, "features": [{"feature": "pocket", "name": "P", "face": "top", "depth": 15, "profile": {"shape": "rect", "width": 38, "height": 30, "center": [0, 0], "corner_radius": 3}}, {"feature": "hole", "name": "PC", "type": "tapped", "size": "M6", "pattern": {"kind": "circular", "radius": 36, "count": 4, "start_angle": 0}}, {"feature": "fillet", "name": "E1", "edges": "top_outer", "size": 1}], "datums": [{"name": "A", "target": "face:bottom"}], "tolerances": [{"type": "parallelism", "value": 0.02, "target": "face:top", "datums": ["A"]}], "roughness": [{"target": "face:top", "ra": 1.6}]}',
    '{"name": "F195", "part_no": "F-195", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 300, "height": 200}, "thickness": 8}, "features": [{"feature": "hole", "name": "H0", "type": "simple", "size": 8, "positions": [[-100, -50], [-100, 50], [100, -50], [100, 50]], "tolerance": "H7"}], "auto_precision": true}',
    '{"name": "F158", "part_no": "F-158", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 60, "height": 200}, "thickness": 30}, "features": [{"feature": "hole", "name": "H0", "type": "tapped", "size": "M5", "positions": [[-15, -85], [-15, 85], [15, -85], [15, 85]], "depth": 12}, {"feature": "hole", "name": "SL", "type": "slot", "size": "M6", "slot_length": 10, "slot_angle": 0, "positions": [[-21, 70]]}], "datums": [{"name": "A", "target": "face:bottom"}], "tolerances": [{"type": "parallelism", "value": 0.02, "target": "face:top", "datums": ["A"]}], "roughness": [{"target": "face:top", "ra": 1.6}]}',
    '{"name": "F117", "part_no": "F-117", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 80, "height": 200}, "thickness": 10}, "features": [{"feature": "hole", "name": "H0", "type": "simple", "size": 8, "positions": [[-20, 0], [20, 0]], "tolerance": "H7"}, {"feature": "hole", "name": "H1", "type": "tapped", "size": "M4", "positions": [[11, -2]], "depth": "through"}, {"feature": "hole", "name": "PC", "type": "clearance", "size": "M6", "pattern": {"kind": "circular", "radius": 24, "count": 6, "start_angle": 90}}, {"feature": "chamfer", "name": "E1", "edges": "top_outer", "size": 2}], "auto_precision": true}',
    '{"name": "F103", "part_no": "F-103", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 200, "height": 80}, "thickness": 30}, "features": [{"feature": "hole", "name": "H0", "type": "tapped", "size": "M10", "positions": [[-80, -20], [-80, 20], [80, -20], [80, 20]], "depth": "through"}, {"feature": "hole", "name": "H1", "type": "simple", "size": 10, "positions": [[79, 0]], "tolerance": "H7"}, {"feature": "hole", "name": "PC", "type": "tapped", "size": "M5", "pattern": {"kind": "circular", "radius": 24, "count": 4, "start_angle": 45}}, {"feature": "hole", "name": "SL", "type": "slot", "size": "M6", "slot_length": 10, "slot_angle": 0, "positions": [[-70, 28]]}, {"feature": "fillet", "name": "E1", "edges": "top_outer", "size": 5}], "auto_precision": true}',
    '{"name": "D0", "part_no": "D-0", "title": "齿轮", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 48.0}, "thickness": 15}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 20, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 6, "height": 4.8, "center": [0, 10.4]}}], "gear": {"module": 1.5, "teeth": 30}, "datums": [{"name": "A", "target": "hole:Bore"}], "tolerances": [{"type": "circular_runout", "value": 0.02, "target": "face:top", "datums": ["A"]}], "roughness": [{"target": "hole:Bore", "ra": 1.6}, {"target": "face:top", "ra": 3.2}]}',
    '{"name": "D137", "part_no": "D-137", "title": "齿轮", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 33.0}, "thickness": 20}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 20, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 6, "height": 4.8, "center": [0, 10.4]}}], "gear": {"module": 1.5, "teeth": 20}}',
    '{"name": "D1", "part_no": "D-1", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 80}, "thickness": 8}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 35, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "hole", "name": "PC", "type": "clearance", "size": "M8", "pattern": {"kind": "circular", "radius": 31, "count": 8, "start_angle": 30}}], "auto_precision": true}',
    '{"name": "D29", "part_no": "D-29", "title": "齿轮", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 105.0}, "thickness": 30}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 25, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 8, "height": 5.3, "center": [0, 13.15]}}, {"feature": "hole", "name": "PC", "type": "clearance", "size": "M5", "pattern": {"kind": "circular", "radius": 28, "count": 6, "start_angle": 45}}], "gear": {"module": 2.5, "teeth": 40}}',
    '{"name": "SM59", "part_no": "SM-59", "title": "测试钣金", "material": "SPCC", "category": "sheet_metal", "base": {"type": "sheet_metal", "profile": {"shape": "rect", "width": 300, "height": 40}, "thickness": 3, "flanges": [{"edge": "right", "length": 20}, {"edge": "front", "length": 15}]}, "features": [{"feature": "hole", "name": "H", "type": "clearance", "size": "M5", "positions": [[-140, -10], [-140, 10], [140, -10], [140, 10]]}]}',
    '{"name": "D50", "part_no": "D-50", "title": "齿轮", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 96}, "thickness": 30}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 20, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 6, "height": 4.8, "center": [0, 10.4]}}, {"feature": "hole", "name": "PC", "type": "simple", "size": 10, "pattern": {"kind": "circular", "radius": 21, "count": 8, "start_angle": 45}}, {"feature": "chamfer", "name": "C1", "edges": "top_outer", "size": 0.5}], "gear": {"module": 3, "teeth": 30}, "auto_precision": true}',
]


@pytest.mark.parametrize("js", SPECS)
def test_fuzz_layout_clean(js):
    p = resolve_part(PartSpec.model_validate(json.loads(js)))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    from cadmcp.detailing import view_overlaps, dim_line_overlaps
    assert view_overlaps(plan) == [] and dim_line_overlaps(plan) == []
    assert out["crossings"] == [] and out["collisions"] == []


ASM_SPECS = [
    '{"parts": [{"name": "PL0", "part_no": "PL-0", "title": "座板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 80, "height": 80}, "thickness": 15}, "features": [{"feature": "hole", "name": "Pin0", "type": "simple", "size": 20, "tolerance": "H7", "positions": [[-13, 0]]}, {"feature": "hole", "name": "Pin1", "type": "simple", "size": 10, "tolerance": "H7", "positions": [[13, 0]]}]}, {"name": "PN0_0", "part_no": "PN-0-0", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 35, "diameter": 20, "tolerance": "h6"}, {"length": 8, "diameter": 26}]}}, {"name": "PN0_1", "part_no": "PN-0-1", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 35, "diameter": 10, "tolerance": "k6"}, {"length": 8, "diameter": 16}]}}], "asm": {"name": "A0", "part_no": "A-0", "title": "测试组件", "components": [{"id": "plate", "source": "part:PL0"}, {"id": "pin0", "source": "part:PN0_0", "place": {"offset": [-13, 0, -5]}}, {"id": "pin1", "source": "part:PN0_1", "place": {"offset": [13, 0, -10]}}]}}',
    '{"parts": [{"name": "BS1", "part_no": "BS-1", "title": "轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 30, "diameter": 20, "tolerance": "k6"}, {"length": 10, "diameter": 27}]}}, {"name": "BH1", "part_no": "BH-1", "title": "轴承座板", "material": "HT200", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 150, "height": 120}, "thickness": 14}, "features": [{"feature": "hole", "name": "Seat", "type": "simple", "size": 47, "tolerance": "H7", "positions": [[0, 0]]}]}], "asm": {"name": "A1", "part_no": "A-1", "title": "测试组件", "components": [{"id": "shaft", "source": "part:BS1"}, {"id": "brg", "source": "lib:BRG-6204", "place": {"offset": [0, 0, 5]}}, {"id": "seat", "source": "part:BH1", "place": {"offset": [0, 0, 5]}}]}}',
    '{"parts": [{"name": "BS69", "part_no": "BS-69", "title": "轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 30, "diameter": 20, "tolerance": "k6"}, {"length": 10, "diameter": 27}]}}, {"name": "BH69", "part_no": "BH-69", "title": "轴承座板", "material": "HT200", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 120, "height": 100}, "thickness": 19}, "features": [{"feature": "hole", "name": "Seat", "type": "simple", "size": 47, "tolerance": "H7", "positions": [[0, 0]]}, {"feature": "hole", "name": "M6", "type": "tapped", "size": "M6", "depth": 12, "positions": [[-40.0, -30.0], [-40.0, 30.0], [40.0, -30.0], [40.0, 30.0]]}]}], "asm": {"name": "A69", "part_no": "A-69", "title": "测试组件", "components": [{"id": "shaft", "source": "part:BS69"}, {"id": "brg", "source": "lib:BRG-6204", "place": {"offset": [0, 0, 5]}}, {"id": "seat", "source": "part:BH69", "place": {"offset": [0, 0, 5]}}, {"id": "s0", "source": "lib:SHCS-M6x20", "place": {"offset": [-40.0, -30.0, 24]}}, {"id": "s1", "source": "lib:SHCS-M6x20", "place": {"offset": [-40.0, 30.0, 24]}}, {"id": "s2", "source": "lib:SHCS-M6x20", "place": {"offset": [40.0, -30.0, 24]}}, {"id": "s3", "source": "lib:SHCS-M6x20", "place": {"offset": [40.0, 30.0, 24]}}]}}',
    '{"parts": [{"name": "PL48", "part_no": "PL-48", "title": "座板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 80, "height": 100}, "thickness": 25}, "features": [{"feature": "hole", "name": "Pin0", "type": "simple", "size": 12, "tolerance": "H7", "positions": [[-20, 0]]}, {"feature": "hole", "name": "Pin1", "type": "simple", "size": 16, "tolerance": "H7", "positions": [[0, 0]]}, {"feature": "hole", "name": "Pin2", "type": "simple", "size": 20, "tolerance": "H7", "positions": [[20, 0]]}]}, {"name": "PN48_0", "part_no": "PN-48-0", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 35, "diameter": 12, "tolerance": "h6"}, {"length": 5, "diameter": 18}]}}, {"name": "PN48_1", "part_no": "PN-48-1", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 45, "diameter": 16, "tolerance": "h6"}, {"length": 5, "diameter": 22}]}}, {"name": "PN48_2", "part_no": "PN-48-2", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 35, "diameter": 20, "tolerance": "m6"}, {"length": 8, "diameter": 26}]}}], "asm": {"name": "A48", "part_no": "A-48", "title": "测试组件", "components": [{"id": "plate", "source": "part:PL48"}, {"id": "pin0", "source": "part:PN48_0", "place": {"offset": [-20, 0, -10]}}, {"id": "pin1", "source": "part:PN48_1", "place": {"offset": [0, 0, -5]}}, {"id": "pin2", "source": "part:PN48_2", "place": {"offset": [20, 0, -5]}}]}}',
    '{"parts": [{"name": "PL37", "part_no": "PL-37", "title": "座板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 80, "height": 100}, "thickness": 20}, "features": [{"feature": "hole", "name": "Pin0", "type": "simple", "size": 10, "tolerance": "H7", "positions": [[-20, 0]]}, {"feature": "hole", "name": "Pin1", "type": "simple", "size": 12, "tolerance": "H7", "positions": [[0, 0]]}, {"feature": "hole", "name": "Pin2", "type": "simple", "size": 20, "tolerance": "H7", "positions": [[20, 0]]}]}, {"name": "PN37_0", "part_no": "PN-37-0", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 30, "diameter": 10, "tolerance": "h6"}, {"length": 8, "diameter": 16}]}}, {"name": "PN37_1", "part_no": "PN-37-1", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 30, "diameter": 12, "tolerance": "m6"}, {"length": 8, "diameter": 18}]}}, {"name": "PN37_2", "part_no": "PN-37-2", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 30, "diameter": 20, "tolerance": "h6"}, {"length": 5, "diameter": 26}]}}], "asm": {"name": "A37", "part_no": "A-37", "title": "测试组件", "components": [{"id": "plate", "source": "part:PL37"}, {"id": "pin0", "source": "part:PN37_0", "place": {"offset": [-20, 0, -5]}}, {"id": "pin1", "source": "part:PN37_1", "place": {"offset": [0, 0, -10]}}, {"id": "pin2", "source": "part:PN37_2", "place": {"offset": [20, 0, -5]}}]}}',
    '{"parts": [{"name": "PL80", "part_no": "PL-80", "title": "座板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 100}, "thickness": 20}, "features": [{"feature": "hole", "name": "Pin0", "type": "simple", "size": 10, "tolerance": "H7", "positions": [[-25, 0]]}, {"feature": "hole", "name": "Pin1", "type": "simple", "size": 20, "tolerance": "H7", "positions": [[0, 0]]}, {"feature": "hole", "name": "Pin2", "type": "simple", "size": 12, "tolerance": "H7", "positions": [[25, 0]]}]}, {"name": "PN80_0", "part_no": "PN-80-0", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 30, "diameter": 10, "tolerance": "k6"}, {"length": 8, "diameter": 16}]}}, {"name": "PN80_1", "part_no": "PN-80-1", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 40, "diameter": 20, "tolerance": "k6"}, {"length": 5, "diameter": 26}]}}, {"name": "PN80_2", "part_no": "PN-80-2", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 40, "diameter": 12, "tolerance": "k6"}, {"length": 8, "diameter": 18}]}}], "asm": {"name": "A80", "part_no": "A-80", "title": "测试组件", "components": [{"id": "plate", "source": "part:PL80"}, {"id": "pin0", "source": "part:PN80_0", "place": {"offset": [-25, 0, -10]}}, {"id": "pin1", "source": "part:PN80_1", "place": {"offset": [0, 0, -10]}}, {"id": "pin2", "source": "part:PN80_2", "place": {"offset": [25, 0, -5]}}]}}',
    '{"parts": [{"name": "PL142", "part_no": "PL-142", "title": "座板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 100, "height": 100}, "thickness": 25}, "features": [{"feature": "hole", "name": "Pin0", "type": "simple", "size": 16, "tolerance": "H7", "positions": [[-25, 0]]}, {"feature": "hole", "name": "Pin1", "type": "simple", "size": 10, "tolerance": "H7", "positions": [[0, 0]]}, {"feature": "hole", "name": "Pin2", "type": "simple", "size": 16, "tolerance": "H7", "positions": [[25, 0]]}]}, {"name": "PN142_0", "part_no": "PN-142-0", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 45, "diameter": 16, "tolerance": "m6"}, {"length": 8, "diameter": 22}]}}, {"name": "PN142_1", "part_no": "PN-142-1", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 45, "diameter": 10, "tolerance": "k6"}, {"length": 8, "diameter": 16}]}}, {"name": "PN142_2", "part_no": "PN-142-2", "title": "销", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 35, "diameter": 16, "tolerance": "h6"}, {"length": 8, "diameter": 22}]}}], "asm": {"name": "A142", "part_no": "A-142", "title": "测试组件", "components": [{"id": "plate", "source": "part:PL142"}, {"id": "pin0", "source": "part:PN142_0", "place": {"offset": [-25, 0, -10]}}, {"id": "pin1", "source": "part:PN142_1", "place": {"offset": [0, 0, -10]}}, {"id": "pin2", "source": "part:PN142_2", "place": {"offset": [25, 0, -5]}}]}}',
]


@pytest.mark.parametrize("js", ASM_SPECS)
def test_fuzz_asm_layout_clean(js):
    """装配图：薄座板小比例时配合代号与总体尺寸相撞（总体尺寸外移 / A3 放大一档）；就近一侧引出。"""
    import tempfile

    from cadmcp.detailing import plan_assembly_drawing
    from cadmcp.gateway.service import CadService
    from cadmcp.ir import AssemblySpec
    d = json.loads(js)
    svc = CadService.from_config(None, None, tempfile.mkdtemp())
    svc.change_begin("F")
    for p_ in d["parts"]:
        svc.build(PartSpec.model_validate(p_))
    svc.build(AssemblySpec.model_validate(d["asm"]))
    a = svc._models()[d["asm"]["name"]].resolved
    plan = plan_assembly_drawing(DrawingSpec(model=d["asm"]["name"]), a)
    _, out = render(plan, a)
    assert out["crossings"] == [] and out["collisions"] == []
    from cadmcp.detailing import view_overlaps, dim_line_overlaps
    assert view_overlaps(plan) == [] and dim_line_overlaps(plan) == []
    W = plan.sheet_size[0]  # 轴测图不进右侧明细表一栏
    top = 5 + 56 + 12 + 5 * len(plan.notes) + (7 * (len(plan.bom) + 1) if plan.bom else 0)
    for v in plan.views:
        if v.type == "iso":
            assert v.origin_on_sheet[0] + v.size_mm[0] / 2 <= W - 185 or v.origin_on_sheet[1] - v.size_mm[1] / 2 >= top


def test_scale_label_keeps_decimal():
    from cadmcp.detailing import scale_label
    assert scale_label(0.4) == "1:2.5" and scale_label(0.25) == "1:4" and scale_label(2.5) == "2.5:1"


def test_asm_iso_draws_revolve_parts_as_cylinders():
    """装配轴测图：销按回转段画成圆柱（椭圆端面），不是方盒子；穿在板里的部分不画。"""
    import tempfile

    from cadmcp.detailing import plan_assembly_drawing
    from cadmcp.gateway.service import CadService
    from cadmcp.ir import AssemblySpec
    d = json.loads(ASM_SPECS[0])
    svc = CadService.from_config(None, None, tempfile.mkdtemp())
    svc.change_begin("F")
    for p_ in d["parts"]:
        svc.build(PartSpec.model_validate(p_))
    svc.build(AssemblySpec.model_validate(d["asm"]))
    a = svc._models()[d["asm"]["name"]].resolved
    plan = plan_assembly_drawing(DrawingSpec(model=d["asm"]["name"]), a)
    svg, _ = render(plan, a)
    big = [x for x in svg.split("<polygon")[1:] if "fill='white'" in x and x.split("'")[1].count(",") >= 30]
    assert len(big) >= 4  # 两个销 × (头部/杆部轮廓 + 端面椭圆)


def test_short_step_keeps_deviations():
    """短轴段放不下带偏差的直径文字：偏差照样写全（车间按数值加工检验），文字伸出轮廓并越过上方尺寸行。"""
    spec = json.loads('{"name": "S13", "part_no": "S-13", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 25, "diameter": 27, "tolerance": "m6"}, {"length": 50, "diameter": 30, "tolerance": "js6"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 18}, {"feature": "keyway", "name": "K1", "step": 1, "length": 36}]}')
    p = resolve_part(PartSpec.model_validate(spec))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    d0 = next(d for d in plan.dims if d.ref == "step0_dia")
    assert d0.text == "Φ27m6(+0.021/+0.008)"
    over = d0.extra["over_at"]
    rows = [d.extra["sheet_pos"][1] for d in plan.dims if d.view == "front" and (d.extra or {}).get("orient") == "h"]
    assert over > max(y for y in rows if y < over)  # 在上方尺寸行之上


@pytest.mark.parametrize("js", SPECS)
def test_fuzz_specs_compile_both_adapters(js):
    """排布回归样例同时走 SolidWorks / Creo 编译（零件 + 工程图），防止规划层坐标改动弄坏适配器翻译。"""
    from cadmcp.adapters.creo import compile as CC, drawing as CD
    from cadmcp.adapters.solidworks import compile as SW
    from cadmcp.errors import CadError
    spec = PartSpec.model_validate(json.loads(js))
    p = resolve_part(spec)
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    assert SW.compile_part(spec, p) and SW.compile_drawing(plan, "m.sldprt")
    assert CD.compile_drawing(plan, "m.prt")
    try:
        assert CC.compile_part_tk(spec, p)
    except CadError as e:  # Creo TOOLKIT 首期不支持钣金/焊接件（文档已注明）
        assert e.code == "CAPABILITY_UNSUPPORTED" and json.loads(js)["base"]["type"] in ("sheet_metal", "weldment")


def test_short_shaft_tight_groove_enlarges():
    """短轴上挡圈槽紧挨轴肩，定位尺寸 6.85 在 1:1 下写不进两界线之间：A4 放得下 2:1 时放大画（不是默认 1:1）。"""
    p = resolve_part(PartSpec.model_validate(json.loads('{"name": "S18", "part_no": "S-18", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 10, "diameter": 47, "tolerance": "f7"}, {"length": 10, "diameter": 50, "tolerance": "js6"}], "center_holes": {"type": "B"}}, "features": [{"feature": "groove", "name": "G1", "type": "circlip", "step": 1}]}')))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    assert plan.scale == 2.0 and plan.sheet == "A4"
    p2 = resolve_part(PartSpec.model_validate(json.loads('{"name": "S18", "part_no": "S-18", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 10, "diameter": 47, "tolerance": "f7"}, {"length": 10, "diameter": 50, "tolerance": "js6"}], "center_holes": {"type": "B"}}, "features": [{"feature": "groove", "name": "G1", "type": "circlip", "step": 1}]}')))
    plan2 = plan_part_drawing(DrawingSpec(model=p2.name, sheet="A2"), p2)  # 指定大图幅：不因此放大
    assert plan2.scale == 1.0


def test_short_dim_text_side_reaches_cad():
    """放不下的短尺寸数字：规划层定下 text_x（预览与 CAD 共用），SW AddDimension2 / Creo 放置点的 x 取 text_x。"""
    from cadmcp.adapters.creo import drawing as CD
    from cadmcp.adapters.solidworks import compile as SW
    spec = json.loads('{"name": "S25", "part_no": "S-25", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 20, "diameter": 55}, {"length": 80, "diameter": 52, "tolerance": "k6"}, {"length": 50, "diameter": 49, "tolerance": "m6"}, {"length": 50, "diameter": 46}, {"length": 25, "diameter": 36, "tolerance": "f7"}, {"length": 20, "diameter": 31}]}, "features": [{"feature": "keyway", "name": "K3", "step": 3, "length": 36}, {"feature": "keyway", "name": "K4", "step": 4, "length": 18}]}')
    p = resolve_part(PartSpec.model_validate(spec))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    d = next(d for d in plan.dims if d.ref == "K4_pos")  # 3.5：键槽到轴肩，写不进两界线之间
    xa, xb = sorted(q[0] for q in d.extra["sheet_pts"])
    tx = d.extra["text_x"]
    assert tx > xb or tx < xa  # 写在界线外
    sw = next(o for o in SW.compile_drawing(plan, "m.sldprt") if o.op == "shaft_dimension" and o.args["ref"] == "K4_pos")
    assert sw.args["pos"][0] == tx and sw.args["pos"][1] == d.extra["sheet_pos"][1]
    cr = [o for o in CD.tk_detail_ops(plan) if o.args.get("p1")]  # Creo TOOLKIT 逐项路径
    assert any(o.args["at"] == CD._xy((tx, d.extra["sheet_pos"][1])) for o in cr)


def test_thin_plate_thickness_text_outside_reaches_cad():
    """板厚 3 的竖直总体尺寸写不进两界线之间：规划层记 text_y（下端界线之外，同预览），SW / Creo 放置点用它。"""
    from cadmcp.adapters.creo import drawing as CD
    from cadmcp.adapters.solidworks import compile as SW
    spec = json.loads('{"name": "T1", "part_no": "T-1", "title": "薄板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 120, "height": 80}, "thickness": 3}, "features": [{"feature": "hole", "name": "H", "type": "simple", "size": 8, "positions": [[-40, 0], [40, 0]]}]}')
    p = resolve_part(PartSpec.model_validate(spec))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    d = next(d for d in plan.dims if d.kind == "linear" and d.view == "front" and d.axis == "z")
    ys = sorted(q[1] for q in d.extra["sheet_pts"])
    assert d.extra["text_y"] < ys[0]
    sw = next(o for o in SW.compile_drawing(plan, "m.sldprt") if o.op == "overall_dimension" and o.args["ref"] == d.ref)
    assert tuple(sw.args["pos"]) == (d.extra["sheet_pos"][0], d.extra["text_y"])
    assert any(o.args.get("at") == CD._xy((d.extra["sheet_pos"][0], d.extra["text_y"])) for o in CD.tk_detail_ops(plan))


def test_crowded_circlip_goes_to_detail_view():
    """挡圈槽定位尺寸在主视图写不下：改用局部放大图，槽宽/槽深/定位尺寸注在放大图内（带选边点，SW/Creo 都能标）；
    主视图只留标准号引出，不再注定位尺寸。"""
    from cadmcp.adapters.creo import drawing as CD
    from cadmcp.adapters.solidworks import compile as SW
    spec = json.loads('{"name": "S24", "part_no": "S-24", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 10, "diameter": 47}, {"length": 80, "diameter": 55, "tolerance": "js6"}, {"length": 50, "diameter": 60, "tolerance": "k6"}, {"length": 10, "diameter": 52, "tolerance": "f7"}]}, "features": [{"feature": "keyway", "name": "K2", "step": 2, "length": 36}, {"feature": "groove", "name": "G3", "type": "circlip", "step": 3}]}')
    p = resolve_part(PartSpec.model_validate(spec))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    det = [v for v in plan.views if v.type == "detail"]
    assert len(det) == 1 and det[0].target == "G3"
    refs = {d.ref for d in plan.dims if d.view == "detail"}
    assert refs == {"G3_w", "G3_h", "G3_pos"}
    assert not any(d.view == "front" and d.ref == "G3_pos" for d in plan.dims)
    assert any(d.view == "front" and d.kind == "callout" and d.ref == "G3" for d in plan.dims)
    assert all(d.extra.get("pick_pts") for d in plan.dims if d.view == "detail")
    sw = SW.compile_drawing(plan, "m.sldprt")
    assert sum(1 for o in sw if o.op == "shaft_dimension" and str(o.args.get("view", "")).startswith("detail:")) == 3
    vw = CD.detail_view_name(det[0].label)
    cr = CD.tk_detail_ops(plan)
    assert sum(1 for o in cr if o.op == "tk.drw.dim" and o.args.get("view") == vw) == 3


def test_crowded_gtol_short_shaft_enlarges():
    """10 mm 轴承位上要放圆柱度 + 轴肩跳动等多个框格，1:1 排不开（会重叠）：放大到 2:1，框格不重叠。"""
    spec = json.loads('{"name": "S44", "part_no": "S-44", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 10, "diameter": 30, "tolerance": "h7"}, {"length": 60, "diameter": 25}, {"length": 15, "diameter": 20, "tolerance": "h7"}, {"length": 10, "diameter": 15, "tolerance": "m6"}, {"length": 10, "diameter": 12}]}, "features": [{"feature": "groove", "name": "G1", "type": "grinding", "step": 1}, {"feature": "groove", "name": "G3", "type": "grinding", "step": 3}], "auto_precision": true}')
    p = resolve_part(PartSpec.model_validate(spec))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    assert plan.scale == 2.0
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


def test_bore_ra_on_dim_line():
    """孔是基准、孔小：孔径改引出标注（用户确认），内孔 Ra 接在引出折线上、孔径文字之后（尖端在折线上，不转），
    SW / Creo 都按自由放置下发。"""
    from cadmcp.adapters.creo import drawing as CD
    from cadmcp.adapters.solidworks import compile as SW
    p = resolve_part(PartSpec.model_validate(json.loads('{"name": "S236", "part_no": "S-236", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 25, "diameter": 30, "tolerance": "f7"}, {"length": 60, "diameter": 25, "tolerance": "js6"}], "bores": [{"diameter": 12, "tolerance": "H7"}]}, "features": [], "auto_precision": true}')))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    ra = next(d for d in plan.dims if d.ref == "ra:bore:0")
    dim = next(d for d in plan.dims if d.ref == "bore0_dia")
    lead = dim.extra["dia_leader"]
    assert ra.extra["on_leader"] == "bore0_dia" and "rot" not in ra.extra
    tx, ty = ra.extra["sheet_at"]
    assert ty == lead["elbow"][1] and lead["text_at"][0] + 10 < tx < max(lead["elbow"][0], lead["end"][0])
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []
    sw = next(o for o in SW.compile_drawing(plan, "m.sldprt") if o.op == "surface_finish" and o.args["ref"] == "ra:bore:0")
    assert sw.args["at"] is None and sw.args["leader"] is False
    cr = [o for o in CD.tk_detail_ops(plan) if o.op == "tk.drw.surface_finish" and o.ref == "ra:bore:0"]
    assert len(cr) == 1 and cr[0].args["at"] is None


def test_blind_bore_depth_not_collinear_with_top_row():
    """盲孔深度尺寸与上方键槽/环槽定位尺寸区间重叠时放到低一道（不共线重叠，高过剖切字母）。"""
    spec = '{"name": "S198", "part_no": "S-198", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 40, "diameter": 35, "tolerance": "m6"}, {"length": 60, "diameter": 40}, {"length": 80, "diameter": 35, "tolerance": "js6"}, {"length": 20, "diameter": 27}, {"length": 25, "diameter": 24}, {"length": 40, "diameter": 21}], "bores": [{"diameter": 8, "length": 106, "tolerance": "H7"}]}, "features": [{"feature": "groove", "name": "G0", "type": "undercut", "step": 0}, {"feature": "keyway", "name": "K1", "step": 1, "length": 45}, {"feature": "keyway", "name": "K2", "step": 2, "length": 56}, {"feature": "groove", "name": "G3", "type": "grinding", "step": 3}, {"feature": "groove", "name": "G4", "type": "undercut", "step": 4}, {"feature": "keyway", "name": "K5", "step": 5, "length": 28}]}'
    p = resolve_part(PartSpec.model_validate(json.loads(spec)))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    hs = [(round(d.extra["sheet_pos"][1], 1), *sorted(q[0] for q in d.extra["sheet_pts"]), d.ref) for d in plan.dims
          if d.view == "front" and d.kind == "linear" and (d.extra or {}).get("orient") == "h" and "sheet_pts" in d.extra]
    assert not [(a[3], b[3]) for k, a in enumerate(hs) for b in hs[k + 1:]
                if a[0] == b[0] and a[1] < b[2] - 0.5 and b[1] < a[2] - 0.5]
    bd = next(d for d in plan.dims if d.ref.endswith("_depth"))
    assert bd.extra.get("track") == 1


def test_shaft_datum_aligned_with_dia_line_and_cut_z():
    """轴段基准与直径尺寸线对齐（基准为轴线）；剖切位置写入 ViewPlan.cut_z，SW/Creo 共用。"""
    spec = {"name": "S", "part_no": "S", "title": "轴", "material": "45#",
            "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 30, "diameter": 30, "tolerance": "k6"},
                                                              {"length": 40, "diameter": 36},
                                                              {"length": 30, "diameter": 30, "tolerance": "k6"}]},
            "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 28}], "auto_precision": True}
    p = resolve_part(PartSpec.model_validate(spec))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    dias = {d.ref: d.extra["sheet_pts"][0][0] for d in plan.dims if d.kind == "diameter" and d.ref.startswith("step")}
    dts = [d for d in plan.dims if d.kind == "datum" and d.view == "front"]
    assert dts
    for d in dts:
        i = int(next(x["target"] for x in p.datums if x["name"] == d.text)[5:])
        assert abs(d.extra["sheet_at"][0] - dias[f"step{i}_dia"]) < 0.01
    sec = [v for v in plan.views if v.type == "section"]
    assert sec and sec[0].cut_z is not None
    from cadmcp.adapters.creo.drawing import shaft_section_z
    assert shaft_section_z(plan, sec[0]) == sec[0].cut_z


def test_short_bearing_seat_enlarges():
    """10 mm 轴承位：圆柱度框格引线、轴肩跳动引线、伸出的直径文字在 1:1 下挤不开 → 放大画（短轴放得下）。"""
    p = resolve_part(PartSpec.model_validate(json.loads('{"name": "S214", "part_no": "S-214", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 60, "diameter": 55, "tolerance": "h7"}, {"length": 10, "diameter": 47, "tolerance": "k6"}], "end_holes": [{"side": "end", "size": "M16", "depth": 24}]}, "features": [], "auto_precision": true}')))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    assert plan.scale > 1.0
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


def test_shaft_ra_on_dia_line_when_no_room():
    """短轴段上方、下方都放不下 Ra、直径文字向上伸出：Ra 标在直径尺寸线延长线上（转 90° 接在文字后，同内孔）。"""
    p = resolve_part(PartSpec.model_validate(json.loads('{"name": "S174", "part_no": "S-174", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 50, "diameter": 25, "tolerance": "h7"}, {"length": 15, "diameter": 30}, {"length": 20, "diameter": 22, "tolerance": "h7"}], "cross_holes": [{"step": 2, "diameter": 8}]}, "features": [], "auto_precision": true}')))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    ra = [d for d in plan.dims if d.kind == "roughness" and (d.extra or {}).get("on_dim", "").startswith("step")]
    assert ra and ra[0].extra["rot"] == 90
    dia = next(d for d in plan.dims if d.ref == ra[0].extra["on_dim"])
    assert abs(ra[0].extra["sheet_at"][0] - dia.extra["sheet_pts"][0][0]) < 0.01
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


def test_gear_flank_ra_left_when_right_blocked():
    """齿段右邻轴段比分度圆粗：齿面 Ra 改标在左端外的分度线延长线上（GB/T 4459.2），延长线坐标规划层给出，SW/Creo 画细点画线。"""
    p = resolve_part(PartSpec.model_validate(json.loads('{"name": "S89", "part_no": "S-89", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 40, "diameter": 36}, {"length": 80, "diameter": 45, "tolerance": "m6"}]}, "features": [{"feature": "groove", "name": "G1", "type": "undercut", "step": 1}, {"feature": "gear", "name": "Z0", "step": 0, "module": 2, "teeth": 16}]}')))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    ra = next(d for d in plan.dims if d.ref.startswith("ra:flank:"))
    (xe, _), (xt, _) = ra.extra["ext_pts"]
    assert xt < xe  # 在齿段左侧
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []
    from cadmcp.adapters.solidworks import compile as SW
    ops = SW.compile_drawing(plan, "m.sldprt")
    assert any(o.op == "view_line" and o.args.get("ref", "").endswith(":ext") for o in ops)


def test_gear_shaft_pitch_root_lines_broken_at_text():
    """齿轮轴：分度线/齿根线由规划层给出（非模型几何），穿过直径文字处断开（GB/T 4458.4）；SW/Creo 都画出。"""
    p = resolve_part(PartSpec.model_validate(json.loads('{"name": "S50", "part_no": "S-50", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 80, "diameter": 25, "tolerance": "k6"}, {"length": 40, "diameter": 30, "tolerance": "k6"}, {"length": 30, "diameter": 25}, {"length": 20, "diameter": 20}, {"length": 10, "diameter": 15, "tolerance": "k6"}, {"length": 20, "diameter": 28}], "center_holes": {"type": "B"}, "shoulder_fillet": 1.5}, "features": [{"feature": "groove", "name": "G0", "type": "circlip", "step": 0}, {"feature": "keyway", "name": "K2", "step": 2, "length": 22}, {"feature": "gear", "name": "Z5", "step": 5, "module": 2, "teeth": 12}]}')))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    pitch = [ln for ln in plan.lines if ln["ref"].endswith(":pitch")]
    root = [ln for ln in plan.lines if ln["ref"].endswith(":root")]
    assert len(pitch) >= 2 and len(root) >= 2  # 两侧各一条；压直径文字处断开（文字在轴线上方后多半不再相交）
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []
    from cadmcp.adapters.solidworks import compile as SW
    ops = SW.compile_drawing(plan, "m.sldprt")
    assert sum(o.op == "view_line" and o.args["ref"].endswith((":pitch", ":root")) for o in ops) == len(plan.lines)
    from cadmcp.adapters.creo import drawing as CD
    cops = CD.compile_drawing(plan, "m.prt", toolkit=True)
    assert sum(o.op == "tk.drw.line" and "齿轮段" in o.why for o in cops) == len(plan.lines)


def test_vertical_cross_hole_pos_measured_to_axis():
    """竖直横孔定位尺寸：规划坐标量到孔轴线（与预览一致，数字不被孔中心线穿过）；原生选边点 pick_pts 仍取左孔壁。"""
    p = resolve_part(PartSpec.model_validate(json.loads('{"name": "S136", "part_no": "S-136", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 30, "diameter": 17, "tolerance": "js6"}, {"length": 40, "diameter": 20}, {"length": 80, "diameter": 25}, {"length": 15, "diameter": 35}, {"length": 40, "diameter": 27}, {"length": 80, "diameter": 22, "tolerance": "js6"}], "cross_holes": [{"step": 3, "diameter": 5, "tolerance": "H7", "direction": "vertical"}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 22}, {"feature": "groove", "name": "G5", "type": "circlip", "step": 5}]}')))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    d = next(d for d in plan.dims if d.ref == "XH1_pos")
    h = p.cross_holes[0]
    (xa, _), (xb, _) = d.extra["sheet_pts"]
    assert abs((xb - xa) / plan.scale - d.value) < 0.02
    assert abs(d.extra["pick_pts"][1][0] - (xb - h["hole"] / 2 * plan.scale)) < 0.02
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []
    from cadmcp.adapters.solidworks import compile as SW
    op = next(o for o in SW.compile_drawing(plan, "m.sldprt") if o.args.get("ref") == "XH1_pos")
    assert op.args["pts"] == d.extra["pick_pts"]


def test_keyway_cut_moves_off_gear_flank_ra():
    """齿面 Ra 与键槽剖切符号不相压：剖切位置（cut_z，预览/SW/Creo 共用）可在平直段内让开 Ra 符号。"""
    p = resolve_part(PartSpec.model_validate(json.loads('{"name": "S239", "part_no": "S-239", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 60, "diameter": 34.5}, {"length": 50, "diameter": 30, "tolerance": "m6"}, {"length": 10, "diameter": 22, "tolerance": "h7"}, {"length": 20, "diameter": 12, "tolerance": "h7"}], "center_holes": {"type": "B"}}, "features": [{"feature": "keyway", "name": "K1", "step": 1, "length": 36, "offset": 2}, {"feature": "groove", "name": "G3", "type": "circlip", "step": 3}, {"feature": "gear", "name": "Z0", "step": 0, "module": 1.5, "teeth": 21}]}')))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    kw = next(f for f in p.shaft_features if f["kind"] == "keyway")
    sec = next(v for v in plan.views if v.type == "section")
    from cadmcp.detailing import gear_flank_ra_zone
    a, b = gear_flank_ra_zone(p, next(f for f in p.shaft_features if f["kind"] == "gear"), plan.scale)
    assert not a < sec.cut_z < b
    assert kw["z0"] + kw["width"] / 2 <= sec.cut_z <= kw["z1"] - kw["width"] / 2
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


def test_gear_flank_ra_on_pitch_line_inside_when_ext_blocked():
    """齿面 Ra 两侧分度线延长线都被更粗的轴段挡住：符号尖端直接落在齿段内的分度线上（GB/T 4459.2 注在分度线上），无延长线。"""
    p = resolve_part(PartSpec.model_validate(json.loads('{"name": "S194", "part_no": "S-194", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0, "steps": [{"length": 20, "diameter": 47}, {"length": 80, "diameter": 52.5}, {"length": 50, "diameter": 60}, {"length": 80, "diameter": 55}, {"length": 30, "diameter": 50, "tolerance": "f7"}, {"length": 10, "diameter": 45, "tolerance": "js6"}], "center_holes": {"type": "B"}, "shoulder_fillet": 1}, "features": [{"feature": "gear", "name": "Z1", "step": 1, "module": 2.5, "teeth": 19}]}')))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    f = next(f for f in p.shaft_features if f["kind"] == "gear")
    d = next(d for d in plan.dims if d.ref.startswith("ra:flank:"))
    assert "ext_z" not in d.extra and "ext_pts" not in d.extra
    assert f["z0"] < d.at[0] < f["z1"] and abs(d.at[1] - f["pd"] / 2) < 1e-9
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


def test_gear_dia_line_leaves_room_for_inside_flank_ra():
    """齿轮段夹在更粗的轴段之间（两端外延长线都不通）：直径尺寸线让出齿段左部，齿面 Ra 标在段内分度线上。"""
    from cadmcp.detailing import flank_inside_reserve, shaft_dia_z
    p = resolve_part(PartSpec.model_validate(json.loads('{"name": "S4", "part_no": "S-4", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 50, "diameter": 45}, {"length": 40, "diameter": 50}, {"length": 30, "diameter": 60}]}, "features": [{"feature": "gear", "name": "Z1", "step": 1, "module": 2, "teeth": 23}]}')))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    f = next(f for f in p.shaft_features if f["kind"] == "gear")
    a, b = flank_inside_reserve(p, f["step"], plan.scale)
    assert not a <= shaft_dia_z(p, f["step"], plan.scale) <= b
    d = next(d for d in plan.dims if d.ref.startswith("ra:flank:"))
    assert "ext_z" not in d.extra and f["z0"] < d.at[0] < f["z1"]
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


def test_gear_flank_ra_leader_to_pitch_line():
    """短齿轮段夹在更粗的轴段之间（两端外延长线被挡、段内放不下）：齿面 Ra 改用带箭头引线指向齿段内分度线，
    符号立在水平折线上（GB/T 131）；SW/Creo 按规划层线段画引线（含箭头填充线），符号自由放置。"""
    p = resolve_part(PartSpec.model_validate(json.loads('{"name": "S103", "part_no": "S-103", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 15, "diameter": 25, "tolerance": "h7"}, {"length": 20, "diameter": 30.0}, {"length": 60, "diameter": 40}, {"length": 60, "diameter": 45}, {"length": 10, "diameter": 40, "tolerance": "m6"}]}, "features": [{"feature": "groove", "name": "G0", "type": "undercut", "step": 0}, {"feature": "groove", "name": "G2", "type": "circlip", "step": 2}, {"feature": "gear", "name": "Z1", "step": 1, "module": 1.5, "teeth": 18}]}')))
    from cadmcp.detailing import _plan_shaft_drawing
    # 按参数表预留列宽的排法（1:1）：不预留时放大到 2:1、引线不再需要，plan_part_drawing 取后者
    plan = _plan_shaft_drawing(DrawingSpec(model=p.name), p)
    f = next(f for f in p.shaft_features if f["kind"] == "gear")
    d = next(d for d in plan.dims if d.ref.startswith("ra:flank:"))
    (ax, ay), (bx, by), (cx, cy) = d.extra["leader_pts"]
    fv = next(v for v in plan.views if v.type == "front")
    assert abs(abs(ay - fv.origin_on_sheet[1]) - f["pd"] / 2 * plan.scale) < 0.02  # 箭头在分度线上
    assert abs(by - cy) < 1e-9 and d.extra["sheet_at"][1] == by and "ext_pts" not in d.extra
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []
    from cadmcp.adapters.solidworks import compile as SW
    ops = SW.compile_drawing(plan, "m.sldprt")
    assert sum(o.op == "view_line" and ":leader" in o.args.get("ref", "") for o in ops) == len(d.extra["leader_segs"])
    sf = next(o for o in ops if o.op == "surface_finish" and o.args["ref"] == d.ref)
    assert sf.args["at"] is None and sf.args["leader"] is False
    from cadmcp.adapters.creo import drawing as CD
    cops = CD.compile_drawing(plan, "m.prt", toolkit=True)
    assert sum(o.op == "tk.drw.line" and "引线指向分度线" in o.why for o in cops) == len(d.extra["leader_segs"])


@pytest.mark.parametrize("js", ['{"name": "F20", "part_no": "F-20", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 200, "height": 120}, "thickness": 30}, "features": [{"feature": "hole", "name": "H0", "type": "tapped", "size": "M5", "positions": [[-70, 0], [70, 0]], "depth": 12}, {"feature": "hole", "name": "H1", "type": "clearance", "size": "M5", "positions": [[-70, -30], [-70, 30], [70, -30], [70, 30]]}, {"feature": "pocket", "name": "P", "face": "top", "depth": 15, "profile": {"shape": "rect", "width": 50, "height": 30, "center": [0, 0], "corner_radius": 3}}], "datums": [{"name": "A", "target": "face:bottom"}], "tolerances": [{"type": "parallelism", "value": 0.02, "target": "face:top", "datums": ["A"]}], "roughness": [{"target": "face:top", "ra": 1.6}]}', '{"name": "F12", "part_no": "F-12", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 80, "height": 200}, "thickness": 15}, "features": [{"feature": "hole", "name": "H0", "type": "countersink", "size": "M4", "positions": [[-20, -80], [-20, 80], [20, -80], [20, 80]]}], "datums": [{"name": "A", "target": "face:bottom"}], "tolerances": [{"type": "parallelism", "value": 0.02, "target": "face:top", "datums": ["A"]}], "roughness": [{"target": "face:top", "ra": 1.6}]}'])
def test_plate_face_ra_slides_off_title_and_leader(js):
    """板件顶面 Ra（面积聚成边线）压到剖视图标题或框格引线时，沿同一边线的实体段滑开；sheet_at 仍在边线上。"""
    from cadmcp.detailing import _face_anchor
    p = resolve_part(PartSpec.model_validate(json.loads(js)))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    d = next(d for d in plan.dims if d.ref == "ra:face:top")
    v = next(v for v in plan.views if v.type == d.view)
    y_edge = _face_anchor("top", [v], p.bbox, "roughness", p)[1][1]
    assert abs(d.at[1] - y_edge) < 1e-9
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


def test_crossings_include_circles():
    """压字检查包含实线圆：圆周穿过文字框算压字；文字整个在圆内/圆外不算；点画线圆（分度圆、节圆）不算。"""
    from cadmcp.render_svg import _Svg
    s = _Svg(100, 100)
    s.text(10, 50, "Φ20", 3.5)
    s.circle(10, 40, 11.0)  # 圆周穿过文字
    assert s.crossings() == ["Φ20"]
    s = _Svg(100, 100)
    s.text(10, 50, "Φ20", 3.5)
    s.circle(12, 51, 30.0)  # 文字整个在圆内
    s.circle(80, 80, 5.0)  # 远处
    s.circle(10, 40, 11.0, dash="4,1,1,1")  # 点画线圆
    assert s.crossings() == []


AXIS_BREAK = {"name": "S247", "part_no": "S-247", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1.5, "steps": [{"length": 60, "diameter": 55}, {"length": 10, "diameter": 45, "tolerance": "js6"}, {"length": 15, "diameter": 35, "tolerance": "h7"}, {"length": 20, "diameter": 32}, {"length": 10, "diameter": 24}], "end_holes": [{"side": "end", "size": "M8", "depth": 12}]}, "features": [{"feature": "keyway", "name": "K0", "step": 0, "length": 45}, {"feature": "groove", "name": "G4", "type": "grinding", "step": 4}], "auto_precision": True}


def test_crowded_bearing_dia_centered_axis_broken():
    """短轴承位上方是框格行、直径文字（偏差写全）在轴线上方写不下：文字居中写在轮廓内，轴线在文字处断开
    （用户确认）；其余轴段文字在轴线上方。预览、SW 分段中心线共用 plan.shaft_axis。"""
    from cadmcp.adapters.solidworks.compile import compile_drawing
    from cadmcp.detailing import dia_text_center, shaft_axis_gaps, shaft_dia_axis_break, text_width
    p = resolve_part(PartSpec.model_validate(AXIS_BREAK))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    sc, cy = plan.scale, plan.views[0].origin_on_sheet[1]
    brk = [j for j in range(len(p.shaft_steps)) if shaft_dia_axis_break(p, j, sc)]
    assert 1 in brk and 0 not in brk
    gaps = shaft_axis_gaps(p, plan.views[0])
    assert len(gaps) == len(brk) and len(plan.shaft_axis) == len(gaps) + 1
    for d in plan.dims:
        if d.ref.startswith("step") and d.kind == "diameter":
            j = int(d.ref[4:].split("_")[0])
            y = d.extra["sheet_pos"][1]
            if j in brk:
                assert y == pytest.approx(cy, abs=0.01) and "over_at" not in d.extra
                x = d.extra["sheet_pts"][0][0]
                assert any(a < x - 1 and x < b for a, b in gaps) or any(a <= x - 4.5 and x - 1 <= b for a, b in gaps)
            elif d.extra.get("over_at") is None:
                assert y == pytest.approx(dia_text_center(cy, text_width(d.text, 3.5)), abs=0.01)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []
    ops = compile_drawing(plan, "S.SLDPRT")
    assert any(o.op == "sheet_centerlines" and len(o.args["lines"]) == len(plan.shaft_axis) for o in ops)


HUNG_FRAMES = {'name': 'F120', 'part_no': 'F-120', 'title': '测试板', 'material': 'Q235', 'base': {'type': 'extrude', 'profile': {'shape': 'rect', 'width': 100, 'height': 120}, 'thickness': 5}, 'features': [{'feature': 'hole', 'name': 'H0', 'type': 'simple', 'size': 5, 'positions': [[5, -11]], 'tolerance': 'H7'}, {'feature': 'hole', 'name': 'H1', 'type': 'simple', 'size': 20, 'positions': [[-25, -35], [-25, 35], [25, -35], [25, 35]], 'tolerance': 'H7'}, {'feature': 'boss', 'name': 'B', 'height': 15, 'profile': {'shape': 'rect', 'width': 40, 'height': 32, 'center': [0, 0], 'corner_radius': 3}}, {'feature': 'fillet', 'name': 'E1', 'edges': 'outer_vertical', 'size': 1}], 'auto_precision': True}


def test_hung_position_frames_move_with_callout():
    """两个孔标注都挂位置度框格、视图挤：标注可换孔实例（孔不是基准时），框格随标注换位置；
    出图检查两遍（先挪的在后挪的让开后再选一次），不压孔、不压字。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(HUNG_FRAMES))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []
    for g in plan.dims:
        if g.kind == "gtol" and g.extra.get("attach") == "callout":
            co = next(d for d in plan.dims if d.kind == "callout" and d.ref == g.ref.split("@hole:")[-1])
            assert g.extra["callout_label"] == co.extra["label"]


STEP_LETTER_ON_PCD = {'name': 'F4', 'part_no': 'F-4', 'title': '测试板', 'material': 'Q235', 'base': {'type': 'extrude', 'profile': {'shape': 'rect', 'width': 200, 'height': 200}, 'thickness': 30}, 'features': [{'feature': 'hole', 'name': 'H0', 'type': 'countersink', 'size': 'M8', 'positions': [[-50, -50], [-50, 50], [50, -50], [50, 50]]}, {'feature': 'hole', 'name': 'H1', 'type': 'clearance', 'size': 'M8', 'positions': [[-50, 0], [50, 0]]}, {'feature': 'hole', 'name': 'H2', 'type': 'tapped', 'size': 'M10', 'positions': [[28, -16]], 'depth': 12}, {'feature': 'hole', 'name': 'H3', 'type': 'clearance', 'size': 'M4', 'positions': [[7, -45]]}, {'feature': 'hole', 'name': 'PC', 'type': 'tapped', 'size': 'M5', 'pattern': {'kind': 'circular', 'radius': 60, 'count': 3, 'start_angle': 0}}]}


def test_step_cut_corner_letter_avoids_circles():
    """阶梯剖转角字母不落在分布圆/孔圆上。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(STEP_LETTER_ON_PCD))
    _, out = render(plan_part_drawing(DrawingSpec(model=p.name), p), p)
    assert out["crossings"] == [] and out["collisions"] == [] and out["dash_crossings"] == []


END_HOLE_SHAFT = {'name': 'S44', 'part_no': 'S-44', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 25, 'diameter': 45, 'tolerance': 'm6'}, {'length': 40, 'diameter': 55, 'tolerance': 'f7'}], 'end_holes': [{'side': 'end', 'size': 'M16', 'depth': 24}]}, 'features': [], 'auto_precision': True}
SHORT_STEP_RA = {'name': 'S99', 'part_no': 'S-99', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 10, 'diameter': 36, 'tolerance': 'h7'}, {'length': 80, 'diameter': 44, 'tolerance': 'k6'}, {'length': 40, 'diameter': 52}, {'length': 30, 'diameter': 55}], 'end_holes': [{'side': 'end', 'size': 'M16', 'depth': 24}]}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 56}, {'feature': 'groove', 'name': 'G2', 'type': 'grinding', 'step': 2}], 'auto_precision': True}


def test_shaft_end_hole_cone_and_short_step_ra():
    """右端螺孔的钻尖在孔底（z0）一侧：直径文字避开锥线；短细段的 Ra 文字会撞右邻粗段时改用引线。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    for spec in (END_HOLE_SHAFT, SHORT_STEP_RA):
        p = resolve_part(PartSpec.model_validate(spec))
        plan = plan_part_drawing(DrawingSpec(model=p.name), p)
        _, out = render(plan, p)
        assert out["crossings"] == [] and out["collisions"] == [] and out["dash_crossings"] == [], spec["name"]
    p = resolve_part(PartSpec.model_validate(SHORT_STEP_RA))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    assert next(d for d in plan.dims if d.ref == "ra:step:0").extra.get("leader_segs")


TOP_NUM_SPLIT = {'name': 'S147', 'part_no': 'S-147', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 10, 'diameter': 45, 'tolerance': 'm6'}, {'length': 30, 'diameter': 40}, {'length': 30, 'diameter': 32, 'tolerance': 'f7'}, {'length': 15, 'diameter': 27}], 'cross_holes': [{'step': 3, 'diameter': 6}], 'end_holes': [{'side': 'end', 'size': 'M10', 'depth': 15}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'circlip', 'step': 0}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 22}, {'feature': 'groove', 'name': 'G2', 'type': 'grinding', 'step': 2}, {'feature': 'groove', 'name': 'G3', 'type': 'undercut', 'step': 3}]}


def test_shaft_top_number_moves_outside_when_split():
    """横孔定位尺寸 7.5 的两界线之间夹着退刀槽定位的界线：数字写到界线外，且避开退刀槽的斜引线。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(TOP_NUM_SPLIT))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []
    d = next(d for d in plan.dims if d.ref == "XH1_pos")
    xa, xb = sorted(q[0] for q in d.extra["sheet_pts"])
    assert not xa < d.extra["text_x"] < xb


LABEL_ON_FRAME_ROW = {'name': 'S82', 'part_no': 'S-82', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 25, 'diameter': 40}, {'length': 15, 'diameter': 45, 'tolerance': 'js6'}, {'length': 15, 'diameter': 50}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'undercut', 'step': 1}, {'feature': 'groove', 'name': 'G2', 'type': 'circlip', 'step': 2}], 'auto_precision': True}


def test_shaft_groove_label_avoids_frame_row():
    """挡圈槽引出标注与圆柱度框格同一行：A4 2:1 上无处可放 → 换 A3，标注不压框格。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(LABEL_ON_FRAME_ROW))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


XH_LEADER_OVER_LETTER = {'name': 'S23', 'part_no': 'S-23', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 20, 'diameter': 40, 'tolerance': 'm6'}, {'length': 30, 'diameter': 35, 'tolerance': 'm6'}, {'length': 40, 'diameter': 27}, {'length': 50, 'diameter': 24}], 'center_holes': {'type': 'B'}, 'cross_holes': [{'step': 0, 'diameter': 4}]}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 22, 'offset': 2}]}


def test_shaft_label_leader_dodges_section_letter():
    """横孔 Φ4 的 45° 引线穿过键槽剖切字母 A：压的是别人的字，第二轮挪这个标注的折点。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(XH_LEADER_OVER_LETTER))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SHEET_BRACKET = {'name': 'SM1', 'part_no': 'SM-1', 'title': '安装支架', 'material': 'SPCC', 'category': 'sheet_metal', 'base': {'type': 'sheet_metal', 'profile': {'shape': 'rect', 'width': 150, 'height': 80}, 'thickness': 2, 'flanges': [{'edge': 'front', 'length': 20}, {'edge': 'back', 'length': 20}]}, 'features': [{'feature': 'hole', 'name': 'H', 'type': 'clearance', 'size': 'M5', 'positions': [[-50, -20], [50, -20], [50, 20], [-50, 20]]}]}


def test_sheet_metal_general_finish_as_supplied():
    """钣金件默认使用原生不去除材料符号，显式指定的粗糙度按规格出图。"""
    from cadmcp.adapters.solidworks.compile import compile_drawing
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    p = resolve_part(PartSpec.model_validate(SHEET_BRACKET))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    assert plan.title_block["surface_finish"] == "asis"
    [finish] = [op for op in compile_drawing(plan, "x.SLDPRT") if op.op == "general_surface_finish"]
    assert (finish.args["material_removal"], finish.args["ra_um"]) == ("prohibited", None)
    plan2 = plan_part_drawing(DrawingSpec(model=p.name, surface_finish="Ra 6.3"), p)
    assert plan2.title_block["surface_finish"] == "Ra 6.3"
    [finish2] = [op for op in compile_drawing(plan2, "x.SLDPRT") if op.op == "general_surface_finish"]
    assert (finish2.args["material_removal"], finish2.args["ra_um"]) == ("unspecified", 6.3)


FLANK_EXT_OVER_DIA = {'name': 'S142', 'part_no': 'S-142', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 40, 'diameter': 24}, {'length': 50, 'diameter': 27, 'tolerance': 'js6'}, {'length': 30, 'diameter': 35.0}, {'length': 60, 'diameter': 40}, {'length': 60, 'diameter': 50}], 'center_holes': {'type': 'B'}, 'shoulder_fillet': 1}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 28}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 36, 'offset': 2}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 45, 'offset': 2}, {'feature': 'gear', 'name': 'Z2', 'step': 2, 'module': 2.5, 'teeth': 12}]}
FLANK_UNDER_TABLE = {'name': 'S80', 'part_no': 'S-80', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 80, 'diameter': 27}, {'length': 60, 'diameter': 30}, {'length': 30, 'diameter': 35, 'tolerance': 'm6'}, {'length': 15, 'diameter': 40}, {'length': 80, 'diameter': 42}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'gear', 'name': 'Z4', 'step': 4, 'module': 3, 'teeth': 12}]}


def test_gear_flank_ra_leader_when_extension_blocked():
    """齿面 Ra 的分度线延长线压了相邻段的直径文字（冲突里报的是别人的字）、或参数表挪位后压住 Ra：改用引线指分度线。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    for spec in (FLANK_EXT_OVER_DIA, FLANK_UNDER_TABLE):
        p = resolve_part(PartSpec.model_validate(spec))
        plan = plan_part_drawing(DrawingSpec(model=p.name), p)
        _, out = render(plan, p)
        assert out["crossings"] == [] and out["collisions"] == [] and out["dash_crossings"] == [], spec["name"]
        assert next(d for d in plan.dims if d.ref.startswith("ra:flank")).extra.get("leader_pts")


FRAME_LEADER_PAST_DIA = {'name': 'S58', 'part_no': 'S-58', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 10, 'diameter': 45, 'tolerance': 'k6'}, {'length': 25, 'diameter': 55}, {'length': 30, 'diameter': 60, 'tolerance': 'k6'}]}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 18}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 22}], 'auto_precision': True}


def test_gtol_leader_moves_past_overflowing_dia_line():
    """框格只平移让不开伸出轮廓的直径线时，引线在本轴段内挪到直径线另一侧，框格与框格上方的 Ra 随之平移；
    界线外的短数字近处被两根框格引线挡住时再往外放；键槽断面对称度框格不出图框左边。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(FRAME_LEADER_PAST_DIA))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_LEADER_BEARING = {'name': 'S59', 'part_no': 'S-59', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 25, 'diameter': 27, 'tolerance': 'm6'}, {'length': 50, 'diameter': 35}, {'length': 50, 'diameter': 30}, {'length': 30, 'diameter': 25}, {'length': 10, 'diameter': 20, 'tolerance': 'm6'}, {'length': 60, 'diameter': 12}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'undercut', 'step': 1}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 22}], 'auto_precision': True}
DIA_LEADER_LINE_THROUGH_FRAME = {'name': 'S74', 'part_no': 'S-74', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 60, 'diameter': 25, 'tolerance': 'js6'}, {'length': 30, 'diameter': 30, 'tolerance': 'js6'}, {'length': 50, 'diameter': 40, 'tolerance': 'm6'}, {'length': 30, 'diameter': 45}, {'length': 40, 'diameter': 37, 'tolerance': 'js6'}], 'end_holes': [{'side': 'start', 'size': 'M10', 'depth': 15}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 45}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 22}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 36}, {'feature': 'groove', 'name': 'G4', 'type': 'grinding', 'step': 4}], 'auto_precision': True}
DIA_LEADER_BEARING2 = {'name': 'S99', 'part_no': 'S-99', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 10, 'diameter': 22, 'tolerance': 'm6'}, {'length': 50, 'diameter': 25}, {'length': 50, 'diameter': 30, 'tolerance': 'h7'}, {'length': 30, 'diameter': 22, 'tolerance': 'k6'}, {'length': 50, 'diameter': 12}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'undercut', 'step': 0}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 22}], 'auto_precision': True}


def test_crowded_bearing_dia_leader():
    """短轴承位直径文字与圆柱度、轴肩跳动引线挤在一段怎么挪都压字：直径尺寸引出标注（用户确认），
    预览干净；SW 尺寸文字覆盖为空 + 引线草图线 + 折线上的注释；Creo 同样画线 + 注释。"""
    from cadmcp.adapters.creo.drawing import compile_drawing as creo_drawing
    from cadmcp.adapters.solidworks.compile import compile_drawing
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    used = 0
    for spec in (DIA_LEADER_BEARING, DIA_LEADER_BEARING2, DIA_LEADER_LINE_THROUGH_FRAME):
        p = resolve_part(PartSpec.model_validate(spec))
        plan = plan_part_drawing(DrawingSpec(model=p.name), p)
        _, out = render(plan, p)
        assert out["crossings"] == [] and out["collisions"] == [], spec["name"]
        d = next((d for d in plan.dims if (d.extra or {}).get("dia_leader")), None)
        if d is None:  # 框格排布改进后直径文字已放得下（S59）：不必引出
            continue
        used += 1
        lb = d.extra["dia_leader"]  # 引线从贴近轮廓处引出，折线在轴外（不穿相邻轴段）
        ya, yb = sorted(q[1] for q in d.extra["sheet_pts"])
        assert lb["elbow"][1] > yb or lb["elbow"][1] < ya
        ops = compile_drawing(plan, "x.SLDPRT")
        assert any(o.op == "shaft_dimension" and o.args["ref"] == d.ref and o.args.get("hide_text") for o in ops)
        assert any(o.op == "leader_note" and o.args["ref"] == d.ref + ":text" for o in ops)
        assert sum(o.op == "view_line" and o.args["ref"].startswith(d.ref + ":lead") for o in ops) == 2
        cops = creo_drawing(plan, "x.prt", toolkit=True)
        assert any(o.op == "tk.drw.note" and o.ref == d.ref + ":text" for o in cops)
    assert used >= 2


FRAME_AFTER_DIA_LEADER = {'name': 'S50', 'part_no': 'S-50', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 80, 'diameter': 25, 'tolerance': 'k6'}, {'length': 40, 'diameter': 30, 'tolerance': 'k6'}, {'length': 30, 'diameter': 25}, {'length': 20, 'diameter': 20}, {'length': 10, 'diameter': 15, 'tolerance': 'k6'}, {'length': 15, 'diameter': 12, 'tolerance': 'h7'}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'circlip', 'step': 0}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 22}], 'auto_precision': True}


def test_frame_retry_after_dia_leader():
    """框格平移时按竖写直径文字让位、直径随后改为引出标注：仍被上排引线压的框格（含轴肩折线框格）沿行再平移。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(FRAME_AFTER_DIA_LEADER))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


XH_LABEL_BELOW = {'name': 'S146', 'part_no': 'S-146', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 20, 'diameter': 45}, {'length': 40, 'diameter': 42}, {'length': 20, 'diameter': 37, 'tolerance': 'js6'}, {'length': 15, 'diameter': 29, 'tolerance': 'm6'}, {'length': 40, 'diameter': 26, 'tolerance': 'f7'}], 'cross_holes': [{'step': 3, 'diameter': 5}], 'end_holes': [{'side': 'start', 'size': 'M16', 'depth': 24}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'undercut', 'step': 0}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 28}], 'auto_precision': True}


def test_cross_hole_label_flips_below_shaft():
    """横孔标注引线向上压了相邻段的直径文字：从孔圆其它 45° 方向引出，引线在本段内穿出轮廓、之后不穿轴，折线到轴下方。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(XH_LABEL_BELOW))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []
    lb = next(d for d in plan.dims if d.ref.startswith("xh:")).extra["label"]
    assert lb["elbow"][1] < plan.views[0].origin_on_sheet[1]


GROOVE_STD_SECOND_LINE = {'name': 'S128', 'part_no': 'S-128', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 25, 'diameter': 27}, {'length': 50, 'diameter': 32, 'tolerance': 'f7'}, {'length': 40, 'diameter': 37, 'tolerance': 'f7'}, {'length': 15, 'diameter': 42, 'tolerance': 'k6'}, {'length': 40, 'diameter': 45, 'tolerance': 'k6'}, {'length': 20, 'diameter': 40}], 'shoulder_fillet': 1, 'cross_holes': [{'step': 1, 'diameter': 6, 'tolerance': 'H7', 'at_assembly': True}], 'bores': [{'diameter': 11, 'side': 'start'}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 18}, {'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}, {'feature': 'groove', 'name': 'G3', 'type': 'undercut', 'step': 3}, {'feature': 'groove', 'name': 'G4', 'type': 'circlip', 'step': 4}]}


def test_groove_standard_on_second_line():
    """挡圈槽引出标注：标准号写在折线下方第二行（用户确认），折线上只写“挡圈槽 Φd2×m”；SW/Creo 注释为两行。"""
    from cadmcp.adapters.solidworks.compile import compile_drawing
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(GROOVE_STD_SECOND_LINE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []
    g = next(d for d in plan.dims if d.kind == "callout" and d.text.startswith("挡圈槽"))
    assert "GB/T" not in g.text and g.extra["sub"].startswith("GB/T 894-")
    ops = compile_drawing(plan, "x.SLDPRT")
    assert any(o.op == "leader_note" and o.args["text"] == g.text + "\n" + g.extra["sub"] for o in ops)


DETAIL_VS_TITLE = {'name': 'S104', 'part_no': 'S-104', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 25, 'diameter': 45}, {'length': 15, 'diameter': 50, 'tolerance': 'm6'}], 'cross_holes': [{'step': 0, 'diameter': 5}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'circlip', 'step': 0}, {'feature': 'groove', 'name': 'G1', 'type': 'grinding', 'step': 1}]}


def test_detail_view_avoids_title_column():
    """A4 竖放：局部放大图的波浪线边界伸进标题栏一列时不放在栏旁（栏几乎占满宽度），改放主视图右侧，且在图框内。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DETAIL_VS_TITLE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []
    v = next(v for v in plan.views if v.type == "detail")
    assert 10 < v.origin_on_sheet[0] - v.size_mm[0] / 2 and v.origin_on_sheet[0] + v.size_mm[0] / 2 < plan.sheet_size[0] - 10


CENTER_HOLE_VS_NOTES = {'name': 'S101', 'part_no': 'S-101', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 60, 'diameter': 52}, {'length': 10, 'diameter': 57, 'tolerance': 'm6'}, {'length': 10, 'diameter': 60}], 'center_holes': {'type': 'B'}, 'cross_holes': [{'step': 1, 'diameter': 4}]}, 'features': [], 'auto_precision': True}


def test_center_hole_vs_notes():
    """中心孔标注（锚点在端面轴线上）压技术要求：向外斜引到轴上方/下方；横孔引线跨好几条线时也重排。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(CENTER_HOLE_VS_NOTES))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


GROOVE_NARROW_STEP = {'name': 'S56', 'part_no': 'S-56', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 80, 'diameter': 12}, {'length': 20, 'diameter': 16}, {'length': 30, 'diameter': 19}, {'length': 25, 'diameter': 22}, {'length': 15, 'diameter': 30}, {'length': 40, 'diameter': 35, 'tolerance': 'h7'}]}, 'features': [{'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 18}, {'feature': 'groove', 'name': 'G4', 'type': 'circlip', 'step': 4}, {'feature': 'keyway', 'name': 'K5', 'step': 5, 'length': 28}]}


def test_groove_narrow_step():
    """窄挡圈槽段：引线离轴肩间隙仍按 0.5 mm（1.5 mm 只用于横孔），挡圈槽标注有处可放。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(GROOVE_NARROW_STEP))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_DATUM_TEXT_UP = {'name': 'S74', 'part_no': 'S-74', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 25, 'diameter': 27}, {'length': 10, 'diameter': 35}, {'length': 20, 'diameter': 25, 'tolerance': 'k6'}, {'length': 25, 'diameter': 15, 'tolerance': 'h7'}], 'bores': [{'diameter': 6, 'tolerance': 'H7'}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'undercut', 'step': 0}, {'feature': 'groove', 'name': 'G1', 'type': 'undercut', 'step': 1}, {'feature': 'groove', 'name': 'G2', 'type': 'circlip', 'step': 2}], 'auto_precision': True}


def test_bore_datum_text_up():
    """内孔是基准要素：基准方框在轴下方对齐孔径线，孔径伸出文字改向上。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BORE_DATUM_TEXT_UP))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DATUM_BOX_LIFT_NUM_OUT = {'name': 'S47', 'part_no': 'S-47', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 60, 'diameter': 47, 'tolerance': 'm6'}, {'length': 25, 'diameter': 52}, {'length': 10, 'diameter': 60, 'tolerance': 'k6'}, {'length': 15, 'diameter': 52, 'tolerance': 'h7'}, {'length': 40, 'diameter': 47}, {'length': 30, 'diameter': 44}]}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 18}, {'feature': 'groove', 'name': 'G2', 'type': 'undercut', 'step': 2}], 'auto_precision': True}


def test_datum_box_lift_num_out():
    """短轴段上的基准方框压长度数字：缩短挡路的另一基准引线，数字移到界线外。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DATUM_BOX_LIFT_NUM_OUT))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


LABEL_LEADER_THRU_FRAME = {'name': 'S128', 'part_no': 'S-128', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 25, 'diameter': 27}, {'length': 50, 'diameter': 32, 'tolerance': 'f7'}, {'length': 40, 'diameter': 37, 'tolerance': 'f7'}, {'length': 15, 'diameter': 42, 'tolerance': 'k6'}, {'length': 40, 'diameter': 45, 'tolerance': 'k6'}, {'length': 20, 'diameter': 40}], 'bores': [{'diameter': 14}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 18}, {'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}, {'feature': 'groove', 'name': 'G3', 'type': 'undercut', 'step': 3}, {'feature': 'groove', 'name': 'G4', 'type': 'circlip', 'step': 4}], 'auto_precision': True}


def test_label_leader_thru_frame():
    """退刀槽引线穿过几何公差框格：当自己的问题重排。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(LABEL_LEADER_THRU_FRAME))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


OVERALL_NUM_TEXT_X = {'name': 'S129', 'part_no': 'S-129', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 20, 'diameter': 35, 'tolerance': 'f7'}, {'length': 25, 'diameter': 32}], 'bores': [{'diameter': 16}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'undercut', 'step': 0}], 'auto_precision': True}


def test_overall_num_text_x():
    """总长数字被延长的内孔直径线穿过：规划层挪开的 text_x 预览也照用。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(OVERALL_NUM_TEXT_X))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DETAIL_LABEL_RETRY = {'name': 'S20', 'part_no': 'S-20', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 10, 'diameter': 50, 'tolerance': 'h7'}, {'length': 10, 'diameter': 55}, {'length': 60, 'diameter': 47}, {'length': 40, 'diameter': 44, 'tolerance': 'js6'}, {'length': 30, 'diameter': 41}, {'length': 50, 'diameter': 38, 'tolerance': 'js6'}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'circlip', 'step': 0}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 45, 'offset': 2}]}


def test_detail_label_retry():
    """局部放大图标号压上方尺寸行：出图检查换引出方向，标号在轴轮廓外。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DETAIL_LABEL_RETRY))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


def test_bore_datum_dia_leader():
    """内孔是基准、孔径文字孔里写不下：孔径改引出标注（用户确认），不伸出轮廓；SW/Creo 都出引线 + 注释。"""
    from cadmcp.adapters.solidworks.compile import compile_drawing
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    p = resolve_part(PartSpec.model_validate(BORE_DATUM_TEXT_UP))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    d = next(d for d in plan.dims if d.ref == "bore0_dia")
    assert "dia_leader" in d.extra and d.extra.get("over_at") is None
    lead = d.extra["dia_leader"]
    assert lead["elbow"][1] > plan.views[0].origin_on_sheet[1]  # 基准方框在下方：向上引
    from cadmcp.adapters.creo.drawing import compile_drawing as creo_drawing
    ops = compile_drawing(plan, "x.SLDPRT")
    assert any(o.op == "shaft_dimension" and o.args["ref"] == "bore0_dia" and o.args.get("hide_text") for o in ops)
    assert any(o.op == "leader_note" and o.args["ref"] == "bore0_dia:text" for o in ops)
    cops = creo_drawing(plan, "x.prt", toolkit=True)
    assert any(o.op == "tk.drw.note" and o.ref == "bore0_dia:text" for o in cops)


def test_detail_label_outside_shaft():
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    p = resolve_part(PartSpec.model_validate(DETAIL_LABEL_RETRY))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    fv = next(v for v in plan.views if v.type == "front")
    v = next(v for v in plan.views if v.type == "detail")
    lx, ly = v.detail["label_at"]
    R = max(d for _, d in p.shaft_steps) / 2 * fv.scale
    x0 = fv.origin_on_sheet[0] - fv.size_mm[0] / 2
    assert lx + 2 < x0 or abs(ly - fv.origin_on_sheet[1]) > R  # 标号在轴外


DETAIL_LIFT_CAP = {'name': 'S93', 'part_no': 'S-93', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 80, 'diameter': 55}, {'length': 15, 'diameter': 60}, {'length': 10, 'diameter': 52}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 56}, {'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}, {'feature': 'groove', 'name': 'G2', 'type': 'circlip', 'step': 2}]}


def test_detail_lift_cap():
    """A4 竖放局部放大图抬到栏顶之上时不超过主视图下方总长尺寸行（图名不压尺寸）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DETAIL_LIFT_CAP))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SHORT_NUM_LOWER_TRACK_BUSY = {'name': 'S1', 'part_no': 'S-1', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 10, 'diameter': 37}, {'length': 25, 'diameter': 42}, {'length': 40, 'diameter': 45}, {'length': 25, 'diameter': 40}, {'length': 80, 'diameter': 37}], 'bores': [{'diameter': 11, 'length': 72, 'tolerance': 'H7'}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'undercut', 'step': 0}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 18}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 56}], 'auto_precision': True}


def test_short_num_lower_track_busy():
    """短尺寸数字降道时避开那一道已有的尺寸线（孔深）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SHORT_NUM_LOWER_TRACK_BUSY))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BLIND_BORE_DATUM_LEADER = {'name': 'S13', 'part_no': 'S-13', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 10, 'diameter': 39, 'tolerance': 'f7'}, {'length': 50, 'diameter': 42}, {'length': 10, 'diameter': 47, 'tolerance': 'k6'}, {'length': 10, 'diameter': 52, 'tolerance': 'js6'}, {'length': 10, 'diameter': 55}, {'length': 30, 'diameter': 50, 'tolerance': 'm6'}], 'bores': [{'diameter': 20, 'length': 48, 'tolerance': 'H7'}]}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 36}, {'feature': 'groove', 'name': 'G2', 'type': 'grinding', 'step': 2}, {'feature': 'groove', 'name': 'G3', 'type': 'grinding', 'step': 3}], 'auto_precision': True}


def test_blind_bore_datum_leader():
    """盲孔作基准：孔径引出标注、基准方框避开剖切符号、内孔 Ra 重排。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BLIND_BORE_DATUM_LEADER))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


XH_LABEL_AFTER_GEAR_TABLE = {'name': 'S3', 'part_no': 'S-3', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 60, 'diameter': 45}, {'length': 50, 'diameter': 40}, {'length': 80, 'diameter': 37}, {'length': 30, 'diameter': 28}, {'length': 50, 'diameter': 19}], 'center_holes': {'type': 'B'}, 'cross_holes': [{'step': 4, 'diameter': 6}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 45}, {'feature': 'gear', 'name': 'Z3', 'step': 3, 'module': 2, 'teeth': 12}]}


def test_xh_label_after_gear_table():
    """齿轮参数表定位后横孔标注再重排。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(XH_LABEL_AFTER_GEAR_TABLE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


CUT_LETTER_VS_EXT = {'name': 'S115', 'part_no': 'S-115', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 60, 'diameter': 27, 'tolerance': 'h7'}, {'length': 60, 'diameter': 30}, {'length': 60, 'diameter': 35.0}, {'length': 60, 'diameter': 19}, {'length': 30, 'diameter': 14, 'tolerance': 'k6'}, {'length': 60, 'diameter': 12}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'grinding', 'step': 0}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 45}, {'feature': 'groove', 'name': 'G4', 'type': 'undercut', 'step': 4}, {'feature': 'gear', 'name': 'Z2', 'step': 2, 'module': 2.5, 'teeth': 12}]}


def test_cut_letter_vs_ext():
    """剖切字母不压键槽右端界线。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(CUT_LETTER_VS_EXT))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


CUT_LETTER_VS_BORE_DEPTH = {'name': 'S14', 'part_no': 'S-14', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 60, 'diameter': 40}, {'length': 30, 'diameter': 45}, {'length': 80, 'diameter': 55}, {'length': 80, 'diameter': 50, 'tolerance': 'h7'}, {'length': 80, 'diameter': 45, 'tolerance': 'h7'}], 'bores': [{'diameter': 20, 'length': 132, 'tolerance': 'H7'}]}, 'features': [{'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 56}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 56}], 'auto_precision': True}


def test_cut_letter_vs_bore_depth():
    """剖切字母不压孔深界线。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(CUT_LETTER_VS_BORE_DEPTH))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


GROOVE_LABEL_BELOW_OVERALL = {'name': 'S92', 'part_no': 'S-92', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 30, 'diameter': 32, 'tolerance': 'k6'}, {'length': 20, 'diameter': 42, 'tolerance': 'h7'}, {'length': 25, 'diameter': 45}, {'length': 40, 'diameter': 40}, {'length': 80, 'diameter': 37}, {'length': 50, 'diameter': 34}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 18}, {'feature': 'groove', 'name': 'G3', 'type': 'undercut', 'step': 3}], 'auto_precision': True}


def test_groove_label_below_overall():
    """挡圈槽上下都挤：标注排到总长尺寸行之下。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(GROOVE_LABEL_BELOW_OVERALL))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


FRAME_FOURTH_ROW = {'name': 'S97', 'part_no': 'S-97', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 15, 'diameter': 42, 'tolerance': 'm6'}, {'length': 15, 'diameter': 47, 'tolerance': 'k6'}, {'length': 80, 'diameter': 50, 'tolerance': 'f7'}, {'length': 80, 'diameter': 55, 'tolerance': 'js6'}, {'length': 50, 'diameter': 50}], 'end_holes': [{'side': 'end', 'size': 'M16', 'depth': 24}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'grinding', 'step': 0}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 56}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 36}], 'auto_precision': True}


def test_frame_fourth_row():
    """六个框格挤在短轴段：分支定界放开第四行，竖引线不穿下排框格。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(FRAME_FOURTH_ROW))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_DIA_LEADER_VS_XH = {'name': 'S83', 'part_no': 'S-83', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 15, 'diameter': 37, 'tolerance': 'm6'}, {'length': 10, 'diameter': 45}], 'cross_holes': [{'step': 0, 'diameter': 6}], 'bores': [{'diameter': 18, 'side': 'end'}]}, 'features': []}


def test_bore_dia_leader_vs_xh():
    """短内孔段孔径文字躲不开横孔圆：孔径改引出标注。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BORE_DIA_LEADER_VS_XH))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_LEADER_VS_STEP_RA = {'name': 'S40', 'part_no': 'S-40', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 20, 'diameter': 35}, {'length': 25, 'diameter': 30, 'tolerance': 'k6'}, {'length': 25, 'diameter': 27}, {'length': 10, 'diameter': 24}, {'length': 40, 'diameter': 19}], 'bores': [{'diameter': 8, 'tolerance': 'H7'}]}, 'features': [{'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 28}], 'auto_precision': True}


def test_bore_leader_vs_step_ra():
    """孔作基准的孔径引出：前 6 个候选都压外圆 Ra 文字时往后再试，取无冲突的。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BORE_LEADER_VS_STEP_RA))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


FRAME_RA_RESERVE_TAKEN = {'name': 'S102', 'part_no': 'S-102', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 50, 'diameter': 55}, {'length': 20, 'diameter': 45, 'tolerance': 'm6'}, {'length': 10, 'diameter': 37, 'tolerance': 'k6'}, {'length': 25, 'diameter': 34}, {'length': 10, 'diameter': 29}], 'end_holes': [{'side': 'end', 'size': 'M10', 'depth': 15}]}, 'features': [{'feature': 'groove', 'name': 'G2', 'type': 'undercut', 'step': 2}, {'feature': 'groove', 'name': 'G4', 'type': 'grinding', 'step': 4}], 'auto_precision': True}


def test_frame_ra_reserve_taken():
    """框格太挤、框格上方的 Ra 预留位被别的框格占：Ra 不立在框格上；竖引线不穿下排框格。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(FRAME_RA_RESERVE_TAKEN))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


LABEL_AFTER_BORE_LEADER = {'name': 'S33', 'part_no': 'S-33', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 20, 'diameter': 40}, {'length': 10, 'diameter': 37}], 'cross_holes': [{'step': 0, 'diameter': 6}], 'bores': [{'diameter': 15, 'tolerance': 'H7'}]}, 'features': [], 'auto_precision': True}


def test_label_after_bore_leader():
    """孔径强制改引出后压了倒角标注：引出标注再重排。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(LABEL_AFTER_BORE_LEADER))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SECTION_FRAME_IN_SHEET = {'name': 'S103', 'part_no': 'S-103', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 25, 'diameter': 40}, {'length': 40, 'diameter': 35, 'tolerance': 'h7'}, {'length': 20, 'diameter': 30, 'tolerance': 'h7'}, {'length': 80, 'diameter': 20}, {'length': 40, 'diameter': 12, 'tolerance': 'h7'}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 18}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 28}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 56}, {'feature': 'groove', 'name': 'G4', 'type': 'circlip', 'step': 4}], 'auto_precision': True}


def test_section_frame_in_sheet():
    """最左断面贴图框左边：整串断面右移，键槽对称度框格不出框。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SECTION_FRAME_IN_SHEET))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_LEADER_STEEP = {'name': 'S49', 'part_no': 'S-49', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 15, 'diameter': 55}, {'length': 15, 'diameter': 47}, {'length': 20, 'diameter': 37, 'tolerance': 'm6'}], 'cross_holes': [{'step': 1, 'diameter': 8}], 'bores': [{'diameter': 15, 'tolerance': 'H7'}]}, 'features': [{'feature': 'groove', 'name': 'G2', 'type': 'grinding', 'step': 2}], 'auto_precision': True}


def test_bore_leader_steep():
    """孔径强制引出：轴端短段里 60°/45° 都从端面/轴肩穿出，改 75° 陡引线。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BORE_LEADER_STEEP))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


ON_DIM_RA_TO_LEADER = {'name': 'S138', 'part_no': 'S-138', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 15, 'diameter': 55}, {'length': 30, 'diameter': 45, 'tolerance': 'js6'}, {'length': 20, 'diameter': 40}, {'length': 30, 'diameter': 37, 'tolerance': 'm6'}], 'end_holes': [{'side': 'start', 'size': 'M16', 'depth': 24}]}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 22}, {'feature': 'groove', 'name': 'G2', 'type': 'undercut', 'step': 2}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 22}], 'auto_precision': True}


def test_on_dim_ra_to_leader():
    """直径线延长线上的 Ra 被键槽定位尺寸界线穿过：改引线注法。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(ON_DIM_RA_TO_LEADER))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


STEP_CUT_LETTER_VS_CENTERLINE = {'name': 'F81', 'part_no': 'F-81', 'title': '测试板', 'material': 'Q235', 'base': {'type': 'extrude', 'profile': {'shape': 'rect', 'width': 200, 'height': 200}, 'thickness': 15}, 'features': [{'feature': 'hole', 'name': 'H0', 'type': 'simple', 'size': 10, 'positions': [[-20, 12]]}, {'feature': 'hole', 'name': 'H1', 'type': 'counterbore', 'size': 'M10', 'positions': [[-50, -50], [-50, 50], [50, -50], [50, 50]]}, {'feature': 'hole', 'name': 'H2', 'type': 'tapped', 'size': 'M10', 'positions': [[-26, 34]], 'depth': 12}]}


def test_step_cut_letter_vs_centerline():
    """阶梯剖拐角字母不压孔的中心线（点画线）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(STEP_CUT_LETTER_VS_CENTERLINE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == [] and out["dash_crossings"] == []


GROOVE_LABEL_SEC_GAP = {'name': 'S131', 'part_no': 'S-131', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 40, 'diameter': 29, 'tolerance': 'm6'}, {'length': 10, 'diameter': 39}, {'length': 40, 'diameter': 49}, {'length': 25, 'diameter': 52}, {'length': 15, 'diameter': 55, 'tolerance': 'k6'}, {'length': 25, 'diameter': 45}], 'cross_holes': [{'step': 2, 'diameter': 4}]}, 'features': [{'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 18}, {'feature': 'groove', 'name': 'G4', 'type': 'circlip', 'step': 4}, {'feature': 'keyway', 'name': 'K5', 'step': 5, 'length': 18}]}


def test_groove_label_sec_gap():
    """挡圈槽长标注上下都挤（轴下方紧挨断面行）：断面行下移再排。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(GROOVE_LABEL_SEC_GAP))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_RA_LEADER_TO_WALL = {'name': 'S40', 'part_no': 'S-40', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 40, 'diameter': 60, 'tolerance': 'm6'}, {'length': 15, 'diameter': 50, 'tolerance': 'm6'}, {'length': 30, 'diameter': 47, 'tolerance': 'js6'}, {'length': 15, 'diameter': 37, 'tolerance': 'f7'}], 'bores': [{'diameter': 11, 'length': 40, 'tolerance': 'H7'}]}, 'features': [], 'auto_precision': True}


def test_bore_ra_leader_to_wall():
    """孔径引出折线上的 Ra 被框格引线穿过：退回从下孔壁向下引出、折线缩短。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BORE_RA_LEADER_TO_WALL))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


FRAME_LEADER_VS_GAP_NUM = {'name': 'S131', 'part_no': 'S-131', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 40, 'diameter': 29, 'tolerance': 'm6'}, {'length': 10, 'diameter': 39}, {'length': 40, 'diameter': 49}, {'length': 25, 'diameter': 52}, {'length': 15, 'diameter': 55, 'tolerance': 'k6'}, {'length': 25, 'diameter': 45}], 'cross_holes': [{'step': 2, 'diameter': 4}], 'bores': [{'diameter': 14, 'length': 62, 'tolerance': 'H7'}]}, 'features': [{'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 18}, {'feature': 'groove', 'name': 'G4', 'type': 'circlip', 'step': 4}, {'feature': 'keyway', 'name': 'K5', 'step': 5, 'length': 18}], 'auto_precision': True}


def test_frame_leader_vs_gap_num():
    """框格竖引线穿过两键槽间的间隔尺寸数字：框格不动、引线在框格宽度内平移。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(FRAME_LEADER_VS_GAP_NUM))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SECTION_COL_SHIFT_SPACING = {'name': 'S137', 'part_no': 'S-137', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 20, 'diameter': 35}, {'length': 60, 'diameter': 40}, {'length': 40, 'diameter': 45, 'tolerance': 'f7'}, {'length': 50, 'diameter': 42, 'tolerance': 'f7'}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 28}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 36}], 'auto_precision': True}


def test_section_col_shift_spacing():
    """断面让右侧栏左移时按槽宽文字与对称度框格留间距。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SECTION_COL_SHIFT_SPACING))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


ASM_FIT_VS_BALLOON = {'parts': [{'name': 'PL21', 'part_no': 'PL-21', 'title': '座板', 'material': 'Q235', 'base': {'type': 'extrude', 'profile': {'shape': 'rect', 'width': 100, 'height': 100}, 'thickness': 25}, 'features': [{'feature': 'hole', 'name': 'Pin0', 'type': 'simple', 'size': 10, 'tolerance': 'H7', 'positions': [[-25, 0]]}, {'feature': 'hole', 'name': 'Pin1', 'type': 'simple', 'size': 10, 'tolerance': 'H7', 'positions': [[0, 0]]}, {'feature': 'hole', 'name': 'Pin2', 'type': 'simple', 'size': 12, 'tolerance': 'H7', 'positions': [[25, 0]]}]}, {'name': 'PN21_0', 'part_no': 'PN-21-0', 'title': '销', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 35, 'diameter': 10, 'tolerance': 'h6'}, {'length': 8, 'diameter': 16}]}}, {'name': 'PN21_1', 'part_no': 'PN-21-1', 'title': '销', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 35, 'diameter': 10, 'tolerance': 'm6'}, {'length': 5, 'diameter': 16}]}}, {'name': 'PN21_2', 'part_no': 'PN-21-2', 'title': '销', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 45, 'diameter': 12, 'tolerance': 'k6'}, {'length': 8, 'diameter': 18}]}}], 'asm': {'name': 'A21', 'part_no': 'A-21', 'title': '测试组件', 'components': [{'id': 'plate', 'source': 'part:PL21'}, {'id': 'pin0', 'source': 'part:PN21_0', 'place': {'offset': [-25, 0, -5]}}, {'id': 'pin1', 'source': 'part:PN21_1', 'place': {'offset': [0, 0, -5]}}, {'id': 'pin2', 'source': 'part:PN21_2', 'place': {'offset': [25, 0, -5]}}]}}


def test_asm_fit_vs_balloon_leader():
    """装配图：序号引线穿过配合代号时，带着序号把配合尺寸重排。"""
    import tempfile
    from cadmcp.detailing import plan_assembly_drawing
    from cadmcp.gateway.service import CadService
    from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
    from cadmcp.render_svg import render
    svc = CadService.from_config(None, None, tempfile.mkdtemp())
    svc.change_begin("F")
    for d in ASM_FIT_VS_BALLOON["parts"]:
        svc.build(PartSpec.model_validate(d))
    svc.build(AssemblySpec.model_validate(ASM_FIT_VS_BALLOON["asm"]))
    a = svc._models()[ASM_FIT_VS_BALLOON["asm"]["name"]].resolved
    plan = plan_assembly_drawing(DrawingSpec(model=a.name), a)
    _, out = render(plan, a)
    assert out["crossings"] == [] and out["collisions"] == []


SHORT_NUM_VS_NEIGHBOR_A = {'name': 'S13', 'part_no': 'S-13', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 40, 'diameter': 45}, {'length': 10, 'diameter': 50, 'tolerance': 'k6'}, {'length': 25, 'diameter': 40, 'tolerance': 'js6'}, {'length': 40, 'diameter': 30}], 'end_holes': [{'side': 'end', 'size': 'M12', 'depth': 18}]}, 'features': [{'feature': 'groove', 'name': 'G2', 'type': 'undercut', 'step': 2}], 'auto_precision': True}


def test_short_num_vs_neighbor_a():
    """短段数字挪到界线外与邻段数字相压：逐个试位。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SHORT_NUM_VS_NEIGHBOR_A))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SECTION_VS_TITLE_BLOCK = {'name': 'S66', 'part_no': 'S-66', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 20, 'diameter': 42}, {'length': 50, 'diameter': 52}, {'length': 40, 'diameter': 60, 'tolerance': 'js6'}], 'end_holes': [{'side': 'end', 'size': 'M16', 'depth': 24}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'undercut', 'step': 0}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 28}], 'auto_precision': True}


def test_section_vs_title_block():
    """A4 竖放：断面图伸进标题栏（技术要求旁）也算压栏，重排。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SECTION_VS_TITLE_BLOCK))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SHORT_NUM_VS_NEIGHBOR_B = {'name': 'S113', 'part_no': 'S-113', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 10, 'diameter': 35, 'tolerance': 'h7'}, {'length': 20, 'diameter': 30, 'tolerance': 'm6'}, {'length': 30, 'diameter': 22}, {'length': 50, 'diameter': 17}, {'length': 15, 'diameter': 14, 'tolerance': 'h7'}, {'length': 15, 'diameter': 12}], 'center_holes': {'type': 'B'}, 'cross_holes': [{'step': 4, 'diameter': 4}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'circlip', 'step': 0}, {'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 22}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 36}, {'feature': 'groove', 'name': 'G4', 'type': 'undercut', 'step': 4}], 'auto_precision': True}


def test_short_num_vs_neighbor_b():
    """邻段数字让基准偏到短段一侧，与挪出的短段数字相压：逐个试位。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SHORT_NUM_VS_NEIGHBOR_B))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


NUM_VS_GROOVE_LEADER = {'name': 'S145', 'part_no': 'S-145', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 60, 'diameter': 22}, {'length': 15, 'diameter': 30, 'tolerance': 'f7'}], 'bores': [{'diameter': 9}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}], 'auto_precision': True}


def test_num_vs_groove_leader():
    """分段尺寸数字被内孔挡圈槽长斜引线穿过：数字在本段内平移。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(NUM_VS_GROOVE_LEADER))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SECTION_DEPTH_TEXT_VS_NOTES = {'name': 'S94', 'part_no': 'S-94', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 10, 'diameter': 30, 'tolerance': 'h7'}, {'length': 50, 'diameter': 25}, {'length': 40, 'diameter': 20, 'tolerance': 'm6'}, {'length': 30, 'diameter': 15}], 'cross_holes': [{'step': 1, 'diameter': 8}], 'bores': [{'diameter': 8, 'length': 52}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'grinding', 'step': 1}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 28}], 'auto_precision': True}


def test_section_depth_text_vs_notes():
    """小断面槽深尺寸文字写到下端外、伸进技术要求：压栏检查计入伸出的文字，重排。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SECTION_DEPTH_TEXT_VS_NOTES))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BEND_NOTE_FLIP_LEFT_A = {'name': 'SM0', 'part_no': 'SM-0', 'title': '测试钣金', 'material': 'SPCC', 'category': 'sheet_metal', 'base': {'type': 'sheet_metal', 'profile': {'shape': 'rect', 'width': 300, 'height': 40}, 'thickness': 1, 'flanges': [{'edge': 'back', 'length': 40}, {'edge': 'right', 'length': 15}, {'edge': 'left', 'length': 40}, {'edge': 'front', 'length': 20}]}, 'features': [{'feature': 'hole', 'name': 'H', 'type': 'simple', 'size': 5, 'positions': [[-140, 0], [140, 0]]}]}


def test_bend_note_flip_left_a():
    """展开图右侧竖直折弯线说明引到上方往右写会出图框：反向往左写，不退回压别的折弯线。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BEND_NOTE_FLIP_LEFT_A))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == [] and not out.get("dash_crossings")


BEND_NOTE_FLIP_LEFT_B = {'name': 'SM42', 'part_no': 'SM-42', 'title': '测试钣金', 'material': 'SPCC', 'category': 'sheet_metal', 'base': {'type': 'sheet_metal', 'profile': {'shape': 'rect', 'width': 300, 'height': 40}, 'thickness': 1.5, 'flanges': [{'edge': 'back', 'length': 40}, {'edge': 'right', 'length': 10}, {'edge': 'left', 'length': 40}]}, 'features': []}


def test_bend_note_flip_left_b():
    """展开图右侧竖直折弯线说明引到上方往右写会出图框：反向往左写，不退回压别的折弯线。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BEND_NOTE_FLIP_LEFT_B))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == [] and not out.get("dash_crossings")


THREE_SECTIONS_A4_TO_A3 = {'name': 'S100', 'part_no': 'S-100', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 25, 'diameter': 35}, {'length': 25, 'diameter': 32}, {'length': 20, 'diameter': 29, 'tolerance': 'k6'}, {'length': 60, 'diameter': 24, 'tolerance': 'js6'}], 'bores': [{'diameter': 10}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 18}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 18}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 45}], 'auto_precision': True}


def test_three_sections_a4_to_a3():
    """A4 竖放一行三个带对称度框格的断面排不下（框格出图框、压邻图键宽）：换 A3。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(THREE_SECTIONS_A4_TO_A3))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_DIA_TEXT_VS_CROSS_HOLE = {'name': 'S139', 'part_no': 'S-139', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 10, 'diameter': 50}, {'length': 15, 'diameter': 47}], 'cross_holes': [{'step': 1, 'diameter': 5, 'tolerance': 'H7', 'at_assembly': True}], 'bores': [{'diameter': 19, 'side': 'end', 'length': 8}]}, 'features': []}


def test_bore_dia_text_vs_cross_hole():
    """内孔直径数字压横孔圆：沿尺寸线挪（text_y，预览与 CAD 共用）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BORE_DIA_TEXT_VS_CROSS_HOLE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_LEADER_THROUGH_FRAME_GAP = {'name': 'S118', 'part_no': 'S-118', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 25, 'diameter': 44, 'tolerance': 'm6'}, {'length': 10, 'diameter': 47}, {'length': 25, 'diameter': 55}, {'length': 10, 'diameter': 45, 'tolerance': 'k6'}, {'length': 30, 'diameter': 35, 'tolerance': 'f7'}, {'length': 15, 'diameter': 32}], 'cross_holes': [{'step': 3, 'diameter': 6}], 'bores': [{'diameter': 16, 'length': 46, 'tolerance': 'H7'}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'grinding', 'step': 0}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 22}], 'auto_precision': True}


def test_bore_leader_through_frame_gap():
    """孔作基准的内孔直径必须引出、引线要穿过框格行：挡路的框格连同上方 Ra 在竖引线允许范围内平移让开。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BORE_LEADER_THROUGH_FRAME_GAP))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


ORDINATE_RUN_SHIFT_TOGETHER = {'name': 'F58', 'part_no': 'F-58', 'title': '测试板', 'material': 'Q235', 'base': {'type': 'extrude', 'profile': {'shape': 'rect', 'width': 300, 'height': 40}, 'thickness': 10}, 'features': [{'feature': 'hole', 'name': 'H0', 'type': 'simple', 'size': 20, 'positions': [[-34, -6]]}, {'feature': 'hole', 'name': 'H1', 'type': 'countersink', 'size': 'M6', 'positions': [[81, 9]]}, {'feature': 'hole', 'name': 'H2', 'type': 'tapped', 'size': 'M5', 'positions': [[-55, 8]], 'depth': 'through'}, {'feature': 'hole', 'name': 'H3', 'type': 'simple', 'size': 5, 'positions': [[-80, -7]], 'tolerance': 'H7'}, {'feature': 'boss', 'name': 'B', 'height': 15, 'profile': {'shape': 'rect', 'width': 16, 'height': 13, 'center': [0, 0]}}]}


def test_ordinate_run_shift_together():
    """剖切端点旁的坐标值外移时挨着的一串一起外移：外移者的引线不穿过没外移的邻居数字。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(ORDINATE_RUN_SHIFT_TOGETHER))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SHEET_BASE_HOLE_THROUGH_DEPTH = {'name': 'SM61', 'part_no': 'SM-61', 'title': '测试钣金', 'material': 'SPCC', 'category': 'sheet_metal', 'base': {'type': 'sheet_metal', 'profile': {'shape': 'rect', 'width': 60, 'height': 80}, 'thickness': 1, 'flanges': [{'edge': 'front', 'length': 40}, {'edge': 'back', 'length': 15}]}, 'features': [{'feature': 'hole', 'name': 'H', 'type': 'simple', 'size': 10, 'positions': [[-15, -25], [-15, 25], [15, -25], [15, 25]]}]}


def test_sheet_base_hole_through_depth():
    """钣金底板通孔只穿板厚：孔深 = t，体积不按含翻边的包围盒高度多扣（原来报体积为负）。"""
    from cadmcp.ir import PartSpec
    from cadmcp.ir.resolve import resolve_part
    p = resolve_part(PartSpec.model_validate(SHEET_BASE_HOLE_THROUGH_DEPTH))
    assert all(h.depth == 1 for h in p.holes) and p.volume_mm3 > 0


FLAT_HEIGHT_TEXT_VS_BEND_LEADER = {'name': 'SM15', 'part_no': 'SM-15', 'title': '测试钣金', 'material': 'SPCC', 'category': 'sheet_metal', 'base': {'type': 'sheet_metal', 'profile': {'shape': 'rect', 'width': 300, 'height': 40}, 'thickness': 1, 'flanges': [{'edge': 'left', 'length': 20}, {'edge': 'right', 'length': 40}, {'edge': 'back', 'length': 15}]}, 'features': []}


def test_flat_height_text_vs_bend_leader():
    """水平折弯线说明引到右侧、引线穿过展开高度尺寸数字：数字沿尺寸线让开，段内放不下移到尺寸线下端之外。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(FLAT_HEIGHT_TEXT_VS_BEND_LEADER))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


LONG_ORDINATE_TEXT_VS_OWN_LEADER = {'name': 'F22', 'part_no': 'F-22', 'title': '测试板', 'material': 'Q235', 'base': {'type': 'extrude', 'profile': {'shape': 'rect', 'width': 300, 'height': 200}, 'thickness': 20}, 'features': [{'feature': 'hole', 'name': 'H0', 'type': 'tapped', 'size': 'M6', 'positions': [[-42, -39]], 'depth': 'through'}, {'feature': 'hole', 'name': 'H1', 'type': 'clearance', 'size': 'M4', 'positions': [[-100, 0], [100, 0]]}, {'feature': 'pocket', 'name': 'P', 'face': 'top', 'depth': 10, 'profile': {'shape': 'rect', 'width': 75, 'height': 50, 'center': [0, 0]}}]}


def test_long_ordinate_text_vs_own_leader():
    """竖写的多位坐标值（112.5）上端压到引线端：数字整体下移。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(LONG_ORDINATE_TEXT_VS_OWN_LEADER))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_DIA_LIFT_FAILS_LOWER_SCALE = {'name': 'S31', 'part_no': 'S-31', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 10, 'diameter': 30}, {'length': 20, 'diameter': 25}], 'cross_holes': [{'step': 1, 'diameter': 5}], 'bores': [{'diameter': 12, 'length': 12, 'tolerance': 'H7'}]}, 'features': []}


def test_bore_dia_lift_fails_lower_scale():
    """内孔直径文字（偏差写全）向上抬不过尺寸行、下移视图与换 A3 都不行：降一档比例。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BORE_DIA_LIFT_FAILS_LOWER_SCALE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == [] and not out.get("dash_crossings")


BEND_NOTE_IGNORES_OWN_LINE = {'name': 'SM46', 'part_no': 'SM-46', 'title': '测试钣金', 'material': 'SPCC', 'category': 'sheet_metal', 'base': {'type': 'sheet_metal', 'profile': {'shape': 'rect', 'width': 60, 'height': 120}, 'thickness': 1.5, 'flanges': [{'edge': 'left', 'length': 40}, {'edge': 'back', 'length': 10}, {'edge': 'right', 'length': 15}]}, 'features': [{'feature': 'hole', 'name': 'H', 'type': 'simple', 'size': 6, 'positions': [[0, 0]]}]}


def test_bend_note_ignores_own_line():
    """折弯说明写在自身折弯线下方时不把自身折弯线当障碍：在两条竖折弯线之间找位置，不压别的折弯线。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BEND_NOTE_IGNORES_OWN_LINE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == [] and not out.get("dash_crossings")


SHORT_NUM_EXT_VS_LIFTED_BORE_TEXT = {'name': 'S141', 'part_no': 'S-141', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 40, 'diameter': 35, 'tolerance': 'js6'}, {'length': 25, 'diameter': 40, 'tolerance': 'k6'}, {'length': 30, 'diameter': 50, 'tolerance': 'k6'}, {'length': 60, 'diameter': 42, 'tolerance': 'k6'}, {'length': 50, 'diameter': 37}], 'bores': [{'diameter': 14, 'length': 82, 'tolerance': 'H7'}]}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 18}]}


def test_short_num_ext_vs_lifted_bore_text():
    """短尺寸数字写到界线外时，延长的尺寸线不穿过抬到轮廓上方的内孔直径竖写文字。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SHORT_NUM_EXT_VS_LIFTED_BORE_TEXT))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


CUT_LETTER_VS_RA = {'name': 'S92', 'part_no': 'S-92', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 60, 'diameter': 56}, {'length': 40, 'diameter': 45}, {'length': 60, 'diameter': 42, 'tolerance': 'js6'}, {'length': 60, 'diameter': 37}, {'length': 15, 'diameter': 27}, {'length': 10, 'diameter': 24}], 'cross_holes': [{'step': 5, 'diameter': 6}]}, 'features': [{'feature': 'groove', 'name': 'G2', 'type': 'undercut', 'step': 2}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 45, 'offset': 2}, {'feature': 'gear', 'name': 'Z0', 'step': 0, 'module': 2, 'teeth': 26}]}


def test_cut_letter_vs_ra():
    """剖切符号字母压表面 Ra：字母换侧/上下略移（随机种子 47EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(CUT_LETTER_VS_RA))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


CUT_LETTER_VS_RA_2 = {'name': 'S106', 'part_no': 'S-106', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 15, 'diameter': 12}, {'length': 50, 'diameter': 42}, {'length': 30, 'diameter': 24}, {'length': 80, 'diameter': 32}, {'length': 60, 'diameter': 40, 'tolerance': 'js6'}, {'length': 20, 'diameter': 30}], 'center_holes': {'type': 'B'}, 'cross_holes': [{'step': 4, 'size': 'M8', 'depth': 10}]}, 'features': [{'feature': 'groove', 'name': 'G2', 'type': 'undercut', 'step': 2}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 56, 'offset': 2}, {'feature': 'gear', 'name': 'Z1', 'step': 1, 'module': 3, 'teeth': 12}]}


def test_cut_letter_vs_ra_2():
    """剖切符号字母压表面 Ra（另一例）（随机种子 47EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(CUT_LETTER_VS_RA_2))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DETAIL_TITLE_VS_LINE = {'name': 'S135', 'part_no': 'S-135', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 10, 'diameter': 52, 'tolerance': 'f7'}, {'length': 30, 'diameter': 57, 'tolerance': 'k6'}, {'length': 10, 'diameter': 60, 'tolerance': 'f7'}, {'length': 80, 'diameter': 52}, {'length': 15, 'diameter': 44}, {'length': 40, 'diameter': 36, 'tolerance': 'f7'}], 'center_holes': {'type': 'B'}, 'cross_holes': [{'step': 1, 'diameter': 5}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'grinding', 'step': 0}, {'feature': 'groove', 'name': 'G4', 'type': 'undercut', 'step': 4}, {'feature': 'groove', 'name': 'G5', 'type': 'circlip', 'step': 5}], 'auto_precision': True}


def test_detail_title_vs_line():
    """局部放大图图名（比例）被线压：图名左右平移（随机种子 55EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DETAIL_TITLE_VS_LINE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


FRAME_RA_PRESSED_RETRY = {'name': 'S48', 'part_no': 'S-48', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 15, 'diameter': 37}, {'length': 15, 'diameter': 40, 'tolerance': 'h7'}, {'length': 15, 'diameter': 37}, {'length': 10, 'diameter': 29}, {'length': 20, 'diameter': 24, 'tolerance': 'js6'}, {'length': 25, 'diameter': 19}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'grinding', 'step': 0}, {'feature': 'groove', 'name': 'G2', 'type': 'grinding', 'step': 2}, {'feature': 'groove', 'name': 'G4', 'type': 'circlip', 'step': 4}, {'feature': 'keyway', 'name': 'K5', 'step': 5, 'length': 18}], 'auto_precision': True}


def test_frame_ra_pressed_retry():
    """框格上的 Ra 被压：框格沿行平移（Ra 随之）（随机种子 57EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(FRAME_RA_PRESSED_RETRY))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


GEAR_TABLE_VS_DETAIL_TITLE = {'name': 'S143', 'part_no': 'S-143', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 10, 'diameter': 47}, {'length': 10, 'diameter': 55}, {'length': 40, 'diameter': 45.0}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'grinding', 'step': 0}, {'feature': 'groove', 'name': 'G1', 'type': 'undercut', 'step': 1}, {'feature': 'gear', 'name': 'Z2', 'step': 2, 'module': 2.5, 'teeth': 16}]}


def test_gear_table_vs_detail_title():
    """A4 上齿轮参数表无处可放：A3 出图检查更好就换（随机种子 57EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(GEAR_TABLE_VS_DETAIL_TITLE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


ELBOW_FRAME_VS_LIFTED_DIA_TEXT = {'name': 'S129', 'part_no': 'S-129', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 20, 'diameter': 45}, {'length': 10, 'diameter': 50, 'tolerance': 'js6'}, {'length': 30, 'diameter': 55, 'tolerance': 'f7'}, {'length': 60, 'diameter': 47}], 'center_holes': {'type': 'C', 'thread': 'M16', 'thread_length': 24, 'ends': 'start'}}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 22}, {'feature': 'groove', 'name': 'G3', 'type': 'grinding', 'step': 3}], 'auto_precision': True}


def test_elbow_frame_vs_lifted_dia_text():
    """轴肩跳动框格竖段与框格压抬高的直径文字：换竖段、框格行上抬（随机种子 58EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(ELBOW_FRAME_VS_LIFTED_DIA_TEXT))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DETAIL_LABEL_LEADER_VS_DIA_TEXT = {'name': 'S128', 'part_no': 'S-128', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 25, 'diameter': 20}, {'length': 10, 'diameter': 30, 'tolerance': 'h7'}, {'length': 25, 'diameter': 35, 'tolerance': 'js6'}, {'length': 15, 'diameter': 32, 'tolerance': 'k6'}, {'length': 10, 'diameter': 22, 'tolerance': 'm6'}, {'length': 30, 'diameter': 19, 'tolerance': 'k6'}], 'bores': [{'diameter': 10, 'tolerance': 'H7'}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 18}, {'feature': 'groove', 'name': 'G1', 'type': 'grinding', 'step': 1}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 18}, {'feature': 'groove', 'name': 'G3', 'type': 'grinding', 'step': 3}]}


def test_detail_label_leader_vs_dia_text():
    """局部放大图标号引线斜穿伸出的直径文字：45° 都不干净时竖直引出（随机种子 44EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DETAIL_LABEL_LEADER_VS_DIA_TEXT))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


FLANK_RA_SLIDE_ON_EXTENSION = {'name': 'S122', 'part_no': 'S-122', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 30, 'diameter': 12, 'tolerance': 'h7'}, {'length': 50, 'diameter': 12}, {'length': 50, 'diameter': 20}, {'length': 20, 'diameter': 28}, {'length': 60, 'diameter': 30}, {'length': 80, 'diameter': 35, 'tolerance': 'k6'}], 'cross_holes': [{'step': 5, 'diameter': 4, 'tolerance': 'H7', 'direction': 'vertical'}]}, 'features': [{'feature': 'thread', 'name': 'T0', 'step': 0, 'size': 'M12', 'length': 18}, {'feature': 'groove', 'name': 'G2', 'type': 'undercut', 'step': 2}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 45}, {'feature': 'gear', 'name': 'Z3', 'step': 3, 'module': 2, 'teeth': 12}]}


def test_flank_ra_slide_on_extension():
    """齿面 Ra（两侧被挡硬放右侧）压尺寸界线：沿分度线延长线滑动符号（随机种子 46EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(FLANK_RA_SLIDE_ON_EXTENSION))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


GEAR_TABLE_VS_DETAIL_LABEL = {'name': 'S21', 'part_no': 'S-21', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 50, 'diameter': 35.0}, {'length': 10, 'diameter': 40}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'grinding', 'step': 1}, {'feature': 'gear', 'name': 'Z0', 'step': 0, 'module': 2.5, 'teeth': 12}]}


def test_gear_table_vs_detail_label():
    """齿轮参数表选位置时计入主视图上的放大图标号（圆、引线、罗马数字）（随机种子 轴 63EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(GEAR_TABLE_VS_DETAIL_LABEL))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


GEAR_TABLE_FORCED_DETAIL_LABEL = {'name': 'S106', 'part_no': 'S-106', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 15, 'diameter': 22}, {'length': 80, 'diameter': 31.5}, {'length': 80, 'diameter': 35, 'tolerance': 'f7'}, {'length': 40, 'diameter': 40, 'tolerance': 'f7'}, {'length': 30, 'diameter': 45}, {'length': 25, 'diameter': 50}], 'center_holes': {'type': 'B'}, 'shoulder_fillet': 1.5}, 'features': [{'feature': 'groove', 'name': 'G5', 'type': 'grinding', 'step': 5}, {'feature': 'gear', 'name': 'Z1', 'step': 1, 'module': 1.5, 'teeth': 19}]}


def test_gear_table_forced_detail_label():
    """参数表无处可放硬放右上角：放大图标号随后换方向让开（随机种子 轴 76EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(GEAR_TABLE_FORCED_DETAIL_LABEL))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_RA_UP_VS_CROSS_HOLE = {'name': 'S50', 'part_no': 'S-50', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 25, 'diameter': 35, 'tolerance': 'js6'}, {'length': 50, 'diameter': 40}, {'length': 50, 'diameter': 32, 'tolerance': 'f7'}, {'length': 25, 'diameter': 24}, {'length': 15, 'diameter': 19, 'tolerance': 'f7'}], 'cross_holes': [{'step': 2, 'diameter': 5}], 'bores': [{'diameter': 8, 'tolerance': 'H7'}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}, {'feature': 'groove', 'name': 'G4', 'type': 'circlip', 'step': 4}], 'auto_precision': True}


def test_bore_ra_up_vs_cross_hole():
    """孔内朝上立的 Ra 压横孔圆：沿孔长由近及远滑动（随机种子 轴 65EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BORE_RA_UP_VS_CROSS_HOLE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


HUB_KW_WIDTH_VS_CHAMFER_CIRCLE = {'name': 'S78', 'part_no': 'S-78', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 40, 'diameter': 55, 'tolerance': 'k6'}, {'length': 10, 'diameter': 60}], 'cross_holes': [{'step': 0, 'diameter': 4, 'tolerance': 'H7', 'direction': 'vertical'}], 'bores': [{'diameter': 28, 'side': 'end', 'keyway': True, 'tolerance': 'H7'}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}]}


def test_hub_kw_width_vs_chamfer_circle():
    """端视图孔键槽宽度文字压倒角圆：同心圆计入倒角圆/槽底圆/齿轮圆，检查框按带偏差文字高度（随机种子 轴 67EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(HUB_KW_WIDTH_VS_CHAMFER_CIRCLE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_DOWN_TEXT_VS_CROSS_HOLE_AXIS = {'name': 'S57', 'part_no': 'S-57', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 30, 'diameter': 12}, {'length': 60, 'diameter': 12, 'tolerance': 'f7'}, {'length': 25, 'diameter': 12}, {'length': 15, 'diameter': 15}, {'length': 15, 'diameter': 25}, {'length': 10, 'diameter': 35}], 'center_holes': {'type': 'B'}, 'cross_holes': [{'step': 4, 'diameter': 4, 'tolerance': 'H7', 'direction': 'vertical'}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}, {'feature': 'groove', 'name': 'G2', 'type': 'undercut', 'step': 2}, {'feature': 'groove', 'name': 'G4', 'type': 'circlip', 'step': 4}]}


def test_dia_down_text_vs_cross_hole_axis():
    """向下伸出的直径文字压竖直横孔中心线：文字再下移（随机种子 轴 74EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_DOWN_TEXT_VS_CROSS_HOLE_AXIS))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == [] and not out.get("dash_crossings")


A4_LIFT_THEN_A3_RETRY = {'name': 'S141', 'part_no': 'S-141', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 30, 'diameter': 55, 'tolerance': 'js6'}, {'length': 30, 'diameter': 60, 'tolerance': 'm6'}, {'length': 40, 'diameter': 50, 'tolerance': 'f7'}, {'length': 20, 'diameter': 40}, {'length': 25, 'diameter': 35, 'tolerance': 'f7'}], 'cross_holes': [{'step': 4, 'diameter': 5}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 22}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 22}], 'auto_precision': True}


def test_a4_lift_then_a3_retry():
    """A4 上下都没地方换 A3：A3 的抬高缺口也累加重试（随机种子 轴 78EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(A4_LIFT_THEN_A3_RETRY))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


NOTES_LEFT_OF_VIEW = {'name': 'F90', 'part_no': 'F-90', 'title': '测试板', 'material': 'Q235', 'base': {'type': 'extrude', 'profile': {'shape': 'rect', 'width': 200, 'height': 120}, 'thickness': 20}, 'features': [{'feature': 'hole', 'name': 'S1', 'face': 'right', 'type': 'tapped', 'size': 'M6', 'depth': 10, 'positions': [[0, 10]]}, {'feature': 'boss', 'name': 'B', 'height': 5, 'profile': {'shape': 'rect', 'width': 36, 'height': 29, 'center': [0, 0], 'corner_radius': 3}}]}


def test_notes_left_of_view():
    """技术要求压俯视图坐标尺寸、右侧放不下：放到视图左侧（随机种子 板 71）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(NOTES_LEFT_OF_VIEW))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_DOWN_TEXT_VS_SECTION_TITLE = {'name': 'S2', 'part_no': 'S-2', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 50, 'diameter': 40, 'tolerance': 'h7'}, {'length': 30, 'diameter': 50}], 'bores': [{'diameter': 16, 'side': 'end'}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 36}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 22, 'offset': 2}]}


def test_dia_down_text_vs_section_title():
    """向下伸出的直径文字下移时不进断面图图名；其余粗糙度不贴着图名（随机种子 轴 83EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_DOWN_TEXT_VS_SECTION_TITLE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == [] and not out.get("dash_crossings")


SHORT_END_BORE_DIA_LEADER = {'name': 'S115', 'part_no': 'S-115', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 20, 'diameter': 42}, {'length': 15, 'diameter': 50, 'tolerance': 'js6'}], 'cross_holes': [{'step': 1, 'diameter': 6, 'tolerance': 'H7', 'at_assembly': True}], 'bores': [{'diameter': 17, 'side': 'end', 'length': 10}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'undercut', 'step': 0}, {'feature': 'groove', 'name': 'G1', 'type': 'grinding', 'step': 1}]}


def test_short_end_bore_dia_leader():
    """轴端短孔的孔径文字压横孔圆：孔径引出也试 70°/75° 等斜度（随机种子 轴 88EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SHORT_END_BORE_DIA_LEADER))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SHEET_BEND_NOTE_DASH = {'name': 'SM67', 'part_no': 'SM-67', 'title': '测试钣金', 'material': 'SPCC', 'category': 'sheet_metal', 'base': {'type': 'sheet_metal', 'profile': {'shape': 'rect', 'width': 100, 'height': 200}, 'thickness': 1, 'flanges': [{'edge': 'back', 'length': 30}, {'edge': 'front', 'length': 20}, {'edge': 'right', 'length': 10}]}, 'features': [{'feature': 'hole', 'name': 'H', 'type': 'simple', 'size': 6, 'positions': [[-25, 0], [25, 0]]}]}


def test_sheet_bend_note_dash():
    """折弯说明压点画线（随机种子 钣金 81）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SHEET_BEND_NOTE_DASH))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == [] and not out.get("dash_crossings")


SHEET_FLAT_BESIDE_ISO = {'name': 'SM19', 'part_no': 'SM-19', 'title': '测试钣金', 'material': 'SPCC', 'category': 'sheet_metal', 'base': {'type': 'sheet_metal', 'profile': {'shape': 'rect', 'width': 100, 'height': 200}, 'thickness': 3, 'flanges': [{'edge': 'left', 'length': 10}, {'edge': 'front', 'length': 30}, {'edge': 'back', 'length': 15}, {'edge': 'right', 'length': 10}]}, 'features': [{'feature': 'hole', 'name': 'H', 'type': 'clearance', 'size': 'M5', 'positions': [[-25, 0], [25, 0]]}]}


def test_sheet_flat_beside_iso():
    """展开图格被轴测图占：放在其右侧同一行；出图检查出框/压字换大一号图幅（随机种子 钣金 95）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SHEET_FLAT_BESIDE_ISO))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []
    W, H = plan.sheet_size
    from cadmcp.render_svg import render as _r
    assert all(5 <= b[0] and b[2] <= W - 5 and 5 <= b[1] and b[3] <= H - 5 for _, b in _r._last.texts)


DIA_DOWN_TEXT_VS_SECTION_FRAME = {'name': 'S6', 'part_no': 'S-6', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 30, 'diameter': 12, 'tolerance': 'm6'}, {'length': 20, 'diameter': 15, 'tolerance': 'js6'}, {'length': 10, 'diameter': 20, 'tolerance': 'js6'}, {'length': 40, 'diameter': 30}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'undercut', 'step': 0}, {'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 28}], 'auto_precision': True}


def test_dia_down_text_vs_section_frame():
    """向下伸出的直径文字下移时避开断面图朝左引出的对称度框格（随机种子 轴 25EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_DOWN_TEXT_VS_SECTION_FRAME))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_DOWN_TEXT_NOT_BETWEEN_VIEW_AND_TITLE = {'name': 'S134', 'part_no': 'S-134', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 25, 'diameter': 55}, {'length': 30, 'diameter': 45, 'tolerance': 'm6'}, {'length': 40, 'diameter': 40, 'tolerance': 'k6'}], 'bores': [{'diameter': 12}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 18}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 22}]}


def test_dia_down_text_not_between_view_and_title():
    """向下伸出的直径文字不钻进断面图与其图名之间（随机种子 轴 27EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_DOWN_TEXT_NOT_BETWEEN_VIEW_AND_TITLE))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_DOWN_BLOCKED_THEN_LEADER = {'name': 'S64', 'part_no': 'S-64', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 25, 'diameter': 35, 'tolerance': 'h7'}, {'length': 15, 'diameter': 40, 'tolerance': 'f7'}, {'length': 25, 'diameter': 35, 'tolerance': 'f7'}, {'length': 50, 'diameter': 25}], 'bores': [{'diameter': 10}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'grinding', 'step': 1}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 36}], 'auto_precision': True}


def test_dia_down_blocked_then_leader():
    """下移会压放大图图名：直径改引出（候选放宽到 40 个）（随机种子 轴 37EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_DOWN_BLOCKED_THEN_LEADER))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_DOWN_LINE_VS_SECTION_FRAME_18 = {'name': 'S67', 'part_no': 'S-67', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 15, 'diameter': 20, 'tolerance': 'f7'}, {'length': 40, 'diameter': 30, 'tolerance': 'h7'}, {'length': 50, 'diameter': 27, 'tolerance': 'm6'}], 'cross_holes': [{'step': 2, 'diameter': 6}], 'end_holes': [{'side': 'start', 'size': 'M8', 'depth': 12}]}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 28}], 'auto_precision': True}


def test_dia_down_line_vs_section_frame_18():
    """向下伸出的直径线延长时不穿过断面图的对称度框格（随机种子 18EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_DOWN_LINE_VS_SECTION_FRAME_18))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_DOWN_LINE_VS_SECTION_FRAME_52 = {'name': 'S25', 'part_no': 'S-25', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 60, 'diameter': 20}, {'length': 10, 'diameter': 30, 'tolerance': 'f7'}, {'length': 50, 'diameter': 35, 'tolerance': 'h7'}, {'length': 15, 'diameter': 30, 'tolerance': 'k6'}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 45}, {'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 36}], 'auto_precision': True}


def test_dia_down_line_vs_section_frame_52():
    """向下伸出的直径线延长时不穿过断面图的对称度框格（随机种子 52EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_DOWN_LINE_VS_SECTION_FRAME_52))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_DOWN_LINE_VS_SECTION_FRAME_66 = {'name': 'S21', 'part_no': 'S-21', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 20, 'diameter': 37, 'tolerance': 'f7'}, {'length': 60, 'diameter': 42, 'tolerance': 'k6'}, {'length': 30, 'diameter': 50, 'tolerance': 'k6'}], 'bores': [{'diameter': 18, 'length': 44}]}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 45}], 'auto_precision': True}


def test_dia_down_line_vs_section_frame_66():
    """向下伸出的直径线延长时不穿过断面图的对称度框格（随机种子 66EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_DOWN_LINE_VS_SECTION_FRAME_66))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_DOWN_LINE_VS_SECTION_FRAME_70 = {'name': 'S122', 'part_no': 'S-122', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 60, 'diameter': 26, 'tolerance': 'js6'}, {'length': 15, 'diameter': 34}, {'length': 25, 'diameter': 37, 'tolerance': 'k6'}, {'length': 10, 'diameter': 42, 'tolerance': 'h7'}, {'length': 80, 'diameter': 50}], 'cross_holes': [{'step': 3, 'diameter': 8}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 45}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 56}], 'auto_precision': True}


def test_dia_down_line_vs_section_frame_70():
    """向下伸出的直径线延长时不穿过断面图的对称度框格（随机种子 70EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_DOWN_LINE_VS_SECTION_FRAME_70))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DETAIL_SHIFT_97 = {'name': 'S48', 'part_no': 'S-48', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 60, 'diameter': 22}, {'length': 80, 'diameter': 30, 'tolerance': 'k6'}, {'length': 40, 'diameter': 35}, {'length': 80, 'diameter': 40}, {'length': 15, 'diameter': 50, 'tolerance': 'h7'}, {'length': 60, 'diameter': 60}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 45}, {'feature': 'groove', 'name': 'G2', 'type': 'undercut', 'step': 2}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 56}, {'feature': 'groove', 'name': 'G4', 'type': 'circlip', 'step': 4}]}


def test_detail_shift_97():
    """局部放大图内尺寸伸进邻近断面图的尺寸带：放大图横向平移；挡圈槽深度数字贴近箭头（随机种子 97）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DETAIL_SHIFT_97))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


STEP_RA_LONG_SHELF_106 = {'name': 'S75', 'part_no': 'S-75', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 80, 'diameter': 55}, {'length': 10, 'diameter': 50, 'tolerance': 'h7'}, {'length': 25, 'diameter': 42}, {'length': 20, 'diameter': 32, 'tolerance': 'f7'}], 'center_holes': {'type': 'C', 'thread': 'M12', 'thread_length': 18, 'ends': 'end'}}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 56}, {'feature': 'groove', 'name': 'G1', 'type': 'undercut', 'step': 1}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 18}], 'auto_precision': True}


def test_step_ra_long_shelf_106():
    """短轴段 Ra 引线两侧挤满尺寸界线/退刀槽引线：水平折线加长、符号放远端（随机种子 106EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(STEP_RA_LONG_SHELF_106))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


GENERAL_RA_VS_SECTION_DEPTH_98 = {'name': 'S102', 'part_no': 'S-102', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 25, 'diameter': 55}, {'length': 40, 'diameter': 47, 'tolerance': 'js6'}, {'length': 10, 'diameter': 37}, {'length': 80, 'diameter': 29, 'tolerance': 'k6'}, {'length': 50, 'diameter': 19}], 'cross_holes': [{'step': 1, 'diameter': 8}], 'bores': [{'diameter': 10}]}, 'features': [{'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 36}]}


def test_general_ra_vs_section_depth_98():
    """断面图键槽深度数字向下伸出时"其余"粗糙度让开（随机种子 98EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(GENERAL_RA_VS_SECTION_DEPTH_98))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DATUM_BOX_VS_SHOULDER_EXT_98 = {'name': 'S134', 'part_no': 'S-134', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 50, 'diameter': 45, 'tolerance': 'f7'}, {'length': 10, 'diameter': 40, 'tolerance': 'm6'}, {'length': 30, 'diameter': 35}, {'length': 50, 'diameter': 27, 'tolerance': 'm6'}, {'length': 10, 'diameter': 19}], 'bores': [{'diameter': 8, 'length': 60}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'grinding', 'step': 1}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 22}, {'feature': 'groove', 'name': 'G3', 'type': 'grinding', 'step': 3}], 'auto_precision': True}


def test_datum_box_vs_shoulder_ext_98():
    """有基准的段直径尺寸线离轴肩留出方框半宽，方框不压轴肩尺寸界线（随机种子 98EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DATUM_BOX_VS_SHOULDER_EXT_98))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_DOWN_LINE_VS_CHAIN_NUM_132 = {'name': 'S6', 'part_no': 'S-6', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 10, 'diameter': 45, 'tolerance': 'k6'}, {'length': 10, 'diameter': 55}, {'length': 10, 'diameter': 52}], 'cross_holes': [{'step': 1, 'diameter': 4, 'tolerance': 'H7', 'at_assembly': True}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'undercut', 'step': 1}, {'feature': 'groove', 'name': 'G2', 'type': 'grinding', 'step': 2}]}


def test_dia_down_line_vs_chain_num_132():
    """向下伸出的直径线穿过链式尺寸数字、数字又挪不开：直径改引出标注（随机种子 132EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_DOWN_LINE_VS_CHAIN_NUM_132))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_DOWN_LINE_VS_SECTION_WIDTH_138 = {'name': 'S13', 'part_no': 'S-13', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 60, 'diameter': 50}, {'length': 15, 'diameter': 45}, {'length': 10, 'diameter': 35}, {'length': 60, 'diameter': 32, 'tolerance': 'k6'}, {'length': 25, 'diameter': 29, 'tolerance': 'k6'}, {'length': 10, 'diameter': 21, 'tolerance': 'js6'}], 'end_holes': [{'side': 'end', 'size': 'M8', 'depth': 12}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}, {'feature': 'groove', 'name': 'G2', 'type': 'circlip', 'step': 2}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 18}]}


def test_dia_down_line_vs_section_width_138():
    """向下伸出的直径文字/延长线不压断面图上方的槽宽尺寸数字（随机种子 138EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_DOWN_LINE_VS_SECTION_WIDTH_138))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_LEADER_NO_ROOM_A3_151 = {'name': 'S41', 'part_no': 'S-41', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 15, 'diameter': 42}, {'length': 10, 'diameter': 52, 'tolerance': 'h7'}, {'length': 50, 'diameter': 55}], 'bores': [{'diameter': 17, 'length': 30, 'tolerance': 'H7'}]}, 'features': [{'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 36}], 'auto_precision': True}


def test_bore_leader_no_room_a3_151():
    """内孔基准孔径引出在 A4 竖放上方挤满、无处可引：出图检查仍压时换 A3（随机种子 151EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BORE_LEADER_NO_ROOM_A3_151))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_DIA_VS_OUTER_TEXT_157 = {'name': 'S15', 'part_no': 'S-15', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 20, 'diameter': 30, 'tolerance': 'f7'}, {'length': 15, 'diameter': 22, 'tolerance': 'h7'}, {'length': 30, 'diameter': 19, 'tolerance': 'm6'}], 'cross_holes': [{'step': 0, 'diameter': 4}], 'bores': [{'diameter': 6, 'length': 26, 'tolerance': 'H7'}]}, 'features': []}


def test_bore_dia_vs_outer_text_157():
    """内孔直径线避开写在外圆直径线右侧的文字，两段伸出的文字不叠在一起（随机种子 157EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BORE_DIA_VS_OUTER_TEXT_157))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SECTION_ROW_CROWDED_A3_164 = {'name': 'S57', 'part_no': 'S-57', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 20, 'diameter': 42}, {'length': 40, 'diameter': 20, 'tolerance': 'js6'}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 28}, {'feature': 'gear', 'name': 'Z0', 'step': 0, 'module': 3, 'teeth': 12}]}


def test_section_row_crowded_a3_164():
    """断面图槽宽/深度数字出图框：出图检查仍压时换大一号图纸（随机种子 164EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SECTION_ROW_CROWDED_A3_164))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SECTIONS_VS_NOTES_A2_165 = {'name': 'S102', 'part_no': 'S-102', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 40, 'diameter': 52}, {'length': 25, 'diameter': 55, 'tolerance': 'k6'}, {'length': 60, 'diameter': 60}, {'length': 80, 'diameter': 57}, {'length': 60, 'diameter': 47}, {'length': 20, 'diameter': 42, 'tolerance': 'h7'}], 'center_holes': {'type': 'C', 'thread': 'M16', 'thread_length': 24, 'ends': 'end'}}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 28}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 18}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 45}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 56}, {'feature': 'groove', 'name': 'G5', 'type': 'grinding', 'step': 5}], 'auto_precision': True}


def test_sections_vs_notes_a2_165():
    """四个断面一行压技术要求、换 A2 后直径文字仍差一点：视图下移累加再排（随机种子 165EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SECTIONS_VS_NOTES_A2_165))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_DOWN_VS_NOTES_167 = {'name': 'S131', 'part_no': 'S-131', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 15, 'diameter': 40}, {'length': 80, 'diameter': 45, 'tolerance': 'm6'}, {'length': 10, 'diameter': 55, 'tolerance': 'h7'}], 'cross_holes': [{'step': 2, 'diameter': 5}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'undercut', 'step': 0}], 'auto_precision': True}


def test_dia_down_vs_notes_167():
    """向下伸出的直径文字不移进技术要求块/标题栏：让不开时改引出标注（随机种子 167EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_DOWN_VS_NOTES_167))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


STEP_RA_BAR_VS_LIFTED_DIA_179 = {'name': 'S120', 'part_no': 'S-120', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 15, 'diameter': 39, 'tolerance': 'h7'}, {'length': 10, 'diameter': 42, 'tolerance': 'js6'}, {'length': 10, 'diameter': 45}, {'length': 10, 'diameter': 50, 'tolerance': 'm6'}, {'length': 25, 'diameter': 42, 'tolerance': 'm6'}], 'end_holes': [{'side': 'end', 'size': 'M16', 'depth': 24}]}, 'features': [{'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 18}], 'auto_precision': True}


def test_step_ra_bar_vs_lifted_dia_179():
    """轴段 Ra 符号横线穿过抬高的直径文字（冲突里只有对方）：Ra 也改引线（随机种子 179EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(STEP_RA_BAR_VS_LIFTED_DIA_179))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SHOULDER_ELBOW_PAST_SMALL_STEP_180 = {'name': 'S112', 'part_no': 'S-112', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 30, 'diameter': 17}, {'length': 60, 'diameter': 22, 'tolerance': 'js6'}, {'length': 40, 'diameter': 27}, {'length': 10, 'diameter': 35, 'tolerance': 'm6'}, {'length': 10, 'diameter': 45, 'tolerance': 'h7'}, {'length': 15, 'diameter': 40, 'tolerance': 'k6'}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 22}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 45}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 28}], 'auto_precision': True}


def test_shoulder_elbow_past_small_step_180():
    """轴肩框格引线可越过小端短段继续向外取位，框格不被别的竖引线穿过（随机种子 180EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SHOULDER_ELBOW_PAST_SMALL_STEP_180))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


ASM_BALLOON_VS_PUSHED_OVERALL_177 = {'parts': [{'name': 'PL40', 'part_no': 'PL-40', 'title': '座板', 'material': 'Q235', 'base': {'type': 'extrude', 'profile': {'shape': 'rect', 'width': 150, 'height': 100}, 'thickness': 25}, 'features': [{'feature': 'hole', 'name': 'Pin0', 'type': 'simple', 'size': 20, 'tolerance': 'H7', 'positions': [[-38, 0]]}, {'feature': 'hole', 'name': 'Pin1', 'type': 'simple', 'size': 12, 'tolerance': 'H7', 'positions': [[0, 0]]}, {'feature': 'hole', 'name': 'Pin2', 'type': 'simple', 'size': 12, 'tolerance': 'H7', 'positions': [[38, 0]]}]}, {'name': 'PN40_0', 'part_no': 'PN-40-0', 'title': '销', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 45, 'diameter': 20, 'tolerance': 'm6'}, {'length': 8, 'diameter': 26}]}}, {'name': 'PN40_1', 'part_no': 'PN-40-1', 'title': '销', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 35, 'diameter': 12, 'tolerance': 'm6'}, {'length': 5, 'diameter': 18}]}}, {'name': 'PN40_2', 'part_no': 'PN-40-2', 'title': '销', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 35, 'diameter': 12, 'tolerance': 'h6'}, {'length': 5, 'diameter': 18}]}}], 'asm': {'name': 'A40', 'part_no': 'A-40', 'title': '测试组件', 'components': [{'id': 'plate', 'source': 'part:PL40'}, {'id': 'pin0', 'source': 'part:PN40_0', 'place': {'offset': [-38, 0, -5]}}, {'id': 'pin1', 'source': 'part:PN40_1', 'place': {'offset': [0, 0, -10]}}, {'id': 'pin2', 'source': 'part:PN40_2', 'place': {'offset': [38, 0, -5]}}]}}


def test_asm_balloon_vs_pushed_overall_177():
    """装配图：总体尺寸外移到视图右侧后，序号列整列平移让开其尺寸界线（随机种子 177 asm）。"""
    import tempfile
    from cadmcp.detailing import plan_assembly_drawing
    from cadmcp.gateway.service import CadService
    from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
    from cadmcp.render_svg import render
    svc = CadService.from_config(None, None, tempfile.mkdtemp())
    svc.change_begin("F")
    for d in ASM_BALLOON_VS_PUSHED_OVERALL_177["parts"]:
        svc.build(PartSpec.model_validate(d))
    svc.build(AssemblySpec.model_validate(ASM_BALLOON_VS_PUSHED_OVERALL_177["asm"]))
    a = svc._models()[ASM_BALLOON_VS_PUSHED_OVERALL_177["asm"]["name"]].resolved
    plan = plan_assembly_drawing(DrawingSpec(model=a.name), a)
    _, out = render(plan, a)
    assert out["crossings"] == [] and out["collisions"] == []


DATUM_BOX_LIFT_OVER_CHAIN_NUM_187 = {'name': 'S68', 'part_no': 'S-68', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 10, 'diameter': 42, 'tolerance': 'f7'}, {'length': 10, 'diameter': 45, 'tolerance': 'm6'}, {'length': 10, 'diameter': 42}, {'length': 30, 'diameter': 34, 'tolerance': 'f7'}, {'length': 60, 'diameter': 29, 'tolerance': 'k6'}, {'length': 40, 'diameter': 26}]}, 'features': [{'feature': 'groove', 'name': 'G3', 'type': 'circlip', 'step': 3}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 45}], 'auto_precision': True}


def test_datum_box_lift_over_chain_num_187():
    """短段基准方框压链式数字、数字两侧都挤：方框抬到数字行之上（预览按 sheet_pos 画方框，同 SW）（随机种子 187EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DATUM_BOX_LIFT_OVER_CHAIN_NUM_187))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_DIA_VS_CUT_LETTER_196 = {'name': 'S60', 'part_no': 'S-60', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 20, 'diameter': 50}, {'length': 25, 'diameter': 55}, {'length': 60, 'diameter': 60}, {'length': 25, 'diameter': 57, 'tolerance': 'js6'}, {'length': 30, 'diameter': 49, 'tolerance': 'h7'}, {'length': 15, 'diameter': 39, 'tolerance': 'f7'}], 'bores': [{'diameter': 16, 'length': 70, 'tolerance': 'H7'}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'grinding', 'step': 0}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 18}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 18}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 22}]}


def test_bore_dia_vs_cut_letter_196():
    """伸出外轮廓的孔径线避开键槽剖切符号字母（随机种子 196EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(BORE_DIA_VS_CUT_LETTER_196))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


PLATE_CALLOUT_LEADER_VS_ORDINATE_198 = {'name': 'F86', 'part_no': 'F-86', 'title': '测试板', 'material': 'Q235', 'base': {'type': 'extrude', 'profile': {'shape': 'rect', 'width': 150, 'height': 200}, 'thickness': 30}, 'features': [{'feature': 'hole', 'name': 'H0', 'type': 'clearance', 'size': 'M5', 'positions': [[-38, -62], [-38, 62], [38, -62], [38, 62]]}, {'feature': 'hole', 'name': 'H1', 'type': 'tapped', 'size': 'M8', 'positions': [[37, -50]], 'depth': 12}, {'feature': 'hole', 'name': 'S1', 'face': 'front', 'type': 'tapped', 'size': 'M6', 'depth': 15, 'positions': [[0, 15]]}, {'feature': 'boss', 'name': 'B', 'height': 10, 'profile': {'shape': 'rect', 'width': 60, 'height': 48, 'center': [0, 0], 'corner_radius': 3}}]}


def test_plate_callout_leader_vs_ordinate_198():
    """孔标注引线穿过坐标尺寸数字（冲突里只有对方）：标注也换备选位置（随机种子 198 plate）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(PLATE_CALLOUT_LEADER_VS_ORDINATE_198))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


CIRCLIP_LABEL_STEEP_BELOW_220 = {'name': 'S138', 'part_no': 'S-138', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 25, 'diameter': 50}, {'length': 25, 'diameter': 40, 'tolerance': 'm6'}, {'length': 10, 'diameter': 37}, {'length': 30, 'diameter': 34, 'tolerance': 'k6'}, {'length': 60, 'diameter': 26}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 18}, {'feature': 'groove', 'name': 'G1', 'type': 'circlip', 'step': 1}, {'feature': 'groove', 'name': 'G2', 'type': 'grinding', 'step': 2}], 'auto_precision': True}


def test_circlip_label_steep_below_220():
    """挡圈槽长标注引线穿过基准方框（冲突里只有对方）：也当自己的问题，镜像到轴下方近乎竖直地从方框之间穿过（随机种子 220EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(CIRCLIP_LABEL_STEEP_BELOW_220))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


FLANK_RA_LONG_SHELF_220 = {'name': 'S9', 'part_no': 'S-9', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 30, 'diameter': 42}, {'length': 40, 'diameter': 37}, {'length': 50, 'diameter': 40}, {'length': 15, 'diameter': 45, 'tolerance': 'k6'}, {'length': 80, 'diameter': 35}, {'length': 60, 'diameter': 25, 'tolerance': 'h7'}]}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 28}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 36}, {'feature': 'groove', 'name': 'G5', 'type': 'grinding', 'step': 5}, {'feature': 'gear', 'name': 'Z0', 'step': 0, 'module': 3, 'teeth': 12}]}


def test_flank_ra_long_shelf_220():
    """齿面 Ra 文字夹在键槽尺寸界线之间：引线水平折线加长、符号放远端（随机种子 220EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(FLANK_RA_LONG_SHELF_220))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


ELBOW_FRAME_LEADER_VS_NUM_221 = {'name': 'S127', 'part_no': 'S-127', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 15, 'diameter': 19, 'tolerance': 'h7'}, {'length': 80, 'diameter': 27}, {'length': 15, 'diameter': 35, 'tolerance': 'js6'}, {'length': 25, 'diameter': 40}, {'length': 10, 'diameter': 45}, {'length': 20, 'diameter': 42, 'tolerance': 'h7'}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'undercut', 'step': 1}, {'feature': 'groove', 'name': 'G2', 'type': 'grinding', 'step': 2}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 18}], 'auto_precision': True}


def test_elbow_frame_leader_vs_num_221():
    """轴肩框格竖段穿过尺寸数字（冲突里只有对方）：竖段换位置（随机种子 221EXTRA）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(ELBOW_FRAME_LEADER_VS_NUM_221))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DETAIL_LABEL_VS_DASH_217 = {'name': 'S124', 'part_no': 'S-124', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 10, 'diameter': 25}, {'length': 20, 'diameter': 42}, {'length': 20, 'diameter': 35, 'tolerance': 'k6'}, {'length': 50, 'diameter': 30}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'grinding', 'step': 0}, {'feature': 'groove', 'name': 'G2', 'type': 'grinding', 'step': 2}, {'feature': 'gear', 'name': 'Z1', 'step': 1, 'module': 3, 'teeth': 12}]}


def test_detail_label_vs_dash_217():
    """局部放大图标号压点画线：换引出方向（随机种子 217EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DETAIL_LABEL_VS_DASH_217))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == [] and not out.get("dash_crossings")


STEP_CORNER_LETTER_BETWEEN_HOLES_237 = {'name': 'F7', 'part_no': 'F-7', 'title': '测试板', 'material': 'Q235', 'base': {'type': 'extrude', 'profile': {'shape': 'rect', 'width': 300, 'height': 60}, 'thickness': 15}, 'features': [{'feature': 'hole', 'name': 'H0', 'type': 'countersink', 'size': 'M4', 'positions': [[-135, 0], [135, 0]]}, {'feature': 'hole', 'name': 'H1', 'type': 'clearance', 'size': 'M4', 'positions': [[-72, 7]]}, {'feature': 'hole', 'name': 'H2', 'type': 'countersink', 'size': 'M8', 'positions': [[5, 13]]}, {'feature': 'hole', 'name': 'H3', 'type': 'counterbore', 'size': 'M8', 'positions': [[-16, 14]]}]}


def test_step_corner_letter_between_close_holes_237():
    """阶梯剖切的转角夹在两个挨得很近的沉孔之间：近处 8 个斜角候选都压孔圆，字母往外找。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(STEP_CORNER_LETTER_BETWEEN_HOLES_237))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_TEXT_ACROSS_SHOULDER_252 = {'name': 'S15', 'part_no': 'S-15', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 25, 'diameter': 45}, {'length': 30, 'diameter': 50}, {'length': 30, 'diameter': 47}], 'shoulder_fillet': 0.5, 'bores': [{'diameter': 18, 'side': 'end', 'keyway': True, 'tolerance': 'H7'}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 18, 'offset': 2}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 22}]}


def test_dia_text_across_shoulder_vs_next_step_252():
    """左段直径文字被键槽挡、写在线右侧越过轴肩（剖视轴肩线不到轴线）：右邻段的直径线和文字让开（随机种子 252 EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_TEXT_ACROSS_SHOULDER_252))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


DIA_TEXT_BACK_ACROSS_SHOULDER_93 = {'name': 'S83', 'part_no': 'S-83', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 30, 'diameter': 40}, {'length': 10, 'diameter': 50}, {'length': 15, 'diameter': 45}], 'cross_holes': [{'step': 2, 'diameter': 8}], 'bores': [{'diameter': 20, 'side': 'start', 'keyway': True, 'tolerance': 'H7'}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 22, 'offset': 2}]}


def test_dia_text_back_across_shoulder_vs_prev_line_93():
    """短段直径线被左段越肩文字挤到右轴肩旁，右段文字写在线左侧又越过轴肩：左邻段的线也要让开（随机种子 93 EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(DIA_TEXT_BACK_ACROSS_SHOULDER_93))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


SHORT_KEYWAY_CUT_LETTER_271 = {'name': 'S134', 'part_no': 'S-134', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 20, 'diameter': 42}, {'length': 25, 'diameter': 52}, {'length': 25, 'diameter': 55}, {'length': 15, 'diameter': 50}], 'cross_holes': [{'step': 0, 'diameter': 5, 'tolerance': 'H7', 'at_assembly': True}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'undercut', 'step': 0}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 18, 'offset': 2}]}


def test_short_keyway_cut_letter_vs_offset_dim_271():
    """短键槽（长度 ≈ 槽宽，没有平直段可挪剖切位置）的剖切字母压键槽定位尺寸线：只换字母位置（随机种子 271 EXTRA2）。"""
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(SHORT_KEYWAY_CUT_LETTER_271))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    assert out["crossings"] == [] and out["collisions"] == []


STEP_RA_SHORT_STEP_NOISY_282 = {'name': 'S26', 'part_no': 'S-26', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 15, 'diameter': 34}, {'length': 60, 'diameter': 37}, {'length': 10, 'diameter': 45, 'tolerance': 'm6'}, {'length': 10, 'diameter': 50, 'tolerance': 'f7'}, {'length': 25, 'diameter': 40}, {'length': 15, 'diameter': 35, 'tolerance': 'm6'}], 'center_holes': {'type': 'C', 'thread': 'M12', 'thread_length': 18, 'ends': 'start'}}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 45}, {'feature': 'groove', 'name': 'G3', 'type': 'circlip', 'step': 3}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 18}, {'feature': 'groove', 'name': 'G5', 'type': 'circlip', 'step': 5}], 'auto_precision': True}

FRAME_LEADER_VS_CUT_MARK_290 = {'name': 'S80', 'part_no': 'S-80', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 30, 'diameter': 45}, {'length': 20, 'diameter': 37, 'tolerance': 'h7'}, {'length': 10, 'diameter': 32, 'tolerance': 'k6'}, {'length': 25, 'diameter': 27, 'tolerance': 'js6'}, {'length': 30, 'diameter': 24, 'tolerance': 'f7'}, {'length': 20, 'diameter': 16}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 22}, {'feature': 'groove', 'name': 'G1', 'type': 'grinding', 'step': 1}, {'feature': 'groove', 'name': 'G2', 'type': 'undercut', 'step': 2}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 18}], 'auto_precision': True}


def _clean(spec):
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(spec))
    plan = plan_part_drawing(DrawingSpec(model=p.name), p)
    _, out = render(plan, p)
    return plan, out


def test_step_ra_leader_judged_by_own_conflicts_282():
    """短轴段（挡圈槽 + 放大图圆）Ra 压线：改引线时别处还有后面各步才修的冲突，总数持平但自己的冲突少了也算变好（随机种子 282 EXTRA）。"""
    _, out = _clean(STEP_RA_SHORT_STEP_NOISY_282)
    assert out["crossings"] == [] and out["collisions"] == []


def test_frame_leader_past_small_step_and_cut_mark_290():
    """轴肩框格竖段在更远的细轴段上方（布局允许）、压了键槽定位数字：重试也在那一带换位置；竖段与剖切粗短画重合时剖切位置挪开（随机种子 290 EXTRA）。"""
    plan, out = _clean(FRAME_LEADER_VS_CUT_MARK_290)
    assert out["crossings"] == [] and out["collisions"] == []
    from cadmcp.detailing import shaft_sx
    fv = next(v for v in plan.views if v.type == "front")
    xls = [d.extra["elbow"]["x_leader"] for d in plan.dims if d.kind == "gtol" and (d.extra or {}).get("elbow")]
    for v in plan.views:
        if v.type == "section" and v.cut_z is not None:
            assert all(abs(shaft_sx(fv, None, v.cut_z) - x) >= 1.2 for x in xls)


THREE_SECTIONS_OFF_FRAME_287 = {'name': 'S113', 'part_no': 'S-113', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 40, 'diameter': 32, 'tolerance': 'h7'}, {'length': 25, 'diameter': 42}, {'length': 10, 'diameter': 45}, {'length': 40, 'diameter': 50}], 'end_holes': [{'side': 'end', 'size': 'M16', 'depth': 24}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 28}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 18}, {'feature': 'groove', 'name': 'G2', 'type': 'undercut', 'step': 2}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 28}], 'auto_precision': True}


def test_three_keyway_sections_not_off_frame_287():
    """A4 竖放三个带对称度框格的断面：最右断面伸出图框（视图出框也算问题）→ 换 A3；最左框格出框时断面依次右移（随机种子 287 EXTRA）。"""
    from cadmcp.detailing import view_overlaps
    plan, out = _clean(THREE_SECTIONS_OFF_FRAME_287)
    assert out["crossings"] == [] and out["collisions"] == []
    assert view_overlaps(plan) == []


FOUR_SECTIONS_OFF_FRAME_131 = {'name': 'S12', 'part_no': 'S-12', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 40, 'diameter': 39, 'tolerance': 'm6'}, {'length': 30, 'diameter': 42, 'tolerance': 'h7'}, {'length': 20, 'diameter': 50}, {'length': 25, 'diameter': 42}, {'length': 30, 'diameter': 39}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 28}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 22}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 18}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 22}]}


def test_four_sections_off_frame_lifted_a3_131():
    """A4 竖放四个键槽断面、最右断面伸出图框：换 A3 时伸出的直径文字上方还差一点，视图下移累加再排后采用（随机种子 131）。"""
    from cadmcp.detailing import view_overlaps
    plan, out = _clean(FOUR_SECTIONS_OFF_FRAME_131)
    assert out["crossings"] == [] and out["collisions"] == []
    assert view_overlaps(plan) == []


KEYWAY_POS_FROM_RIGHT_SHOULDER_295 = {'name': 'S93', 'part_no': 'S-93', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 50, 'diameter': 47, 'tolerance': 'm6'}, {'length': 15, 'diameter': 57}, {'length': 25, 'diameter': 60, 'tolerance': 'h7'}, {'length': 40, 'diameter': 52, 'tolerance': 'k6'}, {'length': 25, 'diameter': 42}], 'bores': [{'diameter': 21, 'length': 62, 'tolerance': 'H7'}]}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'undercut', 'step': 1}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 18}, {'feature': 'groove', 'name': 'G3', 'type': 'circlip', 'step': 3}], 'auto_precision': True}


def test_keyway_pos_from_right_shoulder_295():
    """短键槽（长 = 宽）自左轴肩的定位数字 3.5 左右都被夹住（左框格竖引线、右剖切粗短画与直径线）：
    全局求解把数字与框格竖引线一起挪开（或改从右轴肩定位），干净即可（随机种子 295）。"""
    plan, out = _clean(KEYWAY_POS_FROM_RIGHT_SHOULDER_295)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_DIA_TEXT_OFF_SHOULDER_LINE_348 = {'name': 'S107', 'part_no': 'S-107', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 25, 'diameter': 60, 'tolerance': 'k6'}, {'length': 10, 'diameter': 50}, {'length': 50, 'diameter': 42}, {'length': 80, 'diameter': 34, 'tolerance': 'k6'}, {'length': 15, 'diameter': 24, 'tolerance': 'js6'}], 'bores': [{'diameter': 7, 'length': 72, 'tolerance': 'H7'}]}, 'features': [{'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 36}]}


def test_bore_dia_text_off_shoulder_ext_line_348():
    """孔径 Φ7H7 带偏差写不进孔、伸出到轴下方竖写在线左侧：离轴肩 1 mm 时压上链式尺寸从轴肩引出的界线，
    选位时把轴肩界线算进文字范围（随机种子 348）。"""
    plan, out = _clean(BORE_DIA_TEXT_OFF_SHOULDER_LINE_348)
    assert out["crossings"] == [] and out["collisions"] == []


SOLVER_CANDIDATES_NO_SIDE_EFFECT_13 = {'name': 'S59', 'part_no': 'S-59', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 80, 'diameter': 34}, {'length': 60, 'diameter': 42}, {'length': 40, 'diameter': 47}, {'length': 30, 'diameter': 51}, {'length': 40, 'diameter': 45}], 'cross_holes': [{'step': 1, 'diameter': 6}], 'shoulder_fillet': 1.5}, 'features': [{'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 28}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 28, 'offset': 2}, {'feature': 'gear', 'name': 'Z3', 'step': 3, 'module': 3, 'teeth': 15}]}


def test_solver_candidates_no_side_effect_13():
    """全局求解给键槽定位尺寸生成“改从另一侧轴肩量”候选时只算坐标：须在规划深拷贝上跑，浅拷贝会就地改原规划的
    引出标注等，求解撤回后逐个重试拿到的是被改过的规划，直径文字最后压点画线（随机种子 13，EXTRA2 第 59 个）。"""
    plan, out = _clean(SOLVER_CANDIDATES_NO_SIDE_EFFECT_13)
    assert out["crossings"] == [] and out["collisions"] == [] and not out.get("dash_crossings")


KEYWAY_POS_FLIP_KEEPS_TRACK_349 = {'name': 'S94', 'part_no': 'S-94', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 20, 'diameter': 25, 'tolerance': 'js6'}, {'length': 25, 'diameter': 35}, {'length': 15, 'diameter': 45}, {'length': 25, 'diameter': 50}, {'length': 60, 'diameter': 47}], 'bores': [{'diameter': 12, 'length': 58, 'tolerance': 'H7'}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'circlip', 'step': 0}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 18}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 18}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 45}]}


def test_keyway_pos_flip_keeps_track_349():
    """键槽定位尺寸改从另一侧轴肩量时留在原来那一道：单独算坐标会落到第一道，与内孔深度 58 的尺寸线共线重叠
    （随机种子 349，EXTRA 第 94 个）；全局求解的验收也算尺寸线共线重叠。"""
    from cadmcp.detailing import dim_line_overlaps, view_overlaps
    plan, out = _clean(KEYWAY_POS_FLIP_KEEPS_TRACK_349)
    assert out["crossings"] == [] and out["collisions"] == []
    assert view_overlaps(plan) == [] and dim_line_overlaps(plan) == []


FRAME_SHIFT_CLEARS_LOWER_RA_402 = {'name': 'S124', 'part_no': 'S-124', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 20, 'diameter': 55, 'tolerance': 'js6'}, {'length': 25, 'diameter': 60, 'tolerance': 'h7'}, {'length': 30, 'diameter': 55, 'tolerance': 'js6'}], 'end_holes': [{'side': 'end', 'size': 'M16', 'depth': 24}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'grinding', 'step': 0}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 22}], 'auto_precision': True}


def test_frame_shift_clears_lower_ra_402():
    """上排框格让直径线左移时不能移到下排框格上方的 Ra 上（Ra 的 √ 斜线穿上排框格的基准字母 A），
    带着 Ra 平移的框格也不能让 Ra 撞上一排框格（随机种子 402，EXTRA 第 124 个）。"""
    plan, out = _clean(FRAME_SHIFT_CLEARS_LOWER_RA_402)
    assert out["crossings"] == [] and out["collisions"] == []


CUT_LETTER_PAST_EXT_LINE_418 = {'name': 'S5', 'part_no': 'S-5', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 25, 'diameter': 47}, {'length': 25, 'diameter': 52, 'tolerance': 'js6'}, {'length': 20, 'diameter': 55, 'tolerance': 'm6'}, {'length': 15, 'diameter': 45, 'tolerance': 'f7'}, {'length': 15, 'diameter': 40}], 'bores': [{'diameter': 20, 'length': 40}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 18}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 18}, {'feature': 'groove', 'name': 'G4', 'type': 'undercut', 'step': 4}]}


def test_cut_letter_past_ext_line_418():
    """短键槽（长 18、宽 16）剖切位置挪不动，剖切字母右侧紧贴内孔深度 40 的尺寸界线、左侧是定位数字 3.5：
    字母再外移 2 mm 越过界线（cut_letter 第三项；随机种子 418，EXTRA 第 5 个）。"""
    plan, out = _clean(CUT_LETTER_PAST_EXT_LINE_418)
    assert out["crossings"] == [] and out["collisions"] == []


BORE_LEADER_CLEARS_FRAME_424 = {'name': 'S123', 'part_no': 'S-123', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 10, 'diameter': 40, 'tolerance': 'm6'}, {'length': 25, 'diameter': 45}, {'length': 20, 'diameter': 35}], 'bores': [{'diameter': 18, 'length': 22, 'tolerance': 'H7'}]}, 'features': [{'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 18}], 'auto_precision': True}


def test_bore_leader_clears_frame_424():
    """内孔是基准、孔径写不下改引出标注：孔径线若在短轴段（长 10）下，斜引线从该段顶面穿出必穿正上方的跳动框格；
    孔径线挪到下一段下面，45° 引线到框格行时已在框格右侧（随机种子 424，EXTRA 第 123 个）。"""
    from cadmcp.detailing import bore_dia_place
    plan, out = _clean(BORE_LEADER_CLEARS_FRAME_424)
    assert out["crossings"] == [] and out["collisions"] == []
    from cadmcp.ir import PartSpec
    from cadmcp.ir.resolve import resolve_part
    p = resolve_part(PartSpec.model_validate(BORE_LEADER_CLEARS_FRAME_424))
    assert 10.0 < bore_dia_place(p, 0, plan.views[0].scale) < 35.0


SECTION_FRAME_INSIDE_LEFT_BORDER_445 = {'name': 'S111', 'part_no': 'S-111', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 40, 'diameter': 37, 'tolerance': 'm6'}, {'length': 30, 'diameter': 45}, {'length': 10, 'diameter': 55}, {'length': 60, 'diameter': 60, 'tolerance': 'm6'}], 'end_holes': [{'side': 'start', 'size': 'M12', 'depth': 18}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 28}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 22}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 45}], 'auto_precision': True}


def test_section_frame_inside_left_border_445():
    """最左断面在键槽正下方时左侧对称度框格（⌯ | 0.02 | A）已伸出左图框：断面行往右推，框格留在图框内
    （随机种子 445，EXTRA 第 111 个）。"""
    from cadmcp.detailing import MARGIN
    plan, out = _clean(SECTION_FRAME_INSIDE_LEFT_BORDER_445)
    assert out["crossings"] == [] and out["collisions"] == []
    d = next(d for d in plan.dims if d.ref == "gtol:symmetry@keyway:K0")
    assert d.extra["sheet_pos"][0] - 23 > MARGIN


CENTER_HOLE_CALLOUT_LEFT_ROOM = {'name': 'S67', 'part_no': 'S-67', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 30, 'diameter': 35}, {'length': 50, 'diameter': 32}, {'length': 20, 'diameter': 22}, {'length': 30, 'diameter': 17}, {'length': 40, 'diameter': 12, 'tolerance': 'h7'}, {'length': 80, 'diameter': 12}], 'center_holes': {'type': 'C', 'thread': 'M12', 'thread_length': 18, 'ends': 'start'}}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 22}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 22}, {'feature': 'groove', 'name': 'G5', 'type': 'grinding', 'step': 5}]}


def test_center_hole_callout_left_room():
    """左端中心孔标记 GB/T 4459.5-CM12L18/19.8 带保留符号（约 44 mm）向左写：左侧默认留白不够时主视图右移，
    文字与横线离图框线（x = 5）≥ 2 mm（原先横线画到图框线外 0.2 mm、文字贴着图框线；出图检查不算压字，扫描发现）。"""
    plan, out = _clean(CENTER_HOLE_CALLOUT_LEFT_ROOM)
    assert out["crossings"] == [] and out["collisions"] == []
    lb = next(d for d in plan.dims if d.ref == "ch:start").extra["label"]
    assert min(lb["end"][0], lb["sym_at"][0]) >= 7 - 1e-6


BORE_RA_SECOND_SOLVE_500 = {'name': 'S48', 'part_no': 'S-48', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 60, 'diameter': 40, 'tolerance': 'm6'}, {'length': 10, 'diameter': 45}, {'length': 40, 'diameter': 55}, {'length': 40, 'diameter': 45}], 'cross_holes': [{'step': 0, 'diameter': 4}], 'bores': [{'diameter': 20, 'length': 60, 'tolerance': 'H7'}]}, 'features': [], 'auto_precision': True}


def test_bore_ra_second_solve_500():
    """孔壁 Ra 1.6 被横孔中心线（点画线）穿过：头一次整体求解时图上还有后面重试才修好的压线，整张不干净没采用；
    逐个重试后再整体求解一次，Ra 沿孔壁挪开（随机种子 500，EXTRA 第 48 个）。"""
    plan, out = _clean(BORE_RA_SECOND_SOLVE_500)
    assert out["crossings"] == [] and out["collisions"] == [] and not out.get("dash_crossings")


DIA_LEADER_STEEP_NEAR_END_500 = {'name': 'S91', 'part_no': 'S-91', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 60, 'diameter': 40}, {'length': 15, 'diameter': 45, 'tolerance': 'h7'}, {'length': 10, 'diameter': 42}, {'length': 25, 'diameter': 34, 'tolerance': 'h7'}], 'bores': [{'diameter': 14, 'tolerance': 'H7'}]}, 'features': [{'feature': 'groove', 'name': 'G2', 'type': 'circlip', 'step': 2}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 18}], 'auto_precision': True}


def test_dia_leader_steep_near_end_500():
    """轴端段（键槽占了大半）的直径线离轴端只有 1.25 mm，60°/45° 引线朝外穿出处已越过轴端，只能朝里引，
    文字被链式尺寸界线穿过：求解器给外圆直径引出也试 70°/75°，朝外引到轴端右上方（随机种子 500，EXTRA 第 91 个）。"""
    plan, out = _clean(DIA_LEADER_STEEP_NEAR_END_500)
    assert out["crossings"] == [] and out["collisions"] == []
    c = next(d for d in plan.dims if d.ref == "step3_dia").extra["dia_leader"]
    assert c["end"][0] > c["elbow"][0]


DETAIL_LABEL_INSIDE_BORDER = {'name': 'S93', 'part_no': 'S-93', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 60, 'diameter': 45, 'tolerance': 'm6'}, {'length': 40, 'diameter': 35, 'tolerance': 'k6'}, {'length': 40, 'diameter': 30}, {'length': 10, 'diameter': 25, 'tolerance': 'js6'}], 'cross_holes': [{'step': 2, 'diameter': 4}]}, 'features': [{'feature': 'groove', 'name': 'G3', 'type': 'grinding', 'step': 3}]}


def test_detail_label_inside_border():
    """局部放大图标号（罗马数字）原先只避开竖线/横线/别的标号，选中的位置伸出右图框（出图检查只查压字，漏掉）：
    标号离图框线 < 2 mm 的候选重罚。"""
    plan, out = _clean(DETAIL_LABEL_INSIDE_BORDER)
    assert out["outside"] == [] and out["frame_clashes"] == []


CALLOUT_LEADER_CLEARS_FRAME = {'name': 'S107', 'part_no': 'S-107', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 10, 'diameter': 25, 'tolerance': 'f7'}, {'length': 15, 'diameter': 30}, {'length': 80, 'diameter': 20, 'tolerance': 'js6'}, {'length': 25, 'diameter': 17}, {'length': 50, 'diameter': 14, 'tolerance': 'k6'}, {'length': 80, 'diameter': 12, 'tolerance': 'f7'}]}, 'features': [{'feature': 'groove', 'name': 'G2', 'type': 'grinding', 'step': 2}, {'feature': 'groove', 'name': 'G4', 'type': 'circlip', 'step': 4}, {'feature': 'groove', 'name': 'G5', 'type': 'undercut', 'step': 5}], 'auto_precision': True}


def test_callout_leader_clears_frame():
    """挡圈槽引出的斜引线穿过圆跳动框格（原检查只查线穿字，框格边框被穿漏掉）：线穿框格记入 crossings，
    各处重试会避开。"""
    plan, out = _clean(CALLOUT_LEADER_CLEARS_FRAME)
    assert out["crossings"] == [] and out["frame_clashes"] == []


RA_LINE_INSIDE_BORDER = {'name': 'S65', 'part_no': 'S-65', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 40, 'diameter': 17, 'tolerance': 'k6'}, {'length': 40, 'diameter': 25, 'tolerance': 'm6'}, {'length': 10, 'diameter': 30, 'tolerance': 'k6'}, {'length': 10, 'diameter': 22}, {'length': 15, 'diameter': 12, 'tolerance': 'f7'}, {'length': 25, 'diameter': 12, 'tolerance': 'h7'}], 'end_holes': [{'side': 'start', 'size': 'M6', 'depth': 9}]}, 'features': [], 'auto_precision': True}


def test_ra_line_inside_border():
    """Ra 符号的横线伸到右图框线外 0.4 mm（原检查不管出框）：出框记入 crossings，重试避开。"""
    plan, out = _clean(RA_LINE_INSIDE_BORDER)
    assert out["crossings"] == [] and out["outside"] == []


DETAIL_VIEW_ABOVE_BOTTOM_BORDER = {'name': 'S147', 'part_no': 'S-147', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 10, 'diameter': 25}, {'length': 10, 'diameter': 30}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'grinding', 'step': 0}]}


def test_detail_view_above_bottom_border():
    """挡圈槽局部放大图比断面行高：放在行中心时下沿正好压图框线、波浪边界伸出图框。选比例时纵向超出也算，
    最小比例仍超出就整体上抬。"""
    plan, out = _clean(DETAIL_VIEW_ABOVE_BOTTOM_BORDER)
    assert out["outside"] == []
    v = next(v for v in plan.views if v.type == "detail")
    assert v.origin_on_sheet[1] - v.size_mm[1] / 2 >= 10 - 1e-6


def test_revision_table_stacks_above_title_block_on_a4():
    """A4 标题栏（180 mm）左侧放不下修订表（134 mm）：原先整张修订表画到图纸外（x < 0）。改为叠在标题栏正上方、右对齐，
    技术要求栏随之上移。"""
    from cadmcp.detailing import plan_part_drawing, revision_table_origin
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    spec = {"name": "RevA4", "part_no": "R-1", "title": "修订表测试轴", "material": "45#", "base": {"type": "shaft", "steps": [
        {"length": 20, "diameter": 25}, {"length": 38, "diameter": 36}, {"length": 24, "diameter": 20}]}}
    p = resolve_part(PartSpec.model_validate(spec))
    revs = [{"rev": "A", "description": "首次发布", "date": "2026-11-20", "by": "x"},
            {"rev": "B", "description": "座长改 23", "date": "2026-12-01", "by": "x"}]
    plan = plan_part_drawing(DrawingSpec(model=p.name, revisions=revs), p)
    assert plan.sheet == "A4"
    x, y = revision_table_origin(plan)
    assert x >= 5 and y == 61
    _, out = render(plan, p)
    assert out["outside"] == [] and out["collisions"] == [] and out["crossings"] == []


SECTION_FRAME_CLEARS_T_DIM_32 = {'name': 'S23', 'part_no': 'S-23', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1, 'steps': [{'length': 25, 'diameter': 52, 'tolerance': 'k6'}, {'length': 30, 'diameter': 60, 'tolerance': 'k6'}, {'length': 40, 'diameter': 55}, {'length': 25, 'diameter': 45, 'tolerance': 'h7'}, {'length': 50, 'diameter': 40}, {'length': 80, 'diameter': 32, 'tolerance': 'f7'}]}, 'features': [{'feature': 'keyway', 'name': 'K0', 'step': 0, 'length': 18}, {'feature': 'keyway', 'name': 'K1', 'step': 1, 'length': 22}, {'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 36}], 'auto_precision': True}


def test_section_frame_clears_t_dim_32():
    """键槽对称度框格在断面左侧、与左邻断面右侧的槽深尺寸同高（左邻断面大得多）：断面中心距让出槽深尺寸带（随机种子 32，EXTRA 第 23 个）。"""
    plan, out = _clean(SECTION_FRAME_CLEARS_T_DIM_32)
    assert out["crossings"] == [] and out["collisions"] == [] and out["frame_clashes"] == [] and out["outside"] == []


SECTION_FRAME_CLEARS_DETAIL_26 = {'name': 'S28', 'part_no': 'S-28', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 80, 'diameter': 42}, {'length': 80, 'diameter': 47}, {'length': 60, 'diameter': 50, 'tolerance': 'js6'}, {'length': 50, 'diameter': 55}, {'length': 20, 'diameter': 60, 'tolerance': 'js6'}, {'length': 40, 'diameter': 55}], 'center_holes': {'type': 'B'}}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'grinding', 'step': 0}, {'feature': 'groove', 'name': 'G1', 'type': 'undercut', 'step': 1}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 45}, {'feature': 'keyway', 'name': 'K5', 'step': 5, 'length': 28}], 'auto_precision': True}


def test_section_frame_clears_detail_26():
    """断面左侧的对称度框格压到左邻局部放大图的波浪边界：放大图找位置时断面范围连框格一起算（随机种子 26，EXTRA 第 28 个）。"""
    plan, out = _clean(SECTION_FRAME_CLEARS_DETAIL_26)
    assert out["crossings"] == [] and out["collisions"] == [] and out["frame_clashes"] == [] and out["outside"] == []


SHOULDER_FRAMES_NOT_ABUTTING_16 = {'name': 'S111', 'part_no': 'S-111', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 60, 'diameter': 15, 'tolerance': 'k6'}, {'length': 15, 'diameter': 20, 'tolerance': 'k6'}, {'length': 60, 'diameter': 30, 'tolerance': 'h7'}, {'length': 15, 'diameter': 35, 'tolerance': 'f7'}, {'length': 30, 'diameter': 25}], 'cross_holes': [{'step': 3, 'diameter': 6}], 'end_holes': [{'side': 'start', 'size': 'M6', 'depth': 9}]}, 'features': [], 'auto_precision': True}


def test_shoulder_frames_not_abutting_16():
    """轴肩跳动框格平移后贴着上下相邻行的框格（原只查同一行）：框格间距 < 1 mm 记为冲突，各处平移都查上下相邻行（随机种子 16，EXTRA 第 111 个）。"""
    plan, out = _clean(SHOULDER_FRAMES_NOT_ABUTTING_16)
    assert out["crossings"] == [] and out["collisions"] == [] and out["frame_clashes"] == [] and out["outside"] == []


ELBOW_FRAME_SHIFTS_OFF_LEADER_40 = {'name': 'S16', 'part_no': 'S-16', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 15, 'diameter': 12, 'tolerance': 'js6'}, {'length': 50, 'diameter': 12, 'tolerance': 'h7'}, {'length': 10, 'diameter': 14}, {'length': 10, 'diameter': 19}, {'length': 15, 'diameter': 22, 'tolerance': 'js6'}, {'length': 10, 'diameter': 30}]}, 'features': [{'feature': 'thread', 'name': 'T5', 'step': 5, 'size': 'M30'}], 'auto_precision': True}


def test_elbow_frame_shifts_off_leader_40():
    """上一行框格的竖引线穿过轴肩跳动框格：求解器给折线框格也加沿行平移的候选（随机种子 40，EXTRA 第 16 个）。"""
    plan, out = _clean(ELBOW_FRAME_SHIFTS_OFF_LEADER_40)
    assert out["crossings"] == [] and out["collisions"] == [] and out["frame_clashes"] == [] and out["outside"] == []


DIA_LINE_INTO_FRAME_TO_LEADER_71 = {'name': 'S70', 'part_no': 'S-70', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0.5, 'steps': [{'length': 20, 'diameter': 37}, {'length': 20, 'diameter': 40}, {'length': 10, 'diameter': 35}, {'length': 10, 'diameter': 27, 'tolerance': 'js6'}, {'length': 50, 'diameter': 24}, {'length': 15, 'diameter': 19}], 'cross_holes': [{'step': 5, 'diameter': 5}], 'end_holes': [{'side': 'end', 'size': 'M6', 'depth': 9}]}, 'features': [{'feature': 'keyway', 'name': 'K4', 'step': 4, 'length': 36}, {'feature': 'groove', 'name': 'G5', 'type': 'grinding', 'step': 5}], 'auto_precision': True}


def test_dia_line_into_frame_to_leader_71():
    """抬高的直径文字使直径线伸进上方框格、框格挪不开：求解器把该直径改成引出标注（随机种子 71，EXTRA 第 70 个）。"""
    plan, out = _clean(DIA_LINE_INTO_FRAME_TO_LEADER_71)
    assert out["crossings"] == [] and out["collisions"] == [] and out["frame_clashes"] == [] and out["outside"] == []



MOVED_LEADER_CLEARS_LOWER_FRAME_46 = {'name': 'S93', 'part_no': 'S-93', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 30, 'diameter': 12, 'tolerance': 'js6'}, {'length': 20, 'diameter': 22, 'tolerance': 'm6'}, {'length': 30, 'diameter': 27, 'tolerance': 'f7'}, {'length': 30, 'diameter': 32}, {'length': 40, 'diameter': 40}], 'center_holes': {'type': 'C', 'thread': 'M16', 'thread_length': 24, 'ends': 'end'}}, 'features': [{'feature': 'groove', 'name': 'G1', 'type': 'grinding', 'step': 1}, {'feature': 'keyway', 'name': 'K3', 'step': 3, 'length': 22}], 'auto_precision': True}


def test_moved_leader_clears_lower_frame_46():
    """圆柱度框格为让开伸出的直径线把引线挪到本轴段另一处时，新引线不得穿过下一行的轴肩跳动框格（随机种子 46，EXTRA 第 93 个）。"""
    plan, out = _clean(MOVED_LEADER_CLEARS_LOWER_FRAME_46)
    assert out["crossings"] == [] and out["collisions"] == [] and out["frame_clashes"] == [] and out["outside"] == []


BORE_LEADER_RA_INSIDE_BORDER_69 = {'name': 'S9', 'part_no': 'S-9', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 1.5, 'steps': [{'length': 20, 'diameter': 25, 'tolerance': 'k6'}, {'length': 60, 'diameter': 35}, {'length': 25, 'diameter': 30, 'tolerance': 'js6'}, {'length': 30, 'diameter': 25}], 'bores': [{'diameter': 8, 'tolerance': 'H7'}]}, 'features': [{'feature': 'groove', 'name': 'G0', 'type': 'circlip', 'step': 0}, {'feature': 'keyway', 'name': 'K2', 'step': 2, 'length': 18}, {'feature': 'groove', 'name': 'G3', 'type': 'grinding', 'step': 3}], 'auto_precision': True}


def test_bore_leader_ra_inside_border_69():
    """孔径引出折线上立着 Ra（√ 高约 8.4 mm）：折线高度上限按 Ra 算，不得伸出上图框（随机种子 69，EXTRA 第 9 个，A4 竖放）。"""
    plan, out = _clean(BORE_LEADER_RA_INSIDE_BORDER_69)
    assert out["crossings"] == [] and out["collisions"] == [] and out["outside"] == []


FRAME_EXTENDS_LEFT_115 = {'name': 'S11', 'part_no': 'S-11', 'title': '测试轴', 'material': '45#', 'base': {'type': 'shaft', 'chamfer': 0, 'steps': [{'length': 50, 'diameter': 45}, {'length': 10, 'diameter': 55, 'tolerance': 'm6'}, {'length': 10, 'diameter': 50, 'tolerance': 'h7'}, {'length': 15, 'diameter': 40, 'tolerance': 'm6'}, {'length': 15, 'diameter': 35, 'tolerance': 'm6'}, {'length': 20, 'diameter': 32}]}, 'features': [{'feature': 'groove', 'name': 'G2', 'type': 'undercut', 'step': 2}, {'feature': 'groove', 'name': 'G3', 'type': 'grinding', 'step': 3}], 'auto_precision': True}


def test_frame_extends_left_115():
    """10 / 15 mm 两短轴段各挂约 31 mm 宽的跳动框格，1:1 下朝右伸怎么排都有引线穿框格：排布允许框格朝左伸
    （引线接在框格右端，frame_dx = 宽 − 7），消掉穿框（随机种子 115，EXTRA 第 11 个）。"""
    plan, out = _clean(FRAME_EXTENDS_LEFT_115)
    assert out["crossings"] == [] and out["collisions"] == [] and out["frame_clashes"] == [] and out["outside"] == []
    assert any((d.extra or {}).get("lay_dx") for d in plan.dims if d.kind == "gtol")


SPLINE_PAIR_PUSH_456 = json.loads(r'''{"name": "S86", "part_no": "S-86", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 80, "diameter": 16, "tolerance": "js6"}, {"length": 50, "diameter": 20}, {"length": 40, "diameter": 27, "tolerance": "h7"}, {"length": 25, "diameter": 30}, {"length": 40, "diameter": 20}, {"length": 50, "diameter": 15}], "cross_holes": [{"step": 3, "diameter": 8}]}, "features": [{"feature": "groove", "name": "G0", "type": "grinding", "step": 0}, {"feature": "keyway", "name": "K2", "step": 2, "length": 28}, {"feature": "groove", "name": "G3", "type": "undercut", "step": 3}, {"feature": "keyway", "name": "K4", "step": 4, "length": 28}, {"feature": "spline", "name": "SP1", "step": 1, "fit": "close_sliding", "length": 35}]}''')


def test_num_pair_push_456():
    """花键参数表让 285 长的轴改 1:2，横孔定位 12.5、键槽定位 6、退刀槽界线挤在一行：单挪数字到哪都压界线或邻近数字，
    联动把邻近数字一起推开（随机种子 456，EXTRA3 第 86 个）。"""
    plan, out = _clean(SPLINE_PAIR_PUSH_456)
    assert out["crossings"] == [] and out["collisions"] == [] and out["outside"] == []


TABLE_NO_RESERVE_391 = json.loads(r'''{"name": "S114", "part_no": "S-114", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 25, "diameter": 49}, {"length": 25, "diameter": 52, "tolerance": "m6"}, {"length": 30, "diameter": 60, "tolerance": "js6"}, {"length": 25, "diameter": 50}, {"length": 20, "diameter": 42, "tolerance": "m6"}, {"length": 25, "diameter": 37, "tolerance": "f7"}], "bores": [{"diameter": 13, "spline": {"series": "medium", "heat_treated": false}}]}, "features": [{"feature": "keyway", "name": "K2", "step": 2, "length": 22}, {"feature": "keyway", "name": "K3", "step": 3, "length": 18}]}''')
FAR_PUSH_517 = json.loads(r'''{"name": "S12", "part_no": "S-12", "title": "测试轴", "material": "45#", "base": {"type": "shaft", "chamfer": 0.5, "steps": [{"length": 15, "diameter": 44, "tolerance": "h7"}, {"length": 25, "diameter": 52}, {"length": 80, "diameter": 60, "tolerance": "h7"}, {"length": 10, "diameter": 55, "tolerance": "k6"}, {"length": 30, "diameter": 50, "tolerance": "js6"}, {"length": 80, "diameter": 45}], "cross_holes": [{"step": 1, "diameter": 5}], "bores": [{"diameter": 18, "spline": {"series": "medium", "heat_treated": true}}]}, "features": [{"feature": "keyway", "name": "K2", "step": 2, "length": 56}, {"feature": "keyway", "name": "K4", "step": 4, "length": 22}, {"feature": "keyway", "name": "K5", "step": 5, "length": 56}]}''')


def test_table_no_reserve_391():
    """内花键套 150 长：参数表按列预留 92 mm 时只能 1:2、右侧大片空白；表实际在右上角、视图不伸到那里，
    不预留重排得 1:1（随机种子 391，EXTRA3 第 114 个）。"""
    plan, out = _clean(TABLE_NO_RESERVE_391)
    assert plan.scale == 1.0
    assert out["crossings"] == [] and out["collisions"] == [] and out["outside"] == []


def test_far_push_and_spline_section_517():
    """横孔定位 12.5 两侧空隙都比数字窄、右边还竖着伸出的 Φ60 直径线：数字沿尺寸线延长到 16 mm 内的空位
    （随机种子 517，EXTRA3 第 12 个）。键槽断面图里内花键孔画齿形。"""
    plan, out = _clean(FAR_PUSH_517)
    assert out["crossings"] == [] and out["collisions"] == [] and out["outside"] == []
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.render_svg import render
    p = resolve_part(PartSpec.model_validate(FAR_PUSH_517))
    svg, _ = render(plan, p)
    assert svg.count("fill='white' stroke='none'") >= 3  # 三个断面各挖一个花键孔


DISC_T2_SHIFT_7 = json.loads(r'''{"name": "D37", "part_no": "D-37", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 250}, "thickness": 15}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 25, "positions": [[0, 0]]}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 8, "height": 5.3, "center": [0, 13.15]}}, {"feature": "hole", "name": "PC", "type": "simple", "size": 12, "pattern": {"kind": "circular", "radius": 115, "count": 3, "start_angle": 45}}, {"feature": "hole", "name": "T1", "type": "tapped", "size": "M5", "positions": [[0, 48]], "depth": 10}], "datums": [{"name": "A", "target": "hole:Bore"}], "tolerances": [{"type": "circular_runout", "value": 0.02, "target": "face:top", "datums": ["A"]}], "roughness": [{"target": "hole:Bore", "ra": 1.6}, {"target": "face:top", "ra": 3.2}]}''')


def test_disc_hub_t2_shift_7():
    """端盖轮毂键槽 d + t2 竖写数字下端压在螺孔定位尺寸 48 的水平界线上（差 0.5 mm）：数字沿尺寸线挪开
    （盘类随机种子 7 第 37 个）。"""
    plan, out = _clean(DISC_T2_SHIFT_7)
    assert out["crossings"] == [] and out["collisions"] == []


DISC_GTOL_NARROW_2 = json.loads(r'''{"name": "D15", "part_no": "D-15", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 60}, "thickness": 20}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 25, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "hole", "name": "Pin", "type": "simple", "size": 10, "positions": [[21, 0], [-21, 0]], "tolerance": "H7"}, {"feature": "chamfer", "name": "C1", "edges": "bottom_outer", "size": 0.5}], "auto_precision": true}''')


def test_disc_face_gtol_narrow_strip_2():
    """Φ60 端盖底面圆跳动：默认箭头在外缘 2 mm 实体上，框格右伸跨过 Φ60 的尺寸界线；左移框格也让不开。
    箭头挪到轴孔与销孔之间 3.5 mm 宽的实体段中点，框格随之（盘类随机种子 2 第 15 个）。"""
    plan, out = _clean(DISC_GTOL_NARROW_2)
    assert out["crossings"] == [] and out["collisions"] == [] and out["frame_clashes"] == []
    g = next(d for d in plan.dims if d.ref == "gtol:circular_runout@face:bottom")
    assert abs(g.at[0]) < 16  # 内侧窄实体段（轴孔 12.5 与销孔 16 之间）


DISC_T2_INSIDE_30 = json.loads(r'''{"name": "D49", "part_no": "D-49", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 120}, "thickness": 8}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 25, "positions": [[0, 0]]}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 8, "height": 5.3, "center": [0, 13.15]}}, {"feature": "hole", "name": "PC", "type": "clearance", "size": "M5", "pattern": {"kind": "circular", "radius": 43, "count": 6, "start_angle": 30}}, {"feature": "hole", "name": "Pin", "type": "simple", "size": 8, "positions": [[0, 26], [0, -26]], "tolerance": "H7"}]}''')
DISC_NOFIT_BORE_15 = json.loads(r'''{"name": "D91", "part_no": "D-91", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 250}, "thickness": 30}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 25, "positions": [[0, 0]]}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 8, "height": 5.3, "center": [0, 13.15]}}, {"feature": "hole", "name": "PC", "type": "counterbore", "size": "M6", "pattern": {"kind": "circular", "radius": 71, "count": 4, "start_angle": 0}}, {"feature": "boss", "name": "Spigot", "height": 5, "profile": {"shape": "circle", "diameter": 125, "center": [0, 0]}}, {"feature": "hole", "name": "Pin", "type": "simple", "size": 6, "positions": [[114, 0], [-114, 0]], "tolerance": "H7"}, {"feature": "chamfer", "name": "C1", "edges": "top_outer", "size": 1}], "auto_precision": true}''')
DISC_HOLE_RA_LEADER_33 = json.loads(r'''{"name": "D47", "part_no": "D-47", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 80}, "thickness": 8}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 25, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 8, "height": 5.3, "center": [0, 13.15]}}, {"feature": "hole", "name": "PC", "type": "clearance", "size": "M8", "pattern": {"kind": "circular", "radius": 32, "count": 3, "start_angle": 45}}], "auto_precision": true}''')


def test_disc_t2_text_between_arrows_30():
    """d+t2 数字原在尺寸线上端外，被尺寸 52 的上界线穿过：挪到两箭头之间（盘类种子 30 第 49 个）。"""
    plan, out = _clean(DISC_T2_INSIDE_30)
    assert out["crossings"] == [] and out["collisions"] == []


def test_disc_nofit_bore_datums_15():
    """圆盘中心孔无公差（不作基准 A 的配合孔）时不再用板类的左/前侧面基准：A 贴合端面（止口所在面）、
    B 中心孔轴线，销孔位置度对 A|B（盘类种子 15 第 91 个：原基准 C 悬在圆外、被尺寸线穿过）。"""
    plan, out = _clean(DISC_NOFIT_BORE_15)
    assert out["crossings"] == [] and out["collisions"] == []
    refs = {d.ref: d for d in plan.dims if d.kind in ("datum", "gtol")}
    assert "datum:C" not in refs and "datum:B" in refs
    g = next(d for d in plan.dims if d.kind == "gtol" and d.ref.startswith("gtol:position"))
    assert g.extra["cells"][2:] == ["A", "B"]


def test_disc_hole_ra_slanted_leader_33():
    """轴孔 Ra 左右水平引出都压别的孔/剖切箭头：改带箭头的斜引线指孔壁，符号立在折线上（盘类种子 33 第 47 个）。"""
    plan, out = _clean(DISC_HOLE_RA_LEADER_33)
    assert out["crossings"] == [] and out["collisions"] == []
    ra = next(d for d in plan.dims if d.ref == "ra:hole:Bore")
    assert ra.extra.get("leader_pts")


DISC_RA_AFTER_FRAME_SHIFT_47 = json.loads(r'''{"name": "D17", "part_no": "D-17", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 60}, "thickness": 30}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 20, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 6, "height": 4.8, "center": [0, 10.4]}}, {"feature": "hole", "name": "PC", "type": "tapped", "size": "M8", "pattern": {"kind": "circular", "radius": 22, "count": 3, "start_angle": 0}, "depth": 12}, {"feature": "boss", "name": "Spigot", "height": 3, "profile": {"shape": "circle", "diameter": 36, "center": [0, 0]}}], "datums": [{"name": "A", "target": "hole:Bore"}], "tolerances": [{"type": "circular_runout", "value": 0.02, "target": "face:top", "datums": ["A"]}], "roughness": [{"target": "hole:Bore", "ra": 1.6}, {"target": "face:top", "ra": 3.2}]}''')


def test_disc_face_ra_after_frame_shift_47():
    """台肩面上的圆跳动框格左移后压到先排好的引线式 Ra 3.2：框格重试后再排一次面 Ra，折线加长把符号推到框格左边
    （盘类种子 47 第 17 个）。"""
    plan, out = _clean(DISC_RA_AFTER_FRAME_SHIFT_47)
    assert out["crossings"] == [] and out["collisions"] == [] and out["frame_clashes"] == []


DISC_CALLOUT_FRAME_129 = json.loads(r'''{"name": "D19", "part_no": "D-19", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 120}, "thickness": 15}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 30, "positions": [[0, 0]]}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 8, "height": 5.3, "center": [0, 15.65]}}, {"feature": "hole", "name": "Pin", "type": "simple", "size": 10, "positions": [[29, 0], [-29, 0]], "tolerance": "H7"}], "auto_precision": true}''')
DISC_DATUM_FAR_136 = json.loads(r'''{"name": "D68", "part_no": "D-68", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 80}, "thickness": 30}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 30, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 8, "height": 5.3, "center": [0, 15.65]}}, {"feature": "hole", "name": "PC", "type": "counterbore", "size": "M8", "pattern": {"kind": "circular", "radius": 31, "count": 8, "start_angle": 45}}, {"feature": "boss", "name": "Spigot", "height": 5, "profile": {"shape": "circle", "diameter": 46, "center": [0, 0]}}, {"feature": "chamfer", "name": "C1", "edges": "bottom_outer", "size": 1}], "auto_precision": true}''')


def test_disc_callout_frame_crossed_129():
    """孔标注下挂的位置度框格被尺寸界线穿过（冲突报"框格"+位置，不报单元格文字）：也算该标注的冲突，换备选位置
    （盘类种子 129 第 19 个）。"""
    plan, out = _clean(DISC_CALLOUT_FRAME_129)
    assert out["crossings"] == [] and out["collisions"] == [] and out["frame_clashes"] == []


def test_disc_bore_datum_outside_rim_136():
    """轴孔基准 A：轴孔与凸台圆之间、凸台与外圆之间都挤满沉孔，方框引到外圆以外，引线从两孔之间穿出
    （盘类种子 136 第 68 个）。"""
    plan, out = _clean(DISC_DATUM_FAR_136)
    assert out["crossings"] == [] and out["collisions"] == []
    d = next(d for d in plan.dims if d.ref == "datum:A")
    assert d.extra["reach"] > 22


CAST_NOTES_LEFT_17 = json.loads(r'''{"name": "F17", "part_no": "F-17", "title": "测试板", "material": "QT450-10", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 300, "height": 120}, "thickness": 8}, "features": [{"feature": "hole", "name": "H0", "type": "countersink", "size": "M4", "positions": [[-120, -30], [-120, 30], [120, -30], [120, 30]]}, {"feature": "hole", "name": "H1", "type": "simple", "size": 12, "positions": [[-29, 29]], "tolerance": "H7"}, {"feature": "hole", "name": "H2", "type": "clearance", "size": "M6", "positions": [[28, 17]]}, {"feature": "hole", "name": "H3", "type": "counterbore", "size": "M4", "positions": [[-120, 0], [120, 0]]}], "category": "casting", "casting": {"process": "sand", "machined_faces": ["top"]}}''')
CAST_NOTES_PORTRAIT_82 = json.loads(r'''{"name": "F82", "part_no": "F-82", "title": "测试板", "material": "HT250", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 60, "height": 200}, "thickness": 30}, "features": [{"feature": "hole", "name": "H0", "type": "clearance", "size": "M6", "positions": [[14, 40]]}, {"feature": "hole", "name": "H1", "type": "clearance", "size": "M6", "positions": [[-15, 0], [15, 0]]}, {"feature": "hole", "name": "H2", "type": "simple", "size": 5, "positions": [[-15, -85], [-15, 85], [15, -85], [15, 85]]}, {"feature": "hole", "name": "H3", "type": "simple", "size": 20, "positions": [[-11, 40]]}, {"feature": "boss", "name": "B", "height": 15, "profile": {"shape": "circle", "diameter": 18, "center": [0, 0]}}], "category": "casting", "casting": {"process": "sand", "machined_faces": ["bottom", "top", "left"], "fillet": 2}}''')


def test_cast_notes_left_of_title_block_17():
    """铸件技术要求 7 条，写在标题栏上方会顶到 300×120 板的视图：改写在标题栏左方（GB/T 10609.1），仍 A3 1:1
    （板类 CAST 种子 1 第 17 个）。"""
    from cadmcp.detailing import notes_low, notes_origin
    plan, out = _clean(CAST_NOTES_LEFT_17)
    assert out["crossings"] == [] and out["collisions"] == []
    assert plan.sheet == "A3" and plan.scale == 1.0 and notes_low(plan) and notes_origin(plan)[1] < 20


def test_cast_notes_portrait_replan_82():
    """A4 竖放时标题栏占满宽、技术要求只能写在其上方，被视图坐标尺寸压住：多让出高度重排，换横放 A3
    （板类 CAST 种子 2 第 82 个）。"""
    plan, out = _clean(CAST_NOTES_PORTRAIT_82)
    assert out["crossings"] == [] and out["collisions"] == []
    assert plan.sheet_size[0] > plan.sheet_size[1]


PLATE_CHAMFER_ANCHOR_97 = json.loads(r'''{"name": "F97", "part_no": "F-97", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 80, "height": 120}, "thickness": 15}, "features": [{"feature": "hole", "name": "H0", "type": "countersink", "size": "M8", "positions": [[-20, -40], [-20, 40], [20, -40], [20, 40]]}, {"feature": "boss", "name": "B", "height": 15, "profile": {"shape": "rect", "width": 40, "height": 32, "center": [0, 0]}}, {"feature": "chamfer", "name": "E1", "edges": "top_outer", "size": 5}], "datums": [{"name": "A", "target": "face:bottom"}], "tolerances": [{"type": "parallelism", "value": 0.02, "target": "face:top", "datums": ["A"]}], "roughness": [{"target": "face:top", "ra": 1.6}]}''')


def test_plate_edge_chamfer_anchor_on_base_edge_97():
    """顶面外缘 C5 的引出点指底板顶面棱边（顶面有凸台时不取总高处，那里悬空、正落在平行度框格里；板类 EXTRA 种子 29 第 97 个）。"""
    plan, out = _clean(PLATE_CHAMFER_ANCHOR_97)
    assert out["crossings"] == [] and out["frame_clashes"] == []
    d = next(d for d in plan.dims if d.ref == "E1")
    assert d.at == (40.0, 15.0)


DISC_SECTION_CHORD_168 = json.loads(r'''{"name": "D57", "part_no": "D-57", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 60}, "thickness": 30}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 20, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "hole", "name": "PC", "type": "simple", "size": 16, "pattern": {"kind": "circular", "radius": 20, "count": 4, "start_angle": 22.5}}], "auto_precision": true}''')
DISC_GEAR_DATUM_KW_249 = json.loads(r'''{"name": "D53", "part_no": "D-53", "title": "齿轮", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 84}, "thickness": 20}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 20, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 6, "height": 4.8, "center": [0, 10.4]}}, {"feature": "hole", "name": "PC", "type": "counterbore", "size": "M6", "pattern": {"kind": "circular", "radius": 21, "count": 3, "start_angle": 45}}, {"feature": "chamfer", "name": "C1", "edges": "bottom_outer", "size": 1}], "gear": {"module": 2, "teeth": 40}}''')
DISC_BORE_RA_LONG_404 = json.loads(r'''{"name": "D89", "part_no": "D-89", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 80}, "thickness": 8}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 25, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 8, "height": 5.3, "center": [0, 13.15]}}, {"feature": "hole", "name": "PC", "type": "simple", "size": 12, "pattern": {"kind": "circular", "radius": 29, "count": 4, "start_angle": 30}}], "datums": [{"name": "A", "target": "hole:Bore"}], "tolerances": [{"type": "circular_runout", "value": 0.02, "target": "face:top", "datums": ["A"]}], "roughness": [{"target": "hole:Bore", "ra": 1.6}, {"target": "face:top", "ra": 3.2}]}''')
DISC_KW_WIDTH_UP_213 = json.loads(r'''{"name": "D49", "part_no": "D-49", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 160}, "thickness": 15}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 50, "positions": [[0, 0]]}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 14, "height": 5.8, "center": [0, 25.9]}}, {"feature": "hole", "name": "PC", "type": "tapped", "size": "M6", "pattern": {"kind": "circular", "radius": 72, "count": 4, "start_angle": 45}, "depth": 12}, {"feature": "boss", "name": "Spigot", "height": 3, "profile": {"shape": "circle", "diameter": 80, "center": [0, 0]}}, {"feature": "hole", "name": "T1", "type": "tapped", "size": "M6", "positions": [[0, 44]], "depth": 10}], "auto_precision": true}''')


def test_disc_section_gap_is_chord_168():
    """剖视图上偏离剖切面的分布孔只剖到一段弦：底面实体段按弦宽算，端面跳动箭头不再挤到外圆角、贴着 Φ 尺寸界线
    （盘类种子 168 第 57 个）。"""
    from cadmcp.detailing import _face_gaps
    from cadmcp.ir import PartSpec
    from cadmcp.ir.resolve import resolve_part
    plan, out = _clean(DISC_SECTION_CHORD_168)
    assert out["crossings"] == [] and out["frame_clashes"] == []
    p = resolve_part(PartSpec.model_validate(DISC_SECTION_CHORD_168))
    gaps = sorted(_face_gaps("bottom", p, "x", depth="y"))
    assert all(b - a < 15.9 for a, b in gaps if abs(a + b) > 1)  # Φ16 分布孔偏离剖切面：断开宽度小于孔径


def test_disc_gear_datum_off_keyway_text_249():
    """齿轮盘端视图基准 A 方框不压已排好的键槽宽数字（盘类种子 249 第 53 个）。"""
    _, out = _clean(DISC_GEAR_DATUM_KW_249)
    assert out["crossings"] == [] and out["collisions"] == []


def test_disc_bore_ra_long_slant_404():
    """轴孔 Ra 水平引出只能沿中心线压到外圆：改斜引线，长引线把符号放到分布圆/外圆外（盘类种子 404 第 89 个）。"""
    plan, out = _clean(DISC_BORE_RA_LONG_404)
    assert out["crossings"] == [] and out["dash_crossings"] == []
    d = next(d for d in plan.dims if d.ref == "ra:hole:Bore")
    assert "leader_pts" in d.extra


def test_disc_keyway_width_text_up_213():
    """键槽宽数字压剖切符号转折处：尺寸线连同数字上移，且不与剖切线、尺寸界线重合（盘类种子 213 第 49 个）。"""
    plan, out = _clean(DISC_KW_WIDTH_UP_213)
    assert out["crossings"] == [] and out["collisions"] == []


DISC_T2_FAR_LEFT_430 = json.loads(r'''{"name": "D76", "part_no": "D-76", "title": "端盖", "material": "45#", "base": {"type": "extrude", "profile": {"shape": "circle", "diameter": 200}, "thickness": 15}, "features": [{"feature": "hole", "name": "Bore", "type": "simple", "size": 50, "positions": [[0, 0]], "tolerance": "H7"}, {"feature": "pocket", "name": "KW", "face": "top", "depth": "through", "profile": {"shape": "rect", "width": 14, "height": 5.8, "center": [0, 25.9]}}, {"feature": "hole", "name": "PC", "type": "simple", "size": 12, "pattern": {"kind": "circular", "radius": 70, "count": 8, "start_angle": 0}}, {"feature": "hole", "name": "T1", "type": "tapped", "size": "M6", "positions": [[0, 45]], "depth": 10}, {"feature": "chamfer", "name": "C1", "edges": "bottom_outer", "size": 1}]}''')


def test_disc_t2_far_left_430():
    """d + t2 尺寸右侧被引出标注挡住、左侧近处压分布孔：左侧尺寸线外移到让开孔（盘类种子 430 第 76 个）。"""
    plan, out = _clean(DISC_T2_FAR_LEFT_430)
    assert out["crossings"] == [] and out["dash_crossings"] == []
    d = next(d for d in plan.dims if d.ref.endswith("_t") and (d.extra or {}).get("hubkw"))
    assert d.extra["sheet_pos"][0] < d.extra["sheet_pts"][0][0]


CAST_NOTES_ORD_96 = json.loads(r'''{"name": "F1", "part_no": "F-1", "title": "测试板", "material": "ZL102", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 200, "height": 120}, "thickness": 15}, "features": [{"feature": "hole", "name": "H0", "type": "clearance", "size": "M6", "positions": [[-70, 0], [70, 0]]}, {"feature": "hole", "name": "H1", "type": "countersink", "size": "M6", "positions": [[-47, -23]]}, {"feature": "hole", "name": "S1", "face": "front", "type": "tapped", "size": "M6", "depth": 10, "positions": [[0, 8]]}], "category": "casting", "casting": {"process": "die", "machined_faces": ["top"]}}''')


def test_cast_notes_clear_ordinate_labels_96():
    """铸件技术要求（8 行）写在视图右侧：避开视图右边坐标尺寸数字（"— 0"伸出 8 mm 尺寸带）（板类 CAST 种子 96 第 1 个）。"""
    plan, out = _clean(CAST_NOTES_ORD_96)
    assert out["crossings"] == [] and out["collisions"] == []


PLATE_GTOL_EDGE_SEG_51 = json.loads(r'''{"name": "F15", "part_no": "F-15", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 60, "height": 200}, "thickness": 8}, "features": [{"feature": "hole", "name": "H0", "type": "simple", "size": 20, "positions": [[-15, 0], [15, 0]], "tolerance": "H7"}, {"feature": "chamfer", "name": "E1", "edges": "top_outer", "size": 1}], "datums": [{"name": "A", "target": "face:bottom"}], "tolerances": [{"type": "parallelism", "value": 0.02, "target": "face:top", "datums": ["A"]}], "roughness": [{"target": "face:top", "ra": 1.6}]}''')


def test_plate_gtol_edge_segment_51():
    """剖视图上端面两孔之间的实体段正在图名 A-A 下：框格箭头改指面端实体段（板类 EXTRA 种子 51 第 15 个）。"""
    plan, out = _clean(PLATE_GTOL_EDGE_SEG_51)
    assert out["crossings"] == [] and out["collisions"] == []


PLATE_GENERAL_RA_DIMLINE_106 = json.loads(r'''{"name": "F97", "part_no": "F-97", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 200, "height": 120}, "thickness": 20}, "features": [{"feature": "hole", "name": "H0", "type": "counterbore", "size": "M8", "positions": [[-23, -12]]}, {"feature": "hole", "name": "H1", "type": "counterbore", "size": "M6", "positions": [[13, -15]]}, {"feature": "hole", "name": "H2", "type": "simple", "size": 10, "positions": [[-70, 0], [70, 0]], "tolerance": "H7"}, {"feature": "hole", "name": "S1", "face": "right", "type": "tapped", "size": "M8", "depth": 15, "positions": [[-30, 10], [30, 10]]}], "datums": [{"name": "A", "target": "face:bottom"}], "tolerances": [{"type": "flatness", "value": 0.02, "target": "face:top", "datums": []}], "roughness": [{"target": "face:top", "ra": 1.6}]}''')


def test_general_ra_avoids_dim_line_106():
    """"其余"粗糙度不放在剖视图总长尺寸线上（尺寸线本身算障碍）（板类 EXTRA 种子 106 第 97 个）。"""
    plan, out = _clean(PLATE_GENERAL_RA_DIMLINE_106)
    assert out["crossings"] == [] and out["collisions"] == []


PLATE_ORD_NUDGE_DATUM_214 = json.loads(r'''{"name": "F69", "part_no": "F-69", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 60, "height": 200}, "thickness": 15}, "features": [{"feature": "hole", "name": "H0", "type": "simple", "size": 20, "positions": [[-15, 0], [15, 0]], "tolerance": "H7"}, {"feature": "hole", "name": "H1", "type": "simple", "size": 8, "positions": [[12, 84]]}, {"feature": "hole", "name": "H2", "type": "clearance", "size": "M6", "positions": [[-14, -42]]}, {"feature": "hole", "name": "S1", "face": "front", "type": "tapped", "size": "M4", "depth": 10, "positions": [[0, 8]]}], "datums": [{"name": "A", "target": "face:bottom"}], "tolerances": [{"type": "parallelism", "value": 0.02, "target": "face:top", "datums": ["A"]}], "roughness": [{"target": "face:top", "ra": 1.6}]}''')


def test_ordinate_number_dodges_datum_leader_214():
    """底面实体段只剩中间一处、基准 A 引线正落在 M4 孔坐标值"30"上：数字沿边线挪开（板类 EXTRA 种子 214 第 69 个）。"""
    plan, out = _clean(PLATE_ORD_NUDGE_DATUM_214)
    assert out["crossings"] == [] and out["collisions"] == []
    assert any((d.extra or {}).get("ord_nudge") for d in plan.dims if d.kind == "ordinate")


PLATE_STEP_TURN_LETTERS_195 = json.loads(r'''{"name": "F5", "part_no": "F-5", "title": "测试板", "material": "Q235", "base": {"type": "extrude", "profile": {"shape": "rect", "width": 80, "height": 80}, "thickness": 10}, "features": [{"feature": "hole", "name": "H0", "type": "countersink", "size": "M5", "positions": [[4, -2]]}, {"feature": "hole", "name": "H1", "type": "tapped", "size": "M6", "positions": [[-10, -13]], "depth": "through"}, {"feature": "hole", "name": "PC", "type": "tapped", "size": "M5", "pattern": {"kind": "circular", "radius": 24, "count": 3, "start_angle": 90}}, {"feature": "hole", "name": "SL", "type": "slot", "size": "M6", "slot_length": 16, "slot_angle": 0, "positions": [[-28, 28]]}], "datums": [{"name": "A", "target": "face:bottom"}], "tolerances": [{"type": "flatness", "value": 0.02, "target": "face:top", "datums": []}], "roughness": [{"target": "face:top", "ra": 1.6}]}''')


def test_step_section_turn_letters_195():
    """阶梯剖两处转折挨得近：转折字母不叠在一起（让不开就省略，GB/T 4458.6）（板类 EXTRA 种子 195 第 5 个）。"""
    plan, out = _clean(PLATE_STEP_TURN_LETTERS_195)
    assert out["crossings"] == [] and out["collisions"] == []
