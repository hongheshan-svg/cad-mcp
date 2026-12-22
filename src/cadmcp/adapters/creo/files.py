"""Creo uses logical names in session and may add an iteration number on disk."""
from __future__ import annotations

import re
from pathlib import Path
from stat import S_ISREG

from ...errors import DOC_NOT_FOUND, NATIVE_ERROR, CadError

_FILENAME = re.compile(r"(?P<name>.+\.(?:prt|asm|drw))(?:\.(?P<iteration>[0-9]+))?", re.IGNORECASE)


def document_version(filename: str) -> tuple[str, int]:
    match = _FILENAME.fullmatch(filename)
    return (match["name"], int(match["iteration"] or 0)) if match else (filename, 0)


def document_name(filename: str) -> str:
    return document_version(filename)[0]


def _iteration(filename: str) -> int:
    return document_version(filename)[1]


def _artifacts(path: Path) -> dict[Path, tuple[int, int, int]]:
    name = document_name(path.name).casefold()
    result = {}
    for candidate in path.parent.iterdir():
        if document_name(candidate.name).casefold() != name:
            continue
        try:
            stat = candidate.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if S_ISREG(stat.st_mode):
            result[candidate] = (stat.st_size, stat.st_mtime_ns, stat.st_ino)
    return result


class CreoSave:
    def __init__(self, logical_path: Path):
        self.path = logical_path
        self.before = _artifacts(logical_path)

    def written_file(self) -> Path:
        artifacts = _artifacts(self.path)
        latest = max(artifacts, key=lambda candidate: _iteration(candidate.name), default=None)
        if latest is None or artifacts[latest] == self.before.get(latest) or not artifacts[latest][0]:
            raise CadError(NATIVE_ERROR, f"Creo save did not write the current native file for {self.path}")
        return latest


def check_resident(client, path: Path) -> str:
    name = document_name(path.name)
    revision = _iteration(path.name)
    numbered_siblings = not revision and any(_iteration(candidate.name) for candidate in _artifacts(path))
    info = client.file_get_fileinfo(file_=name) or {}
    directory = info.get("dirname")
    if (not directory or Path(directory).resolve() != path.parent.resolve()
            or document_name(info.get("file") or "").casefold() != name.casefold()
            or ((revision or numbered_siblings) and str(info.get("revision")) != str(revision))):
        raise CadError(NATIVE_ERROR, f"Creo session document does not match {path}",
                       hint=f"Creo reported {info}; close the conflicting model and retry")
    return name


def resident_file(info: dict, name: str) -> Path | None:
    """Return the physical file behind CREOSON's loaded model descriptor."""
    dirname, filename = info.get("dirname"), info.get("file")
    if not dirname or not filename or document_name(filename).casefold() != name.casefold():
        return None
    directory = Path(dirname)
    if not directory.is_absolute():
        return None
    actual = directory / filename
    if not _iteration(filename) and (revision := info.get("revision")):
        if str(revision).isdigit() and int(revision) > 0:
            actual = actual.with_name(f"{filename}.{revision}")
    return actual.resolve() if actual.is_file() else None


def open_document(client, path: Path, *, display: bool = False, activate: bool = False) -> str:
    """Verify the resident document before issuing a name-only CREOSON operation."""
    if not path.is_file():
        raise CadError(DOC_NOT_FOUND, f"Creo native file does not exist: {path}")
    name = document_name(path.name)
    if client.file_exists(name):
        check_resident(client, path)
        if display:
            client.file_display(name, activate=activate)
    else:
        client.file_open(path.name, dirname=str(path.parent.resolve()), display=display, activate=activate)
        check_resident(client, path)
    return name
