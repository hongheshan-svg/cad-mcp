"""指定输出目录：校验、已登记区域、会话目录布局。

给了 output_dir 时的布局：
  <output_dir>/<project>/模型图纸/   原生模型、工程图、规格
  <output_dir>/<project>/导出/       PDF、STEP、BOM 等
  <output_dir>/发布/<project>/<版次>/
src 只读副本、snapshots、changeset.jsonl 仍在 <workspace_root>/<change_id>/。

只登记本平台创建的子目录（不是整个 output_dir），记录在 <workspace_root>/output-areas.json；
目录已不存在的条目不生效。
"""
from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterable
from pathlib import Path
from tempfile import NamedTemporaryFile

from .errors import POLICY_DENIED, SPEC_INVALID, CadError

REGISTRY = "output-areas.json"
LAYOUT = "layout.json"
MODEL_DIR = "模型图纸"
EXPORT_DIR = "导出"
RELEASE_DIR = "发布"
_KINDS = ("sessions", "releases")
_HINT = "填 AI 软件当前项目文件夹的绝对路径；没有就问用户存哪里"
_cache: dict[Path, tuple[tuple[int, int, int], dict[str, list[Path]]]] = {}


# ---------- 登记 ----------
def registered(workspace_root: Path) -> dict[str, list[Path]]:
    """登记过的区域（含目录已不存在的）。文件损坏时报错，不当作没有登记。"""
    path = workspace_root / REGISTRY
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {kind: [] for kind in _KINDS}
    stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
    if (hit := _cache.get(path)) and hit[0] == stamp:
        return hit[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        areas = {kind: [Path(p) for p in data[kind]] for kind in _KINDS}
        if not all(p.is_absolute() for rows in areas.values() for p in rows):
            raise ValueError("expected absolute paths")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CadError(POLICY_DENIED, f"输出目录登记文件读不出来：{path}（{exc}）",
                       hint="请管理员检查该文件；修好前不能确认哪些文件是本平台的产物") from exc
    _cache[path] = (stamp, areas)
    return areas


def existing(workspace_root: Path, kind: str) -> list[Path]:
    return [p for p in registered(workspace_root)[kind] if p.is_dir()]


def _save(workspace_root: Path, areas: dict[str, list[Path]]) -> None:
    workspace_root.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=workspace_root, prefix=".output-areas-",
                                delete=False) as handle:
            temporary = Path(handle.name)
            json.dump({"version": 1, **{kind: [str(p) for p in areas[kind]] for kind in _KINDS}},
                      handle, ensure_ascii=False, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, workspace_root / REGISTRY)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        _cache.pop(workspace_root / REGISTRY, None)


def register(workspace_root: Path, *, sessions: Iterable[Path] = (), releases: Iterable[Path] = ()) -> None:
    areas = {kind: list(rows) for kind, rows in registered(workspace_root).items()}
    for kind, added in (("sessions", sessions), ("releases", releases)):
        areas[kind] += [p for p in added if p not in areas[kind]]
    _save(workspace_root, areas)


def unregister(workspace_root: Path, paths: Iterable[Path]) -> None:
    gone = set(paths)
    areas = registered(workspace_root)
    _save(workspace_root, {kind: [p for p in rows if p not in gone] for kind, rows in areas.items()})


# ---------- 路径关系 ----------
def _same(a: Path, b: Path) -> bool:
    # 只用于拒绝，大小写不同一律当作同一个目录
    if str(a).casefold() == str(b).casefold():
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def contains(outer: Path, inner: Path) -> bool:
    """inner 就是 outer 或在它里面；符号链接、大小写和 .. 都绕不过。"""
    outer, inner = outer.resolve(), inner.resolve()
    return any(_same(p, outer) for p in (inner, *inner.parents))


