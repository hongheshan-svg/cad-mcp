"""并行重跑出图随机回归（各 fuzz 脚本按 种子 × 模式 拆成独立进程，多核同时跑），只汇总有问题的组合。

  uv run python scripts/replay.py                       # 全部：轴（三种模式）、板、钣金、焊接、装配，种子 1..36
  uv run python scripts/replay.py shaft sheet --seeds 1-36 -j 8
  uv run python scripts/replay.py shaft --modes EXTRA --seeds 29,30
  uv run python scripts/replay.py --record              # 全部重跑并记下每个组合执行过哪些代码行（影响表）
  uv run python scripts/replay.py --affected            # 只重跑执行过“未提交改动处”的组合

每个组合一行进度（完成顺序），最后列出出现 overlap / dash / viewclash / crash 的组合；有则退出码 1。

影响表（.cache/replay-impact.json）按代码行记录：每个组合执行过 src/cadmcp 的哪些行（位图）。
--affected 取 --since（缺省 HEAD，即未提交的改动；已提交的当时已回归过）→ 工作区的 diff，把每处改动落到
旧版里的“锚行”：改了的语句本身；复合语句头部（if/for/with）；函数签名 → 函数体首句；else/except 行 → 其后首句；
纯插入 → 同层的前一句（插在块首则块里原首句）；模块级常量 → 读它的各行。执行过任一锚行的组合要重跑。
锚行再按记录时提交 → since 的 diff 换算行号（记录之后才改过的块取其在记录版里的前后行）。
fuzz 脚本改了则该类全部重跑；影响表里没有的源文件改了则全部重跑。按行选是近似的，每隔几轮整体 --record 兜底。"""
from __future__ import annotations

import argparse
import ast
import base64
import json
import os
import re
import subprocess
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COUNT = {"shaft": 150, "bigasm": 20}  # 每个种子的样本数（与平时手跑一致；大装配每个样例较慢）
BAD = ("overlap", "dash", "viewclash", "frame", "crash")
IMPACT = ROOT / ".cache" / "replay-impact.json"
TRACES = ROOT / ".cache" / "replay-traces"
SPECS = ROOT / ".cache" / "replay-specs"  # 各组合的样例规格（--probe 预筛用；按 fuzz 脚本内容缓存）


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=ROOT, check=True).stdout


HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)
ALL = -1  # 该文件全部行（模块级改动定位不到语句时）


def _hunks(*revs: str, path: str) -> list[tuple[int, int, int, int]]:
    """git diff -U0 的块：(旧起始, 旧行数, 新起始, 新行数)。"""
    out = _git("diff", "-U0", "--no-ext-diff", *revs, "--", path)
    return [(int(a), int(b or 1) if b != "0" else 0, int(c), int(d or 1) if d != "0" else 0)
            for a, b, c, d in HUNK.findall(out)]


