"""真机出图批次：从随机回归的各类零件里按类型/模式分层抽样，加上 tests/test_fuzz_layout.py 里修过的疑难样例，
打包成一个目录交给 Windows 节点跑（scripts/win/native_batch.py），回来后用 scripts/native_batch_check.py 检查。

用法：uv run python scripts/native_batch_make.py batches/sw-001 [--per 4] [--fixtures 20] [--seed 1]
输出：<目录>/manifest.json（每项 id、来源、类型）与 <目录>/specs/<id>.json（零件规格）。"""
from __future__ import annotations

import argparse
import importlib.util
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

# 类型 → 模式（与 replay 默认一致；装配另做）
COMBOS = {"plate": ("NONE", "EXTRA", "CAST"), "shaft": ("NONE", "EXTRA", "EXTRA2", "EXTRA3"),
          "disc": ("NONE", "SPLINE"), "sheet": ("NONE",), "weld": ("NONE",)}


def _replay():
    spec = importlib.util.spec_from_file_location("replay", ROOT / "scripts" / "replay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _valid(spec: dict) -> bool:
    from cadmcp.ir import PartSpec
    from cadmcp.ir.resolve import resolve_part
    try:
        resolve_part(PartSpec.model_validate(spec))
        return True
    except Exception:  # noqa: BLE001  随机规格里有故意不合法的（invalid），真机不跑
        return False


def fuzz_items(per: int, rng: random.Random, seeds: range) -> list[dict]:
    rp = _replay()
    out = []
    for kind, modes in COMBOS.items():
        for mode in modes:
            got, tries = 0, 0
            while got < per and tries < 30:
                tries += 1
                seed = rng.choice(seeds)
                path = rp.spec_path(kind, seed, mode)
                if not path.is_file():
                    rp._dump_specs((kind, seed, mode))
                if not path.is_file():
                    continue
                lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
                rng.shuffle(lines)
                for row in lines:
                    if _valid(row["spec"]):
                        out.append({"id": f"{kind}-{mode.lower()}-{seed}-{row['n']}", "source": "fuzz", "kind": kind,
                                    "mode": mode, "seed": seed, "n": row["n"], "spec": row["spec"]})
                        got += 1
                        break
    return out


def fixture_items(limit: int, rng: random.Random) -> list[dict]:
    """测试里修过的疑难样例（模块级 JSON 常量）：真机上同样要排得开。"""
    sys.path.insert(0, str(ROOT / "tests"))
    import test_fuzz_layout as t  # noqa: PLC0415
    names = sorted(k for k, v in vars(t).items() if k.isupper() and isinstance(v, dict) and "name" in v and "base" in v)
    rng.shuffle(names)
    out = []
    for k in names:
        if len(out) >= limit:
            break
        if _valid(vars(t)[k]):
            out.append({"id": f"fix-{k.lower().replace('_', '-')}", "source": "fixture", "kind": "fixture", "spec": vars(t)[k]})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out", type=Path)
    ap.add_argument("--per", type=int, default=4, help="每个类型×模式抽几个零件（缺省 4）")
    ap.add_argument("--fixtures", type=int, default=20, help="加几个测试里的疑难样例（缺省 20）")
    ap.add_argument("--seed", type=int, default=1, help="抽样随机种子（同种子同批次）")
    ap.add_argument("--seeds", default="1-600", help="从哪些随机回归种子里抽")
    a = ap.parse_args()
    lo, hi = map(int, a.seeds.split("-"))
    rng = random.Random(a.seed)
    items = fuzz_items(a.per, rng, range(lo, hi + 1)) + fixture_items(a.fixtures, rng)
    (a.out / "specs").mkdir(parents=True, exist_ok=False)
    for it in items:
        spec = it.pop("spec")
        # 零件名用批次内 id（真机工作区里文件名不重名）
        spec = {**spec, "name": "P" + it["id"].replace("-", "_")}
        (a.out / "specs" / f"{it['id']}.json").write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")
    (a.out / "manifest.json").write_text(json.dumps({"items": items}, ensure_ascii=False, indent=1), encoding="utf-8")
    kinds = {}
    for it in items:
        kinds[it["kind"]] = kinds.get(it["kind"], 0) + 1
    print(f"{len(items)} 个零件 → {a.out}：{kinds}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
