"""scripts/replay.py 影响表：压缩、合并（分批记录时旧表不能丢）。"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import replay as R  # noqa: E402


def _table(commit, traces):
    allf = {}
    for d in traces.values():
        for part in [d["pre"], *d["samples"].values()]:
            for f, ls in part.items():
                allf.setdefault(f, set()).update(ls)
    files = {f: sorted(v) for f, v in sorted(allf.items())}
    ids = R._ids(files)
    return {"v": 2, "commit": commit, "files": files, "combos": {k: R.pack_combo(d, ids) for k, d in traces.items()}}


def _back(t, key):
    flat = [(f, ln) for f, ls in t["files"].items() for ln in ls]
    tr = R.to_trace(t["combos"][key], flat)
    return {"pre": {f: sorted(v) for f, v in tr["pre"].items()},
            "samples": {n: {f: sorted(v) for f, v in d.items()} for n, d in tr["samples"].items()}}


def test_merge_keeps_old_combos_and_new_overrides():
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=ROOT).stdout.strip()
    a = {"pre": {"x.py": [1]}, "samples": {"0": {"x.py": [5, 6]}, "2": {"x.py": [6, 9], "y.py": [3]}}}
    b = {"pre": {}, "samples": {"1": {"y.py": [4]}}}
    c = {"pre": {}, "samples": {"0": {"x.py": [7]}}}
    old = _table(head, {"shaft|1|NONE": a, "plate|1|NONE": b})
    new = _table(head, {"plate|1|NONE": c})
    files, combos = R.merge_tables([old, new], head)
    t = {"files": files, "combos": combos}
    assert sorted(combos) == ["plate|1|NONE", "shaft|1|NONE"]
    assert _back(t, "shaft|1|NONE") == a
    assert _back(t, "plate|1|NONE") == c


def test_fwd_lines_shifts_and_expands(monkeypatch):
    # 旧 10–11 两行改成新 10–13 四行（+2）；旧 20 后插入 1 行（新 23 处）
    monkeypatch.setattr(R, "_hunks", lambda *r, path: [(10, 2, 10, 4), (20, 0, 23, 1)])
    R._FWD.clear()
    out = R.fwd_lines("z.py", [5, 10, 12, 20, 21], "a", "b")
    R._FWD.clear()
    assert out == [[5], [10, 11, 12, 13], [14], [22], [24]]