def _code(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#")


class _Tree:
    """旧版源码的语句树：按行找最内层语句，给出“执行到它就说明改动处会被执行”的锚行。"""

    def __init__(self, src: str):
        self.lines = src.splitlines()
        self.mod = ast.parse(src)
        self.parent: dict[ast.AST, ast.AST] = {}
        for n in ast.walk(self.mod):
            for c in ast.iter_child_nodes(n):
                self.parent[c] = n

    @staticmethod
    def blocks(n) -> list[list[ast.stmt]]:
        out = []
        for fld in ("body", "orelse", "finalbody"):
            b = getattr(n, fld, None)
            if isinstance(b, list) and b and isinstance(b[0], ast.stmt):
                out.append(b)
        for h in getattr(n, "handlers", []) or []:
            out.append(h.body)
        for c in getattr(n, "cases", []) or []:
            out.append(c.body)
        return out

    @staticmethod
    def start(n) -> int:
        return min([n.lineno] + [d.lineno for d in getattr(n, "decorator_list", [])])

    def innermost(self, line: int):
        node = self.mod
        while True:
            for b in self.blocks(node) if node is not self.mod else [self.mod.body]:
                for s in b:
                    if self.start(s) <= line <= s.end_lineno:
                        node = s
                        break
                else:
                    continue
                break
            else:
                return None if node is self.mod else node

    def first(self, body: list[ast.stmt]) -> set[int]:
        for s in body:
            if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)):  # 跳过文档串（不产生指令）
                return self.anchors(s)
        return set()

    def anchors(self, n) -> set[int]:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):  # 签名/默认值：调用时才起作用 → 函数体首句
            return self.first(n.body) or set(range(n.lineno, n.lineno + 1))
        if isinstance(n, ast.Try) or type(n).__name__ == "TryStar":  # try: 行本身没有指令
            return self.first(n.body)
        if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant):
            p = self.parent.get(n)
            return self.anchors(p) if p is not None and p is not self.mod else set()
        bl = self.blocks(n)
        if bl:  # 复合语句：头部各行（条件/循环/with 表达式）
            return set(range(n.lineno, max(n.lineno + 1, bl[0][0].lineno)))
        return set(range(n.lineno, n.end_lineno + 1))

    def changed(self, line: int):
        """改动的旧行 → 锚行集合；None 表示模块级语句（交给调用方按常量引用处理）。"""
        n = self.innermost(line)
        if n is None:
            return {ALL}
        if self.parent.get(n) is self.mod and isinstance(n, (ast.Assign, ast.AnnAssign)):
            return None
        bl = self.blocks(n)
        if bl and not (n.lineno <= line < bl[0][0].lineno or line == n.lineno):
            # else:/except:/finally: 之类的关键字行：落到其后那一块的首句
            later = [b for b in bl if b[0].lineno > line]
            return self.first(min(later, key=lambda b: b[0].lineno)) if later else self.anchors(n)
        return self.anchors(n)

    def inserted(self, after: int, nxt: int, indent: int) -> set[int]:
        """旧行 after 与 nxt 之间插入了缩进为 indent 的代码 → 锚行集合。"""
        while after > 0 and not _code(self.lines[after - 1]):
            after -= 1
        while nxt <= len(self.lines) and not _code(self.lines[nxt - 1]):
            nxt += 1
        if indent == 0:  # 新的模块级函数/常量：只有改动过的代码会用到它
            return set()
        nxt_a = (self.changed(nxt) if nxt <= len(self.lines) else None) or set()
        s = self.innermost(after) if after > 0 else None
        n = s
        while n is not None and n is not self.mod:
            if n.col_offset == indent:  # 插在它后面、同一层：执行到它就会执行插入的代码
                return self.anchors(n) or nxt_a or {ALL}
            if n.col_offset < indent:  # 插在它的块首：块里原来的首句
                return nxt_a or self.anchors(n)
            n = self.parent.get(n)
        return nxt_a or {ALL}

def _const_refs(names: set[str], rev: str) -> dict[str, set[int]]:
    """rev 版 src/cadmcp 里读取这些模块级常量的行（常量改了，按用到它的行选组合）。"""
    out: dict[str, set[int]] = {}
    for f in _git("ls-tree", "-r", "--name-only", rev, "src/cadmcp").split():
        if not f.endswith(".py"):
            continue
        src = _git("show", f"{rev}:{f}")
        if not any(nm in src for nm in names):
            continue
        tree = ast.parse(src)
        top = {id(n) for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign))}
        defs = {x for n in tree.body if id(n) in top for x in ast.walk(n)}
        for x in ast.walk(tree):
            if (isinstance(x, ast.Name) and x.id in names and isinstance(x.ctx, ast.Load)
                    or isinstance(x, ast.Attribute) and x.attr in names) and x not in defs:
                out.setdefault(f, set()).add(x.lineno)
    return out


