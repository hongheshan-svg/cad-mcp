"""Check cylindrical spans at counterbored or plain mounting sites (mm).

Use measured bore faces in part coordinates and rigid part-to-assembly poses.
Entry and inward direction are in assembly coordinates. This compares geometry
only. It does not infer threads, fastener suitability or joint strength.
"""
import argparse
import json
import sys
from pathlib import Path

# Run from a source checkout or an installed cadmcp package.
src = Path(__file__).resolve().parents[3] / "src"
if (src / "cadmcp" / "stepped_joint.py").is_file():
    sys.path.insert(0, str(src))

from cadmcp.stepped_joint import check


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    result = check(json.loads(parser.parse_args().input.read_text(encoding="utf-8-sig")))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    raise SystemExit(0 if result["matched"] == result["total"] else 1)
