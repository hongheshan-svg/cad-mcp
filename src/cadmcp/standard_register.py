"""Cross-check a selected standard-parts register against active model occurrences."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import PureWindowsPath


def _rows(books, book, sheet, header):
    source, = [b for b in books if b["file"] == book]
    table, = [s for s in source["sheets"] if s["name"] == sheet]
    entries = table["rows"]
    if (len(entries) > 10000 or any(type(n) is not int or n < 1 or not isinstance(c, list)
                                    for n, c in entries) or len({n for n, _ in entries}) != len(entries)):
        raise ValueError("invalid worksheet row register")
    labels, = [cells for n, cells in entries if n == header]
    notes = [i for i, value in enumerate(labels) if value == "备注"]
    columns = []
    for label in ("产品名称", "规格型号", "品牌", "单位", "需求数量", "零件类型"):
        index, = [i for i, value in enumerate(labels) if value == label]
        columns.append(index)
    for n, cells in sorted(entries):
        if n <= header:
            continue
        name, code, maker, unit, count, kind = (cells[i] if i < len(cells) else None for i in columns)
        if all(x in (None, "") for x in (name, code, maker, unit, count, kind)):
            continue
        if not all(isinstance(x, str) and x.strip() for x in (code, name, unit, kind)):
            raise ValueError("missing standard part identity")
        if (type(count) not in (int, float) or not 0 < count <= 1e9 or count != int(count)
                or kind.strip() != "标准件" or not isinstance(maker, (type(None), str))):
            raise ValueError("expected a standard-parts sheet with positive integer quantities")
        digest = sha256(json.dumps(cells, ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        has_note = any(i < len(cells) and cells[i] not in ("", None) for i in notes)
        yield dict(row=n, name=name.strip(), model=code.strip(), maker=maker, unit=unit.strip(), has_note=has_note,
                   quantity=int(count), row_sha256=digest)


def reconcile(data, books, book, sheet, header):
    """Only count a complete model token once. Accessory labels are not quantities."""
    records = list(_rows(books, book, sheet, header))
    if not records:
        raise ValueError("empty standard parts list")
    jobs = data["jobs"]
    labels = defaultdict(list)
    titles = defaultdict(set)
    for r in records:
        labels[r["model"]].append(r["row"])
        titles[r["model"]].add(r["name"])
    direct, accessory = defaultdict(list), defaultdict(list)
    conflicts = set()
    for key, job in jobs.items():
        if job["is_root"]:
            continue
        stem = PureWindowsPath(job["model"]).stem.strip()
        candidates = {}
        # Index exact names and delimiters rather than scanning the order for each occurrence.
        for start in [0] + [i+1 for i, c in enumerate(stem) if c == " "]:
            title, label = stem[:start].strip(), stem[start:]
            if label in labels and (not title or title in titles[label]):
                candidates[label, "exact"] = []
            for pos, c in enumerate(label):
                if c != "+":
                    continue
                token = label[:pos]
                if (token in labels and (not title or title in titles[token])
                        and all(label[pos+1:].split("+"))):
                    candidates[token, "bundle"] = label[pos+1:].split("+")
        if len(candidates) > 1:
            conflicts.add(key)
        for token, match in sorted(candidates):
            direct[token].append((key, match))
            if match == "bundle":
                # The evidence only locates a host. There may be zero, one or several
                # accessories at each location, including separately modelled units.
                for child in set(candidates[token, match]) & labels.keys():
                    accessory[child].append(key)

    affected = set()
    for r in records:
        code = r["model"]
        links = direct[code]
        hosts = sorted(set(accessory[code]))
        issues = []
        if len(labels[code]) != 1:
            issues.append("duplicate_order_model")
        if len(links) > 1 or any(k in conflicts for k, _ in links):
            issues.append("ambiguous_model")
        if not links and not hosts:
            issues.append("no_active_match")
        if hosts:
            issues.append("accessory_count_unknown")
        if r["unit"].casefold() not in ("pcs", "个", "件"):
            issues.append("unit_scope")
        if any(jobs[k]["purchase"] for k, _ in links):
            issues.append("other_purchase_scope")
        if not r["maker"] or not r["maker"].strip():
            issues.append("maker_missing")
        count = None
        if len(links) == 1 and not set(issues).difference({"maker_missing"}):
            count = jobs[links[0][0]]["instances"]
            if count != r["quantity"]:
                issues.append("quantity_difference")
        if any(mode == "bundle" for _, mode in links):
            issues.append("bundle_scope")
        r.update(matches=[dict(job=k, role=mode, instances=jobs[k]["instances"]) for k, mode in sorted(links)],
                 accessory_hosts=hosts, host_instances=sum(jobs[k]["instances"] for k in hosts),
                 active_count=count, issues=issues,
                 order_minus_active=None if count is None else r["quantity"]-count,
                 purchase_authorized=False, selection_verified=False)
        for k in {k for k, _ in links}.union(hosts):
            affected.add(k)
            jobs[k].setdefault("standard_evidence", []).append(dict(
                book=book, sheet=sheet, row=r["row"], row_sha256=r["row_sha256"], model=code,
                role="accessory_host" if k in hosts else dict(links)[k], issues=issues,
                active_count=count, quantity=r["quantity"], maker=r["maker"], unit=r["unit"], name=r["name"]))
    data["standard_parts"] = records
    data["summary"]["standard_parts"] = dict(
        rows=len(records), linked_jobs=len(affected),
        linked_instances=sum(jobs[k]["instances"] for k in affected),
        comparable_rows=sum(r["active_count"] is not None for r in records),
        equal_rows=sum(r["order_minus_active"] == 0 for r in records),
        issues=dict(Counter(i for r in records for i in r["issues"])),
        purchase_authorized=False, selection_verified=False)