def changed_lines(since: str) -> tuple[dict[str, set[int]], set[str]]:
    """since → 当前工作区：({文件: since 版里的锚行（含 ALL）}, 改动的 fuzz 脚本类型)。"""
    files = set(_git("diff", "--name-only", since, "--").split()) | set(_git("ls-files", "--others", "--exclude-standard").split())
    out: dict[str, set[int]] = {}
    kinds: set[str] = set()
    consts: set[str] = set()
    for f in sorted(files):
        m = re.fullmatch(r"scripts/fuzz_(\w+)\.py", f)
        if m:
            kinds.add(m.group(1))
        if not (f.startswith("src/cadmcp/") and f.endswith(".py")):
            continue
        try:
            old = _git("show", f"{since}:{f}")
        except subprocess.CalledProcessError:
            continue  # 新文件：调用它的旧代码处必然有改动
        try:
            t = _Tree(old)
        except SyntaxError:
            out.setdefault(f, set()).add(ALL)
            continue
        new = (ROOT / f).read_text(encoding="utf-8").splitlines() if (ROOT / f).exists() else []
        acc = out.setdefault(f, set())
        for os_, oc, ns, nc in _hunks(since, path=f):
            old_code = [ln for ln in range(os_, os_ + oc) if _code(t.lines[ln - 1])]
            for ln in old_code:
                a = t.changed(ln)
                if a is None:  # 模块级常量
                    n = t.innermost(ln)
                    consts |= {x.id for tg in (n.targets if isinstance(n, ast.Assign) else [n.target])
                               for x in ast.walk(tg) if isinstance(x, ast.Name)}
                else:
                    acc |= a
            new_code = [new[ln - 1] for ln in range(ns, ns + nc) if ln <= len(new) and _code(new[ln - 1])]
            if new_code and not old_code:  # 纯插入（或把注释换成代码）
                ind = len(new_code[0]) - len(new_code[0].lstrip())
                after = os_ if oc == 0 else os_ - 1
                acc |= t.inserted(after, after + 1 + oc if oc else after + 1, ind)
    if consts:
        for f, ls in _const_refs(consts, since).items():
            out.setdefault(f, set()).update(ls)
    return {f: v for f, v in out.items() if v}, kinds


def to_base(lines: dict[str, set[int]], base: str, since: str) -> dict[str, set[int]]:
    """since 版行号 → 影响表记录时（base）的行号；since 之后才加的代码落到 base 里那一块的前后行。"""
    if _git("rev-parse", base).strip() == _git("rev-parse", since).strip():
        return lines
    out: dict[str, set[int]] = {}
    for f, ls in lines.items():
        hs = _hunks(base, since, path=f)
        acc = out.setdefault(f, set())
        for h in ls:
            if h == ALL:
                acc.add(ALL)
                continue
            delta, hit = 0, None
            for os_, oc, ns, nc in hs:
                if nc and ns <= h < ns + nc:
                    hit = set(range(max(1, os_ - 1), os_ + oc + 1))
                    break
                if (nc and ns + nc - 1 < h) or (not nc and ns < h):
                    delta += nc - oc
            acc |= hit if hit is not None else {h - delta}
    return out


_FWD: dict[tuple[str, str, str], list] = {}


def fwd_lines(f: str, ls: list[int], base: str, head: str) -> list[list[int]]:
    """影响表旧基准（base）的行号 → head 版行号（每行可能对应多行）：改动块之外按偏移平移；
    落在改过的旧行上的映射到新块的每一行（保守：改过的地方执行过就当新块都执行过）。"""
    key = (base, head, f)
    if key not in _FWD:
        _FWD[key] = _hunks(base, head, path=f) if base != head else []
    hs = _FWD[key]
    out = []
    for h in ls:
        delta, hit = 0, None
        for os_, oc, ns, nc in hs:
            if oc and os_ <= h < os_ + oc:
                hit = list(range(ns, ns + max(nc, 1)))
                break
            if (oc and os_ + oc - 1 < h) or (not oc and os_ < h):
                delta += nc - oc
        out.append(hit if hit is not None else [h + delta])
    return out