def redirected(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _system_dirs() -> list[Path]:
    names = ("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData")
    return [Path(os.environ[name]) for name in names if os.environ.get(name)]


def _install_dirs() -> list[Path]:
    from .licensing import is_packaged

    found = [Path(__file__).resolve().parent]
    if is_packaged():
        from .program import program_path

        found.append(program_path().resolve().parent)
        found.append(Path(sys.executable).resolve().parent)
    return found


# ---------- 校验 ----------
def validate(policy, output_dir: str) -> Path:
    """返回解析后的 output_dir；不合适时用中文说明原因和改法。"""
    def refuse(code: str, why: str, hint: str = _HINT) -> None:
        raise CadError(code, f"output_dir 不能用：{why}（{output_dir}）", hint=hint)

    if not isinstance(output_dir, str) or not output_dir.strip() or "\0" in output_dir:
        refuse(SPEC_INVALID, "没有填路径")
    if not Path(output_dir).is_absolute():
        refuse(SPEC_INVALID, "必须是绝对路径")
    try:
        path = Path(output_dir).resolve()
        if path.exists():
            if not path.is_dir():
                refuse(SPEC_INVALID, "它是文件，不是文件夹")
        elif not path.parent.is_dir():
            refuse(SPEC_INVALID, "它和它的上级目录都不存在")
    except OSError as exc:
        refuse(SPEC_INVALID, f"读不了这个路径：{exc}")
    other = "换成一个普通的项目文件夹"
    if path.parent == path:
        refuse(POLICY_DENIED, "不能是磁盘或文件系统根目录", other)
    if _same(path, Path.home().resolve()):
        refuse(POLICY_DENIED, "不能直接用用户主目录", "在主目录下另建或指定一个项目文件夹")
    if any(contains(d, path) for d in _system_dirs()):
        refuse(POLICY_DENIED, "不能放在系统目录或 Program Files 里", other)
    if any(contains(d, path) for d in _install_dirs()):
        refuse(POLICY_DENIED, "不能放在 CadMCP 安装目录里", other)
    for root in (policy.workspace_root, policy.release_root):
        if contains(root, path) or contains(path, root):
            refuse(POLICY_DENIED, f"和 CadMCP 自己的工作区或发布目录重叠：{root}", other)
    areas = registered(policy.workspace_root)
    taken = [p for p in areas["sessions"] if p.is_dir()]
    taken += [p.parent for p in areas["releases"] if p.is_dir()]
    if any(contains(d, path) for d in taken):
        refuse(POLICY_DENIED, "在本平台另一个会话的输出目录或发布目录里面", "填项目文件夹本身，不要填它下面的模型图纸、导出或发布目录")
    if any(contains(d, path) for d in policy.read_allow):
        refuse(POLICY_DENIED, "在受保护的源文件目录（read_allow）里面", "换一个不放原始资料的文件夹")
    return path


def check_project_name(project: str) -> None:
    if project in (".", "..") or project != project.rstrip(". "):
        raise CadError(SPEC_INVALID, f"bad project name {project!r}", hint="项目名不能是 . 或 ..，也不能以点或空格结尾")


def check_release_folder(policy, output_dir: Path, project: str) -> Path:
    """<output_dir>/发布/<project> 只能是还没有、空的或本平台登记过的目录。"""
    base = output_dir / RELEASE_DIR
    folder = base / project
    registered_here = folder.is_dir() and any(os.path.samefile(folder, p)
                                             for p in existing(policy.workspace_root, "releases"))
    problem = None
    if redirected(base) or redirected(folder):
        problem = "是符号链接或目录联接"
    elif base.exists() and not base.is_dir() or folder.exists() and not folder.is_dir():
        problem = "被同名文件占用"
    elif any(contains(p, folder) or contains(folder, p) for p in policy.read_allow):
        problem = "和受保护的源文件目录（read_allow）重叠"
    elif folder.is_dir() and not registered_here and any(folder.iterdir()):
        problem = "已有不是本平台创建的内容"
    if problem:
        raise CadError(POLICY_DENIED, f"发布目录{problem}：{folder}",
                       hint="换一个 output_dir，或换一个项目名；里面已有的文件不会被改动")
    return folder


def session_folder(policy, output_dir: Path, project: str) -> Path:
    """<output_dir>/<project>；已被占用（非空、链接、受保护）时用 <project>-2、-3……"""
    for n in range(1, 1000):
        name = project if n == 1 else f"{project}-{n}"
        folder = output_dir / name
        if name.casefold() == RELEASE_DIR or redirected(folder):
            continue
        if any(contains(p, folder) or contains(folder, p) for p in policy.read_allow):
            continue
        if not folder.exists() or folder.is_dir() and not any(folder.iterdir()):
            return folder
    raise CadError(SPEC_INVALID, f"{output_dir} 里 {project}-2…999 都已占用", hint="换一个项目名或 output_dir")


# ---------- 会话布局 ----------
def session_dirs(root: Path) -> dict[str, Path | None]:
    """会话实际的 work/out/output_dir；没有 layout.json 的会话用 root 下的默认目录。"""
    path = root / LAYOUT
    if not path.is_file():
        return {"work_dir": None, "out_dir": None, "output_dir": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        dirs = {key: Path(data[key]) for key in ("work_dir", "out_dir", "output_dir")}
        if not all(p.is_absolute() for p in dirs.values()):
            raise ValueError("expected absolute paths")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CadError(POLICY_DENIED, f"会话目录记录读不出来：{path}（{exc}）") from exc
    return dirs


def work_and_out(root: Path) -> tuple[Path, Path]:
    dirs = session_dirs(root)
    return dirs["work_dir"] or root / "work", dirs["out_dir"] or root / "out"
