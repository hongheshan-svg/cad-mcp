"""CAD 版本识别与版本保护（防止新版本覆盖旧版本文件）。"""
from __future__ import annotations

from dataclasses import dataclass

from .errors import CAD_MISMATCH, VERSION_DOWNGRADE_RISK, VERSION_UPGRADE_BLOCKED, CadError

# SolidWorks 大版本 ↔ RevisionNumber 主号 ↔ 带版本 ProgID
SW_REVISION = {"2020": 28, "2021": 29, "2022": 30, "2023": 31, "2024": 32, "2025": 33, "2026": 34}
SW_PROGID = {v: f"SldWorks.Application.{n}" for v, n in SW_REVISION.items()}
# ISldWorks.VersionHistory uses file release codes, independent of RevisionNumber.
SW_FILE_RELEASE = {44: 1995, 243: 1996, 483: 1997, 629: 1997, 822: 1998, 1008: 1998, 1137: 1999,
                   1500: 2000, 1750: 2001, 1950: 2001, 2200: 2003, 2500: 2004, 2800: 2005, 3100: 2006,
                   3400: 2007, 3800: 2008, 4100: 2009, 4400: 2010, 4700: 2011, 5000: 2012,
                   **{(year - 2007) * 1000: year for year in range(2013, 2027)}}
CREO_ORDER = ["4.0", "5.0", "6.0", "7.0", "8.0", "9.0", "10.0", "11.0", "12.0"]


def _rank(cad: str, version: str) -> tuple[int, ...]:
    if cad == "solidworks":
        return (int(version) if version.isdigit() else 0,)
    if cad == "creo":
        return (CREO_ORDER.index(version),) if version in CREO_ORDER else (int(version.split(".")[0]),)
    if cad == "freecad":
        return tuple(int(v) for v in version.split("."))
    return (int(version.split(".")[0]),) if version[:1].isdigit() else (0,)


def sw_version_from_revision(revision: str) -> str | None:
    """'32.3.0' → '2024'"""
    major = int(revision.split(".")[0])
    return next((v for v, n in SW_REVISION.items() if n == major), None)


def sw_version_from_file_history(entry: str) -> str | None:
    """Decode a disk history entry such as 17000[2023/302]."""
    code, bracket, dates = entry.strip().partition("[")
    if not (bracket and dates.endswith("]") and code.strip().isascii() and code.strip().isdigit()):
        return None
    year = SW_FILE_RELEASE.get(int(code))
    return str(year) if year is not None else None


@dataclass
class OpenDecision:
    readonly: bool
    upgraded_from: str | None = None
    note: str | None = None


def decide_open(file_cad: str, file_ver: str | None, target_cad: str, target_ver: str,
                want_write: bool, allow_upgrade_save: bool) -> OpenDecision:
    if file_cad != target_cad:
        raise CadError(CAD_MISMATCH, f"file is {file_cad}, target is {target_cad}",
                       hint="用 cad_list_targets 选择对应 CAD 的目标")
    if file_ver is None:
        if want_write and not allow_upgrade_save:
            raise CadError(VERSION_UPGRADE_BLOCKED, "the native format does not record an authoring CAD version")
        return OpenDecision(readonly=not want_write, note="原生文件格式未记录创建文件的 CAD 版本")
    f, t = _rank(file_cad, file_ver), _rank(target_cad, target_ver)
    if f > t:
        raise CadError(VERSION_DOWNGRADE_RISK, f"file saved by {file_cad} {file_ver}, target is {target_ver} (older)",
                       hint=f"选择 {file_cad} {file_ver} 或更新版本的目标")
    if f < t:
        if want_write and not allow_upgrade_save:
            raise CadError(VERSION_UPGRADE_BLOCKED,
                           f"editing a {file_ver} file in {target_ver} would upgrade it irreversibly",
                           hint=f"选择 {file_cad} {file_ver} 目标；或由管理员在 policy 中开启 allow_upgrade_save")
        return OpenDecision(readonly=not want_write, upgraded_from=file_ver if want_write else None,
                            note=f"文件版本 {file_ver} 低于目标 {target_ver}" + ("，保存后将升级" if want_write else "，只读打开"))
    return OpenDecision(readonly=not want_write)