def merge_tables(tables: list[dict], head: str) -> tuple[dict, dict]:
    """多份影响表（基准可不同）合并到 head：在压缩层按编号换算，不展开样例（全量表也只要几秒）。后面的表覆盖同名组合。"""
    keyed = []  # (表, 旧编号 → 新 (文件, 行) 列表)
    allf: dict[str, set[int]] = {}
    for t in tables:
        m: list[list[tuple[str, int]]] = []
        for f, ls in t["files"].items():
            for new in fwd_lines(f, ls, t["commit"], head):
                m.append([(f, n) for n in new])
                allf.setdefault(f, set()).update(new)
        keyed.append((t, m))
    files = {f: sorted(v) for f, v in sorted(allf.items())}
    ids = _ids(files)
    combos: dict[str, str] = {}
    for t, m in keyed:
        idm = [[ids[f][n] for f, n in fl] for fl in m]
        for key, s_ in t["combos"].items():
            pre, groups = unpack_combo(s_)
            g2: dict[int, set[int]] = {}
            for bm, ks in groups:
                g2.setdefault(bm, set()).update(x for k in ks for x in idm[k])
            blob = {"pre": _enc({x for k in pre for x in idm[k]}),
                    "g": [[format(bm, "x"), _enc(ks)] for bm, ks in g2.items()]}
            combos[key] = base64.b64encode(zlib.compress(json.dumps(blob, separators=(",", ":")).encode(), 9)).decode()
    return files, combos


def _ids(files: dict[str, list[int]]) -> dict[str, dict[int, int]]:
    """影响表的 files（各文件行号表）→ {文件: {行号: 全局编号}}：按表中文件、行的顺序连续编号。"""
    out, k = {}, 0
    for f, ls in files.items():
        out[f] = {ln: k + i for i, ln in enumerate(ls)}
        k += len(ls)
    return out


def _enc(ids: list[int]) -> list[int]:
    ids = sorted(ids)
    return [b - a for a, b in zip([0] + ids, ids)]


def _dec(ds: list[int]) -> list[int]:
    out, x = [], 0
    for d in ds:
        x += d
        out.append(x)
    return out


def pack_combo(trace: dict, ids: dict[str, dict[int, int]]) -> str:
    """一个组合的轨迹 → 压缩串：模块体行 pre，以及按“哪些样例执行过”分组的行（同一函数的行大多同组）。"""
    col: dict[int, int] = {}
    for n, d in trace["samples"].items():
        for f, ls in d.items():
            for ln in ls:
                k = ids[f][ln]
                col[k] = col.get(k, 0) | 1 << int(n)
    groups: dict[int, list[int]] = {}
    for k, b in col.items():
        groups.setdefault(b, []).append(k)
    blob = {"pre": _enc([ids[f][ln] for f, ls in trace["pre"].items() for ln in ls]),
            "g": [[format(b, "x"), _enc(ks)] for b, ks in groups.items()]}
    return base64.b64encode(zlib.compress(json.dumps(blob, separators=(",", ":")).encode(), 9)).decode()


def unpack_combo(s: str) -> tuple[set[int], list[tuple[int, list[int]]]]:
    blob = json.loads(zlib.decompress(base64.b64decode(s)))
    return set(_dec(blob["pre"])), [(int(b, 16), _dec(ks)) for b, ks in blob["g"]]


def to_trace(s: str, flat: list[tuple[str, int]]) -> dict:
    """压缩串 → 轨迹（按另一份全局编号重新编码时用）。"""
    pre, groups = unpack_combo(s)
    out: dict = {"pre": {}, "samples": {}}
    for k in pre:
        out["pre"].setdefault(flat[k][0], []).append(flat[k][1])
    for b, ks in groups:
        n = 0
        while b:
            if b & 1:
                d = out["samples"].setdefault(str(n), {})
                for k in ks:
                    d.setdefault(flat[k][0], []).append(flat[k][1])
            b >>= 1
            n += 1
    return out


def seeds(text: str) -> list[int]:
    out: list[int] = []
    for part in text.split(","):
        a, _, b = part.partition("-")
        out += list(range(int(a), int(b or a) + 1))
    return out


