"""Conservative, local-coordinate flow proposals from PPTX block diagrams."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass

from pydantic import Field, StrictInt

from .ir.common import Strict

P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
ARROWS = {"rightArrow": (0, 1), "leftArrow": (0, -1), "downArrow": (1, 1), "upArrow": (1, -1)}
BRACES = {"leftBrace": (0, 1), "rightBrace": (0, -1)}


class FlowDiagram(Strict):
    page: StrictInt = Field(gt=0)
    group_id: StrictInt | None = Field(default=None, ge=0)


def linked_labels(slide, page, paragraphs, hidden):
    """Keep one-ended callouts separate from process dependencies and BOM quantities."""
    ids = Counter(x.get("id") for x in slide.iter(P+"cNvPr"))
    anchors = defaultdict(list)
    for anchor in paragraphs:
        number, sid, _ = anchor.split("/")
        if number == str(page):
            anchors[sid].append(anchor)
    for connector in slide.iter(P+"cxnSp"):
        if connector in hidden:
            continue
        meta = connector.find(f"{P}nvCxnSpPr/{P}cNvPr")
        attachment = connector.find(f"{P}nvCxnSpPr/{P}cNvCxnSpPr")
        line = connector.find(f"{P}spPr/{A}ln")
        if (meta is None or meta.get("hidden", "0") not in ("0", "false")
                or attachment is None or line is None or line.find(A+"noFill") is not None):
            continue
        key = meta.get("id", "")
        if not key.isdecimal() or len(key) > 10 or ids[key] != 1:
            continue
        links = [x for x in attachment if x.tag in (A+"stCxn", A+"endCxn")]
        arrows = [x.tag for x in line if x.tag in (A+"headEnd", A+"tailEnd") and
                  x.get("type", "none") != "none"]
        if len(links) != 1 or len(arrows) != 1:
            continue
        label = links[0].get("id")
        at_start = links[0].tag == A+"stCxn"
        if (arrows[0] != A+("tailEnd" if at_start else "headEnd")
                or ids[label] != 1 or len(anchors.get(label, ())) != 1):
            continue
        yield dict(anchor=anchors[label][0], connector_id=key, attached_end="start" if at_start else "end",
                   target_verified=False)


@dataclass(frozen=True)
class _Shape:
    key: str
    kind: str
    origin: tuple[int, int]
    size: tuple[int, int]
    anchor: str | None
    direction: tuple[int, int] | None

    def interval(self, axis, sign=1):
        lo = self.origin[axis]
        hi = lo + self.size[axis]
        return (lo, hi) if sign == 1 else (-hi, -lo)


def _shape(element, anchors):
    meta = element.find(f"{P}nvSpPr/{P}cNvPr")
    props = element.find(P+"spPr")
    if meta is None or props is None or meta.get("hidden", "0") not in ("0", "false"):
        raise ValueError("missing or hidden diagram shape")
    key = meta.get("id")
    if not key or not key.isascii() or not key.isdecimal() or len(key) > 10:
        raise ValueError("missing or invalid diagram shape id")
    preset = props.find(A+"prstGeom")
    kind = preset.get("prst") if preset is not None else None
    transform = props.find(A+"xfrm")
    if (transform is None or any(transform.get(k, "0") not in ("0", "false") for k in ("flipH", "flipV"))
            or transform.get("rot", "0") not in ("0", "10800000", "-10800000")):
        raise ValueError("unsupported diagram transform")
    off, ext = transform.find(A+"off"), transform.find(A+"ext")
    if off is None or ext is None:
        raise ValueError("missing diagram geometry")
    origin = (int(off.get("x", "")), int(off.get("y", "")))
    size = (int(ext.get("cx", "")), int(ext.get("cy", "")))
    if min(size) <= 0 or max(map(abs, (*origin, *size))) > 10**12:
        raise ValueError("invalid diagram geometry")
    direction = ARROWS.get(kind) or BRACES.get(kind)
    labels = anchors.get(key, [])
    if direction:
        if labels:
            raise ValueError("annotated link needs interpretation")
        if transform.get("rot", "0") != "0":
            direction = direction[0], -direction[1]
    elif kind not in ("rect", "roundRect", "flowChartProcess", "flowChartTerminator", "diamond",
                      "flowChartDecision", "ellipse") or len(labels) != 1:
        raise ValueError("expected one paragraph per process node")
    return _Shape(key, kind, origin, size, labels[0] if labels else None, direction)


def _endpoints(link, nodes):
    axis, sign = link.direction
    left, right = link.interval(axis, sign)
    top, bottom = link.interval(1-axis)
    inputs, outputs = [], []
    brace = link.kind in BRACES
    for node in nodes:
        lo, hi = node.interval(axis, sign)
        a, b = node.interval(1-axis)
        if max(a, top) >= min(b, bottom):
            continue
        if lo < right and hi > left:
            raise ValueError("link overlaps node")
        # Require a close neighbour at each end, never pick one of two contenders.
        if hi <= left and left - hi <= right - left:
            if 2*a < top + bottom < 2*b:
                inputs.append(node)
        elif lo >= right and lo - right <= right - left:
            aligned = 2*top < a + b < 2*bottom if brace else 2*a < top + bottom < 2*b
            if aligned:
                outputs.append(node)
    if len(inputs) != 1 or len(outputs) != (2 if brace else 1):
        raise ValueError("unresolved or ambiguous link endpoints")
    outputs.sort(key=lambda n: n.interval(1-axis))
    if brace:
        first, last = (n.interval(1-axis) for n in outputs)
        if first[1] > last[0] or not first[1]*2 <= top + bottom <= last[0]*2:
            raise ValueError("ambiguous brace branches")
    return inputs[0], outputs


def _extract(slide, request, paragraphs, hidden_shapes):
    tree = slide.find(f"{P}cSld/{P}spTree")
    if tree is None:
        raise ValueError("missing shape tree")
    containers = []
    for group in [tree, *tree.iter(P+"grpSp")]:
        meta = group.find(f"{P}nvGrpSpPr/{P}cNvPr")
        key = meta.get("id") if meta is not None else None
        if request.group_id is not None:
            if str(request.group_id) == key:
                containers.append((group, key))
        elif any(x.get("prst") in ARROWS or x.get("prst") in BRACES
                 for x in group.findall(f"{P}sp/{P}spPr/{A}prstGeom")):
            containers.append((group, key))
    if len(containers) != 1:
        raise ValueError("select one diagram group")
    group, key = containers[0]
    if any(shape in hidden_shapes for shape in group.findall(P+"sp")):
        raise ValueError("hidden diagram group")
    if group is not tree and not key:
        raise ValueError("missing diagram group id")
    if key and (len(key) > 10 or not key.isascii() or not key.isdecimal()):
        raise ValueError("invalid diagram group id")
    key = key or "slide"
    if any(child.tag not in (P+"sp", P+"nvGrpSpPr", P+"grpSpPr") for child in group):
        raise ValueError("mixed or nested diagram content")
    if len(group) > 258:
        raise ValueError("oversized diagram")
    anchors = defaultdict(list)
    for anchor in paragraphs:
        page, sid, _ = anchor.split("/")
        if page == str(request.page):
            anchors[sid].append(anchor)
    shapes = [_shape(s, anchors) for s in group.findall(P+"sp")]
    if len(set(s.key for s in shapes)) != len(shapes):
        raise ValueError("duplicate diagram shape id")
    nodes = [s for s in shapes if s.anchor]
    if not 2 <= len(nodes) <= 128:
        raise ValueError("expected 2 to 128 diagram nodes")
    edges, children, parents = [], {}, {}
    for link in shapes:
        if link.direction is None:
            continue
        start, ends = _endpoints(link, nodes)
        if start in children or any(end in parents for end in ends):
            raise ValueError("multiple outgoing links or merge needs review")
        children[start] = ends
        for end in ends:
            parents[end] = start
            edges.append(dict(before=start.anchor, after=end.anchor, shape_id=link.key, kind=link.kind,
                              basis="brace_candidate" if link.kind in BRACES else "block_arrow"))
    roots = [node for node in nodes if node not in parents]
    if len(roots) != 1:
        raise ValueError("no unique entry or disconnected nodes")
    pending, seen, routes = [[roots[0]]], set(), []
    while pending:
        path = pending.pop()
        node = path[-1]
        if node in seen:
            raise ValueError("repeated node")
        seen.add(node)
        if node in children:
            pending.extend([*path, end] for end in reversed(children[node]))
        else:
            routes.append(dict(name=f"候选路径-{node.key}", steps=[
                dict(id="s"+s.key, anchor=s.anchor, after=["s"+path[i-1].key] if i else [])
                for i, s in enumerate(path)]))
            if len(routes) > 16 or sum(len(r["steps"]) for r in routes) > 256:
                raise ValueError("too many diagram paths")
    if len(seen) != len(nodes):
        raise ValueError("disconnected cycle")
    return dict(group_id=key, edges=edges, routes=routes,
                shapes=[dict(id=s.key, kind=s.kind, anchor=s.anchor, origin=s.origin, size=s.size,
                             direction=s.direction) for s in shapes])


def diagram_draft(slide, request, paragraphs, hidden_shapes):
    result = dict(page=request.page, verified=False, status="hold", routes=[], edges=[])
    try:
        result.update(_extract(slide, request, paragraphs, hidden_shapes))
    except ValueError as exc:
        result["reason"] = str(exc)
    return result
