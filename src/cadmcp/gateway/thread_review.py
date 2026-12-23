"""Read-only drawing group review using hash-bound source files."""
from pathlib import Path


from ..errors import DOC_NOT_FOUND, SPEC_INVALID, CadError


def _source_path(policy, file, suffixes):
    path = Path(file)
    if not path.is_absolute() or path.suffix.lower() not in suffixes:
        raise CadError(SPEC_INVALID, f"expected absolute path ending in {suffixes}")
    path = path.resolve()
    policy.check_read(path)
    if not path.is_file() or path.suffix.lower() not in suffixes:
        raise CadError(DOC_NOT_FOUND, "source file not found")
    return path