def run(kind: str, seed: int, mode: str, record: bool = False, only: list[int] | None = None):
    env = {**os.environ, **({mode: "1"} if mode != "NONE" else {})}
    if only is not None:
        env["FUZZ_ONLY"] = ",".join(map(str, only))
    sp_ = spec_path(kind, seed, mode)
    if only is None and not sp_.is_file():  # 整组跑时顺带缓存样例规格（--probe 预筛用）
        SPECS.mkdir(parents=True, exist_ok=True)
        env["FUZZ_SPECS"] = str(sp_.with_suffix(f".{os.getpid()}.tmp"))
    t0 = time.time()
    cmd = [str(ROOT / "scripts" / f"fuzz_{kind}.py"), str(seed), str(COUNT.get(kind, 100))]
    if record:
        cmd = [str(ROOT / "scripts" / "_trace_run.py"), str(TRACES / f"{kind}-{seed}-{mode}.json"), *cmd]
    r = subprocess.run([sys.executable, *cmd], capture_output=True, text=True, env=env, cwd=ROOT)
    if "FUZZ_SPECS" in env and r.returncode == 0 and Path(env["FUZZ_SPECS"]).is_file():
        Path(env["FUZZ_SPECS"]).replace(sp_)
    head = (r.stdout.splitlines() or [""])[0] if r.returncode == 0 else f"crash(exit {r.returncode}): {r.stderr[-300:]}"
    return kind, seed, mode, head, time.time() - t0


def select(imp: dict, since: str, jobs: list, anchor: list[str] | None = None) -> tuple[list, dict, str]:
    """受改动影响的组合与样例：{组合: None（整组）或样例号列表}，以及说明。
    anchor（"文件:行号"，HEAD 版行号）：不看改动差异，只按这些行选——改动处每张图都执行、但能论证只有执行过
    这些行的样例结果会变时用（如去掉一串“无冲突就直接返回”的重试：只有走到检查之后那一行的样例受影响）。"""
    clauses: list[list[tuple[str, int]]] = []  # 带 & 的锚：同时执行过这几行的样例才选（各自换到影响表基准）
    if anchor:
        lines: dict[str, set[int]] = {}
        for a_ in anchor:
            parts = [q.rpartition(":") for q in a_.split("&")]
            if len(parts) > 1:
                cl = []
                for f_, _, ln_ in parts:
                    m_ = to_base({f_: {int(ln_)}}, imp["commit"], "HEAD").get(f_, set())
                    cl.append((f_, next(iter(m_), -1)))
                clauses.append(cl)
                continue
            f_, _, ln_ = parts[0]
            lines.setdefault(f_, set()).add(int(ln_))
        kinds: set = set()
        lines = to_base(lines, imp["commit"], "HEAD")
    else:
        lines, kinds = changed_lines(since)
        lines = to_base(lines, imp["commit"], since)
    ids = _ids(imp["files"])
    anchors: set[int] = set()
    unknown = []
    for f, ls in lines.items():
        if f not in ids:
            unknown.append(f)
            continue
        for ln in ls:
            anchors |= set(ids[f].values()) if ln == ALL else {ids[f][ln]} if ln in ids[f] else set()
    cl_ids = []
    for cl in clauses:
        if any(f not in ids or ln not in ids[f] for f, ln in cl):
            continue  # 有一行谁都没执行过：这一条选不中任何样例
        cl_ids.append([ids[f][ln] for f, ln in cl])
    only: dict = {}
    keep = []
    for j in jobs:
        key = "|".join(map(str, j))
        if unknown or j[0] in kinds or key not in imp["combos"]:
            keep.append(j)
            only[j] = None
            continue
        pre, groups = unpack_combo(imp["combos"][key])
        if pre & anchors:
            keep.append(j)
            only[j] = None
            continue
        b = 0
        for bits, ks in groups:
            if not anchors.isdisjoint(ks):
                b |= bits
        for req in cl_ids:  # 每一行的执行样例掩码（公共行 = 全部样例）取交集
            m = -1
            for r in req:
                if r in pre:
                    continue
                mr = 0
                for bits, ks in groups:
                    if r in ks:
                        mr |= bits
                m &= mr
            if m == -1:  # 全是公共行：整组
                keep.append(j)
                only[j] = None
                break
            b |= m
        else:
            m = None
        if only.get(j, 0) is None:
            continue
        if b:
            keep.append(j)
            only[j] = [n for n in range(b.bit_length()) if b >> n & 1]
    nl = sum(len(v) for v in lines.values()) + sum(len(c) for c in clauses)
    whole = sum(1 for j in keep if only[j] is None)
    ns = sum(len(only[j]) for j in keep if only[j] is not None)
    msg = (f"影响表 @ {imp['commit'][:8]}，改动相对 {since}：{nl} 处锚行（{', '.join(sorted(lines)) or '无'}）"
           + (f"、fuzz 脚本 {sorted(kinds)}" if kinds else "")
           + (f"、影响表里没有的文件 {unknown}（全部重跑）" if unknown else "")
           + f" → {len(keep)}/{len(jobs)} 组（{whole} 组整组重跑，其余共 {ns} 个样例）")
    return keep, only, msg


