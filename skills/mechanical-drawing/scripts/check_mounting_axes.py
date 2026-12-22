"""Pair projected fastener axes on a single mounting plane. No fit or thread inference."""
import argparse
import json
import math
from collections import Counter
from pathlib import Path


def _sites(rows, label):
    if not isinstance(rows, list):
        raise ValueError(f"{label} must be an array")
    sites = {}
    for row in rows:
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or not key.strip() or key in sites:
            raise ValueError(f"{label} needs unique nonempty string IDs")
        xy = row.get("xy_mm")
        if not isinstance(xy, list) or len(xy) != 2 or not all(
            type(v) in (int, float) and math.isfinite(v) for v in xy
        ):
            raise ValueError(f"{key} needs two finite coordinates in mm")
        sites[key] = xy
    return sites


def check(data):
    """XY coordinates are already projected in one common frame, normal axes only."""
    if not isinstance(data, dict):
        raise ValueError("expected one mounting interface")
    limit = data.get("epsilon_mm")
    if type(limit) not in (float, int) or not math.isfinite(limit) or limit < 0:
        raise ValueError("epsilon_mm must be a finite nonnegative comparison threshold")
    hardware = _sites(data.get("hardware"), "hardware")
    holes = _sites(data.get("holes"), "holes")
    if not hardware:
        raise ValueError("hardware must contain at least one axis")
    candidates = {}
    uses = Counter()
    for key, point in hardware.items():
        matches = [hole for hole, center in holes.items() if math.dist(point, center) <= limit]
        candidates[key] = matches
        uses.update(matches)
    rows = []
    paired = set()
    for key, matches in candidates.items():
        row = {"id": key, "candidates": matches}
        if not matches:
            row["status"] = "unmatched"
        elif len(matches) > 1 or uses[matches[0]] > 1:
            row["status"] = "ambiguous"
        else:
            hole = matches[0]
            paired.add(hole)
            row.update(status="paired", offset_mm=math.dist(hardware[key], holes[hole]))
        rows.append(row)
    return {
        "paired": len(paired),
        "review": len(rows) - len(paired),
        "axes": rows,
        "unpaired_holes": [h for h in holes if h not in paired],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("interface", type=Path)
    args = parser.parse_args()
    try:
        result = check(json.loads(args.interface.read_text(encoding="utf-8-sig")))
    except (ValueError, OSError, OverflowError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(bool(result["review"] or result["unpaired_holes"]))


if __name__ == "__main__":
    raise SystemExit(main())
