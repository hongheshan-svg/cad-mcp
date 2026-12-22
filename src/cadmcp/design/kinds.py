"""可提交对象和它们的依赖关系。单独成文件：布置对象引用 model，model 不能反向引用它。"""
from __future__ import annotations

from .layout import Layout
from .model import Concept, Requirements, Stations

KINDS = {"requirements": Requirements, "stations": Stations, "concept": Concept, "layout": Layout}
# 各对象依赖的上游对象（按依赖顺序排列，过期判断依赖这个顺序）
UPSTREAM = {"inputs": (), "requirements": ("inputs",), "stations": ("requirements",),
            "concept": ("requirements", "stations"),
            "layout": ("inputs", "requirements", "stations", "concept")}
