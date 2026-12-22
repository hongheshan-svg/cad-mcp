"""Check the actual positions and stepped solids of a screw gauge trial."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .ir.common import Strict
from .slot_layout import Length, Position

_Point = tuple[Position, Position, Position]
_Step = tuple[Length, Length]


class GaugeOccurrence(Strict):
    instance: str = Field(min_length=1, max_length=256)
    origin_mm: _Point = Field(description="量规头顶面中心，装配坐标")
    inward: _Point = Field(description="由头顶指向杆端的单位向量，装配坐标")
    steps: tuple[_Step, _Step, _Step] = Field(description="从头顶至杆端顺序实测三段 [轴长, 直径]，mm")


class GaugeReadback(Strict):
    plan: Literal["common", "grouped"]
    source: str = Field(min_length=1, max_length=1024)
    occurrences: list[GaugeOccurrence] = Field(min_length=1, max_length=512)

    @model_validator(mode="after")
    def distinct(self):
        names = [g.instance.strip().casefold() for g in self.occurrences]
        if not self.source.strip() or not all(names) or len(set(names)) != len(names):
            raise ValueError("provide a source and unique gauge instances")
        if any(abs(math.hypot(*g.inward) - 1) > 1e-8 for g in self.occurrences):
            raise ValueError("expected unit gauge directions")
        return self


def check_gauges(groups, report, reading: GaugeReadback):
    """Use the head pose to locate each gauge independently of names and rod length."""
    from .counterbore_joint import _screen

    plan = report if reading.plan == "common" else report["grouped_plan"]
    if not plan or plan["status"] != "review":
        raise ValueError("requested gauge plan has no feasible selection")
    rows = []
    failures = []
    matched = set()
    tips = {}
    for group, choice in zip(groups, plan["groups"], strict=True):
        check = choice["selected_check"] if reading.plan == "common" else choice["check"]
        for index, site in enumerate(group.sites, 1):
            label = f"{group.prefix}_{index}"
            origin = [p - n * (site.web_mm + group.head_height_mm)
                      for p, n in zip(site.entry_mm, site.inward)]
            found = [g for g in reading.occurrences if math.dist(origin, g.origin_mm) <= 1e-5
                     and math.dist(site.inward, g.inward) <= 1e-8]
            if len(found) != 1 or found[0].instance in matched:
                failures.append(dict(site=label, reason="missing_or_ambiguous_pose"))
                continue
            gauge, = found
            matched.add(gauge.instance)
            head, grip, pilot = gauge.steps
            length = grip[0] + pilot[0]
            tips[label] = ([x + n * (head[0] + length) for x, n in zip(gauge.origin_mm, gauge.inward)],
                           site.inward)
            fields = dict(head_height=(head[0], group.head_height_mm),
                          head_diameter=(head[1], group.head_diameter_mm),
                          grip=(grip[0], site.web_mm), rod_diameter=(grip[1], group.major_mm),
                          pilot_diameter=(pilot[1], site.drill_diameter_mm),
                          length=(length, check["length_mm"]))
            wrong = [key for key, (actual, wanted) in fields.items() if abs(actual-wanted) > 1e-5]
            if wrong:
                failures.append(dict(site=label, instance=gauge.instance, reason="gauge_geometry", fields=wrong))
            row = dict(site=label, instance=gauge.instance, expected_code=check["code"],
                       expected_length_mm=check["length_mm"], measured_length_mm=length,
                       required_overlap_mm=group.min_overlap_mm)
            if "length" in wrong:
                # Equal length does not establish thread, material or supplier identity.
                candidates = []
                for option in group.options:
                    if abs(length - option.length_mm) <= 1e-5:
                        trial = _screen(group, option)
                        candidates.append(dict(code=option.code, failures=trial["failures"],
                                               overlap_min_mm=trial["overlap_min_mm"]))
                row["same_length_hypotheses"] = candidates
            rows.append(row)
    for gauge in reading.occurrences:
        if gauge.instance not in matched:
            failures.append(dict(instance=gauge.instance, reason="unexpected_gauge"))
    gaps = []
    for pair in report["opposed_pairs"]:
        left, right = pair["instances"]
        if left not in tips or right not in tips:
            continue
        start, axis = tips[left]
        end, _ = tips[right]
        gap = math.fsum((b-a)*n for a, b, n in zip(start, end, axis))
        gaps.append(dict(instances=[left, right], measured_axial_gap_mm=gap))
        if gap <= 0 or gap < report["min_opposed_gap_mm"] - 1e-5:
            failures.append(dict(instances=[left, right], reason="opposed_gauge_gap"))
    return dict(plan=reading.plan, source=reading.source, status="conflict" if failures else "review",
                opposed_gaps=gaps,
                rows=rows, failures=failures, geometry_only=True, production_release=False)
