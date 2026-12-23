"""Read-only drawing group review using hash-bound source files."""
import hashlib
from pathlib import Path


from ..errors import CHECKS_NOT_PASSED, DOC_NOT_FOUND, SPEC_INVALID, CadError
from ..learn.step_shoulders import _LIMIT


def _source_path(policy, file, suffixes):
    path = Path(file)
    if not path.is_absolute() or path.suffix.lower() not in suffixes:
        raise CadError(SPEC_INVALID, f"expected absolute path ending in {suffixes}")
    path = path.resolve()
    policy.check_read(path)
    if not path.is_file() or path.suffix.lower() not in suffixes:
        raise CadError(DOC_NOT_FOUND, "source file not found")
    return path


def _source(policy, name, suffixes, digest):
    path = _source_path(policy, name, suffixes)
    with path.open("rb") as stream:
        data = stream.read(_LIMIT+1)
    if len(data) > _LIMIT:
        raise CadError(SPEC_INVALID, "source exceeds review size limit")
    if hashlib.sha256(data).hexdigest() != digest:
        raise CadError(CHECKS_NOT_PASSED, f"{path.suffix} digest mismatch")
    return data
