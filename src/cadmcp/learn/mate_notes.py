"""Review explicit drawing references against a supplied pair of active part numbers."""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Annotated

from pydantic import Field, model_validator

from ..ir.common import Strict
from .textmine import MATE_ACTION

Number = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,95}$")]
Line = Annotated[str, Field(max_length=2048)]
_NEGATIVE = re.compile(r"不|禁|取消|作废|勿|无须|无需|取代|改为|替换|原用")
_LEAD = re.compile(r'(?:与|和|图号为?)\s*[:：]?\s*[“"（(]?\s*([A-Za-z0-9][A-Za-z0-9._/-]*)\s*[”"）)]?\s*$')


class MatePage(Strict):
    part_no: Number
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    page: int = Field(ge=1, strict=True)
    lines: list[Line] = Field(min_length=1, max_length=2000)


class MateReview(Strict):
    active: tuple[Number, Number]
    basis: str = Field(min_length=1, max_length=1024)
    other_numbers: list[Number] = Field(default_factory=list, max_length=256)
    pages: list[MatePage] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def consistent(self):
        numbers = [*self.active, *self.other_numbers]
        if len(set(numbers)) != len(numbers) or not self.basis.strip():
            raise ValueError("provide distinct exact drawing numbers and assembly evidence")
        if any(p.part_no not in self.active for p in self.pages):
            raise ValueError("only active drawing pages belong in the pair review")
        if sum(len(line) for p in self.pages for line in p.lines) > 1_000_000:
            raise ValueError("split large reviews by pair")
        return self


def review_mate_notes(request: MateReview) -> dict:
    first, second = request.active
    peer = {first: second, second: first}
    numbers = set([first, second, *request.other_numbers])
    sources, owners, findings = {}, {}, []
    variants = defaultdict(set)
    for page in request.pages:
        key = page.sha256, page.page
        if owners.setdefault(page.sha256, page.part_no) != page.part_no:
            raise ValueError("one file cannot represent both sides of the pair")
        if key in sources:
            if sources[key] != page.lines:
                raise ValueError("inconsistent text for the same file and page")
            continue
        sources[key] = page.lines
        variants[page.part_no].add(page.sha256)
        for i, raw in enumerate(page.lines):
            text = raw.strip()
            if not MATE_ACTION.search(text):
                continue
            start = i
            if i and re.match(r"^(?:进行)?配[作做钻铰磨]", text):
                previous = page.lines[i-1].strip()
                match = _LEAD.search(previous)
                if match and match[1] in numbers and not MATE_ACTION.search(previous):
                    start = i-1
                    text = previous + " " + text
            # Never strip a revision or infer a target from a part title.
            tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9._/-]*", text)
            refs = sorted(numbers.intersection(tokens))
            unknown = [t for t in tokens if "-" in t and any(c.isdigit() for c in t) and t not in numbers]
            explicit = re.search(r"与|和|图号|拧入|轻松放入|配[作做钻铰磨]\s*[:：]", text)
            status = "unresolved"
            if _NEGATIVE.search(text) or len(refs) > 1 or unknown or page.part_no in refs:
                status = "ambiguous"
            elif explicit and len(refs) == 1:
                status = "peer_mentioned" if refs[0] == peer[page.part_no] else "other_mentioned"
            findings.append(dict(part_no=page.part_no, sha256=page.sha256, page=page.page,
                                 lines=[start+1, i+1], text=text, numbers=refs, status=status))
    mentioned = {row["part_no"] for row in findings if row["status"] == "peer_mentioned"}
    return dict(active=list(request.active), basis=request.basis, unique_pages=len(sources),
                duplicate_pages=len(request.pages)-len(sources), variants={n: len(variants[n]) for n in peer},
                multiple_sources=[n for n in peer if len(variants[n]) > 1],
                missing_peer_mentions=[n for n in peer if n not in mentioned],
                reciprocal_mentions=len(mentioned) == 2, findings=findings,
                source_verified=False, production_release=False, review_only=True)
