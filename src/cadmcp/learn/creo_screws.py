"""Look up literal saved screw markings. No inference of dimensions or allocation."""
import json
from pathlib import Path
import re

_SIZE = re.compile(r"M([1-9][0-9]{0,2})\s*[X×*]\s*([1-9][0-9]{0,3})", re.I)
_HEAD = {
    "内六角圆柱头螺钉": "socket_cap", "圆柱头内六角螺钉": "socket_cap",
    "内六角沉头螺钉": "countersunk", "内六角平圆头螺钉": "button",
    "外六角螺丝": "external_hex", "外六角螺栓": "external_hex",
    "内六角紧定螺钉": "set_screw",
}


def screw_candidates(corpus: Path, size: str) -> dict:
    return lookup_screws(corpus, [size])[0]


def lookup_screws(corpus: Path, sizes: list[str], *, limit=None) -> list[dict]:
    """Resolve multiple literal sizes in one pass. The last record for each path wins."""
    if not 1 <= len(sizes) <= 48 or (limit is not None and not 1 <= limit <= 50):
        raise ValueError("每次查询 1 至 48 个规格，各规格最多返回 1 至 50 份候选")
    queries = {}
    for size in sizes:
        query = _SIZE.fullmatch(size.strip())
        if not query or query.groups() in queries:
            raise ValueError("规格须为不重复的 M4x8 形式的整数标记")
        queries[query.groups()] = {}
    # Only retain matching rows. Later failed or nonmatching scans revoke earlier hits.
    latest = {}
    with corpus.open(encoding="utf-8-sig") as stream:
        for n, line in enumerate(stream, 1):
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("abs"), str) or not row["abs"]:
                raise ValueError(f"第 {n} 行缺少来源路径")
            path = row["abs"]
            latest.pop(path, None)
            if (row.get("source") != "creo" or row.get("status") != "ok"
                    or row.get("read_level") != "saved_metadata" or row.get("kind") != "part"
                    or row.get("subtype") or not re.fullmatch("[0-9a-f]{64}", str(row.get("sha256")))):
                continue
            props = row.get("properties") or {}
            partno = props.get("PARTNO", "")
            mark = _SIZE.match(partno)
            if not mark or mark.groups() not in queries:
                continue
            # Reject decimal continuations, extra sizes, and ambiguous trailing text.
            if not re.fullmatch(r"(?:[ _]+(?:GB|ISO|DIN)[ ]?[0-9]+(?:\.[0-9]+)?)?",
                                partno[mark.end():], re.I):
                continue
            nominal = mark.group(1)
            desc = props.get("DESCRIPTION", "")
            head = _HEAD.get(desc.removeprefix("M" + nominal), "unknown")
            issues = row.get("issues", [])
            if any(i.endswith((":DESCRIPTION", ":PARTNO")) for i in issues):
                head = "unknown"
            hit = dict(sha256=row["sha256"], partno=partno, description=desc,
                       head=head, issues=issues, offsets=row.get("evidence", {}).get("properties", {}))
            latest[path] = (mark.groups(), hit)
    by_digest = {}
    for path, (size, hit) in sorted(latest.items()):
        if by_digest.setdefault(hit["sha256"], size) != size:
            raise ValueError("相同哈希对应多个规格，请重新清查")
        queries[size][path] = hit
    return [_group(k, v, limit) for k, v in queries.items()]


def _group(size, latest, limit):
    nominal, second = size
    groups = {}
    for path, hit in latest.items():
        group = groups.setdefault(hit["sha256"], dict(**hit, paths=[]))
        if any(hit[key] != group[key] for key in hit):
            raise ValueError("相同哈希的保存信息冲突，请重新清查")
        group["paths"].append(path)
    candidates = list(groups.values())
    if limit is not None:
        candidates = [dict(g, paths=g["paths"][:limit], path_count=len(g["paths"])) for g in candidates[:limit]]
    return dict(marking=f"M{nominal}x{second}", paths=len(latest), unique_files=len(groups),
                heads=sorted({g["head"] for g in groups.values()}), candidates=candidates,
                read_level="saved_metadata", length_basis_verified=False, geometry_verified=False,
                allocation_verified=False, production_release=False)
