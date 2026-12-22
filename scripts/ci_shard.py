"""CI 分片：把测试文件按耗时均分成几份，每台机器跑一份。

用法：python scripts/ci_shard.py 2/4        打印第 2 份的测试文件（共 4 份）
      python scripts/ci_shard.py --record 报告.xml   用 pytest --junitxml 的报告刷新耗时表

耗时表 tests/shard_seconds.json 只影响分得匀不匀，不影响跑哪些：没有记录的新文件按中位数估，照样分进某一份。"""
from __future__ import annotations

import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TABLE = ROOT / "tests" / "shard_seconds.json"


def test_files() -> list[str]:
    return sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").rglob("test_*.py"))


def split(files: list[str], seconds: dict[str, float], total: int) -> list[list[str]]:
    """从最慢的文件开始，每次放进当前总耗时最少的一份。"""
    default = statistics.median(seconds.values()) if seconds else 1.0
    loads, shards = [0.0] * total, [[] for _ in range(total)]
    for name in sorted(files, key=lambda f: (-seconds.get(f, default), f)):
        k = loads.index(min(loads))
        shards[k].append(name)
        loads[k] += seconds.get(name, default)
    return shards


def record(report: Path) -> dict[str, float]:
    import xml.etree.ElementTree as ET
    known, spent = set(test_files()), defaultdict(float)
    for case in ET.parse(report).iter("testcase"):
        parts = case.get("classname", "").split(".")
        for n in range(len(parts), 0, -1):  # 测试类的名字跟在模块名后面
            name = "/".join(parts[:n]) + ".py"
            if name in known:
                spent[name] += float(case.get("time") or 0)
                break
    return {k: round(v, 1) for k, v in sorted(spent.items())}


def main(argv: list[str]) -> None:
    if argv[0] == "--record":
        TABLE.write_text(json.dumps(record(Path(argv[1])), indent=0) + "\n", encoding="utf-8")
        return
    index, total = map(int, argv[0].split("/"))
    if not 1 <= index <= total:
        raise SystemExit(f"分片编号应在 1 到 {total} 之间：{argv[0]}")
    seconds = json.loads(TABLE.read_text(encoding="utf-8")) if TABLE.is_file() else {}
    print("\n".join(split(test_files(), seconds, total)[index - 1]))


if __name__ == "__main__":
    main(sys.argv[1:])