def spec_path(kind: str, seed: int, mode: str) -> Path:
    import hashlib
    h = hashlib.sha1()
    for f in (f"fuzz_{kind}.py", "_fuzzhook.py"):
        h.update((ROOT / "scripts" / f).read_bytes())
    return SPECS / f"{kind}-{seed}-{mode}-{h.hexdigest()[:10]}.jsonl"


def _dump_specs(job) -> None:
    kind, seed, mode = job
    out = spec_path(*job)
    if out.is_file():
        return
    tmp = out.with_suffix(".tmp")
    env = {**os.environ, **({mode: "1"} if mode != "NONE" else {}), "FUZZ_SPECS": str(tmp), "FUZZ_SPECS_ONLY": "1"}
    subprocess.run([sys.executable, str(ROOT / "scripts" / f"fuzz_{kind}.py"), str(seed), str(COUNT.get(kind, 100))],
                   capture_output=True, env=env, cwd=ROOT)
    if tmp.is_file():
        tmp.replace(out)


def probe_filter(jobs: list, only: dict, probes: list[str], since: str, nproc: int) -> tuple[list, dict, str]:
    """--probe 预筛（全局改动用）：受影响样例先只跑探针（只算被改函数的结果，不出图），旧版（since）与当前工作区
    各算一遍，结果不同（或异常不同）的样例才完整重跑。整组重跑的组合（fuzz 脚本/模块体改了）不筛。"""
    import tempfile
    t0 = time.time()
    SPECS.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(nproc) as ex:
        list(ex.map(_dump_specs, jobs))
    entries = []
    for j in jobs:
        if only.get(j) is None:
            continue
        want = set(only[j])
        sp = spec_path(*j)
        if not sp.is_file():
            continue
        for line in sp.read_text(encoding="utf-8").splitlines():
            e = json.loads(line)
            if e["n"] in want:
                entries.append({"key": f"{j[0]}|{j[1]}|{j[2]}|{e['n']}", "kind": j[0], "spec": e["spec"]})
    tmp = Path(tempfile.mkdtemp(prefix="probe-", dir=ROOT / ".cache"))
    try:
        old = tmp / "old"
        old.mkdir()
        arc = subprocess.run(["git", "archive", since, "src"], capture_output=True, cwd=ROOT, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(old)], input=arc, check=True)
        k = max(1, min(nproc, len(entries) // 200 + 1))
        chunks = [entries[i::k] for i in range(k)]
        for i, c in enumerate(chunks):
            (tmp / f"in{i}.jsonl").write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in c),
                                              encoding="utf-8")
        tasks = [(pf, i, ver) for pf in probes for i in range(k) for ver in ("old", "new")]

        def go(t):
            pf, i, ver = t
            env = dict(os.environ)
            if ver == "old":
                env["PYTHONPATH"] = str(old / "src") + os.pathsep + env.get("PYTHONPATH", "")
            out = tmp / f"{Path(pf).stem}-{i}-{ver}.json"
            r = subprocess.run([sys.executable, str(ROOT / "scripts" / "_probe_run.py"), pf, str(tmp / f"in{i}.jsonl"),
                                str(out)], capture_output=True, text=True, env=env, cwd=ROOT)
            if r.returncode != 0:
                raise RuntimeError(f"探针 {pf} 出错：{r.stderr[-500:]}")
            return t, json.loads(out.read_text(encoding="utf-8"))
        with ThreadPoolExecutor(nproc) as ex:
            res = dict(ex.map(go, tasks))
        for (pf, i, ver), d in res.items():  # 确认旧版真的用了解出来的源码
            assert (str(old) in d["__src__"]) == (ver == "old"), (ver, d["__src__"])
        changed: set[str] = set()
        for pf in probes:
            for i in range(k):
                a_, b_ = res[(pf, i, "old")], res[(pf, i, "new")]
                changed |= {key for key in b_ if key != "__src__" and a_.get(key) != b_[key]}
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    keep, only2 = [], {}
    for j in jobs:
        if only.get(j) is None:
            keep.append(j)
            only2[j] = None
            continue
        ns = [n for n in only[j] if f"{j[0]}|{j[1]}|{j[2]}|{n}" in changed]
        if ns:
            keep.append(j)
            only2[j] = ns
    ns_ = sum(len(v) for v in only2.values() if v is not None)
    msg = (f"探针预筛（{', '.join(Path(p).stem for p in probes)}）：{len(entries)} 个样例 → 结果有变的 {ns_} 个，"
           f"{len(keep)} 组要完整重跑（预筛用时 {time.time() - t0:.0f}s）")
    return keep, only2, msg


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("kinds", nargs="*", default=["shaft", "plate", "sheet", "weld", "asm", "bigasm", "disc"])
    ap.add_argument("--seeds", default=None, help="缺省 1-36；--affected 时缺省为影响表记录过的全部种子")
    ap.add_argument("--modes", default="NONE,EXTRA,EXTRA2,EXTRA3", help="只对轴类有效")
    ap.add_argument("--disc-modes", default="NONE,SPLINE", help="只对盘类有效（SPLINE = 齿轮花键轴孔）")
    ap.add_argument("--plate-modes", default="NONE,EXTRA,CAST", help="只对板类有效（EXTRA = 扩展特征，CAST = 铸件 + 毛坯图）")
    ap.add_argument("-j", "--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--record", action="store_true", help="全部重跑并记录影响表（每个组合每个样例执行过的代码行）")
    g.add_argument("--affected", action="store_true", help="只重跑受当前改动影响的组合与样例")
    ap.add_argument("--since", default=None, help="--affected 的改动基准（缺省 HEAD：只看未提交的改动，已提交的当时已回归过）")
    ap.add_argument("--list", action="store_true", help="只列出要跑的组合，不跑")
    ap.add_argument("--anchor", action="append", default=[], metavar="文件:行号[&文件:行号…]",
                    help="--affected 不看改动差异，只重跑执行过这些行（HEAD 版行号）的样例；用 & 连起来的要同时执行过；用法见 select()")
    ap.add_argument("--sample", type=int, default=0, metavar="N",
                    help="--affected 选中的样例里按固定随机种子均匀抽 N 个先跑（全局改动先看个大概；结论以全量为准）")
    ap.add_argument("--probe", action="append", default=[], metavar="探针.py",
                    help="--affected 的预筛（全局改动用）：探针 probe(spec, kind) 只算被改函数的结果，"
                         "新旧两版结果不同的样例才完整重跑；可给多个。写法见 scripts/probes/")
    a = ap.parse_args()
    imp = None
    if a.affected:
        imp = json.loads(IMPACT.read_text(encoding="utf-8")) if IMPACT.is_file() else None
        if not imp or "files" not in imp or imp.get("v") != 2:
            print("没有影响表（或是旧格式）：先跑一次 --record", file=sys.stderr)
            return 2
    if a.seeds is None and imp is not None:  # 影响表记录过的全部种子（不只缺省的 1-36）
        seed_list = sorted({int(c.split("|")[1]) for c in imp["combos"]})
    else:
        seed_list = seeds(a.seeds or "1-36")
    jobs = [(k, s, m) for k in a.kinds for s in seed_list
            for m in (a.modes.split(",") if k == "shaft" else a.disc_modes.split(",") if k == "disc"
                      else a.plate_modes.split(",") if k == "plate" else ["NONE"])]
    only: dict = {}
    if a.affected:
        jobs, only, msg = select(imp, a.since or "HEAD", jobs, a.anchor)
        print(msg, flush=True)
        if a.probe and jobs:
            jobs, only, msg = probe_filter(jobs, only, a.probe, a.since or "HEAD", a.jobs)
            print(msg, flush=True)
        if a.sample and jobs:
            import random
            pool = [(j, n) for j in jobs if only.get(j) is not None for n in only[j]]
            pick = set(random.Random(12345).sample(pool, min(a.sample, len(pool))))
            only2 = {j: sorted(n for j2, n in pick if j2 == j) for j in jobs if only.get(j) is not None}
            jobs = [j for j in jobs if only.get(j) is None or only2.get(j)]
            only = {j: (None if only.get(j) is None else only2[j]) for j in jobs}
            print(f"抽样：{len(pool)} 个样例里抽 {len(pick)} 个（{len(jobs)} 组）", flush=True)
        if not jobs:
            print("全部干净（没有受影响的组合）")
            return 0
    if a.list:
        from collections import Counter
        print(dict(Counter(j[0] for j in jobs)), len(jobs), "组")
        return 0
    if a.record:
        TRACES.mkdir(parents=True, exist_ok=True)
    jobs.sort(key=lambda j: (only.get(j) is not None, j[0] != "shaft"))  # 整组的、轴类的最慢，先排
    t0, bad = time.time(), []
    with ThreadPoolExecutor(a.jobs) as ex:
        futs = [ex.submit(run, *j, a.record, only.get(j)) for j in jobs]
        for n, f in enumerate(as_completed(futs), 1):
            kind, seed, mode, head, dt = f.result()
            hit = head.startswith("crash") or any(re.search(rf"'{b}'", head) for b in BAD)
            if hit:
                bad.append((kind, seed, mode, head))
            o = only.get((kind, seed, mode))
            print(f"[{n}/{len(jobs)}] {kind} {seed} {mode}{f' ({len(o)} 样例)' if o is not None else ''} {dt:.0f}s "
                  f"{'!! ' if hit else ''}{head}", flush=True)
    print(f"\n{len(jobs)} 组，用时 {time.time() - t0:.0f}s，{a.jobs} 并行")
    for kind, seed, mode, head in sorted(bad):
        print(f"BAD {kind} {seed} {mode}: {head}")
    print("全部干净" if not bad else f"{len(bad)} 组有问题")
    if a.record:  # 影响表：执行过的行统一编号（files: 各文件行号表，顺序即编号），各组合存压缩的分组轨迹
        head = _git("rev-parse", "HEAD").strip()
        runs: dict[str, dict] = {}
        for k, s_, m in jobs:
            tf = TRACES / f"{k}-{s_}-{m}.json"
            if tf.is_file():
                d = json.loads(tf.read_text(encoding="utf-8"))
                if isinstance(d, dict) and "samples" in d:
                    runs[f"{k}|{s_}|{m}"] = d
        allf: dict[str, set[int]] = {}
        for d in runs.values():
            for part in [d["pre"], *d["samples"].values()]:
                for f, ls in part.items():
                    allf.setdefault(f, set()).update(ls)
        files = {f: sorted(v) for f, v in sorted(allf.items())}
        ids = _ids(files)
        new = {"commit": head, "files": files, "combos": {key: pack_combo(d, ids) for key, d in runs.items()}}
        old = json.loads(IMPACT.read_text(encoding="utf-8")) if IMPACT.is_file() else None
        # 分批记录：合并旧表（基准不同时行号先换到 HEAD；本次重跑的组合覆盖旧的）
        files, combos = merge_tables([old, new], head) if old and old.get("v") == 2 else (files, new["combos"])
        IMPACT.write_text(json.dumps({"v": 2, "commit": head, "files": files, "combos": combos}), encoding="utf-8")
        print(f"影响表已写入 {IMPACT.relative_to(ROOT)}：{len(combos)} 组、{sum(map(len, files.values()))} 行")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
