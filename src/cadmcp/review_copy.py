"""Transfer a held review across workstations without treating it as a published release."""
from pathlib import Path, PureWindowsPath
from typing import Literal

from pydantic import Field

from .drawing_delivery import Digest
from .drawing_views import view_plan
from .ir.common import Strict
from .learn.screw_routes import flat_parts
from .review_comparison import _region_inventory


class ReviewCopy(Strict):
    format: Literal["sw-review-copy-1"]
    status: Literal["hold"]
    production_release: Literal[False]
    structure: dict
    interference: dict
    drawings: dict | None
    native_sha256: dict[str, Digest] = Field(min_length=2, max_length=514)


def assembly_evidence(structure, check):
    root = check["file"]
    hashes = structure["native_sha256"]
    owner, parts = flat_parts(structure, structure["configuration"], hashes[root])
    if (owner != root or Path(root).suffix.lower() != ".sldasm" or check["native_sha256"] != hashes
            or sorted(check["references"]) != sorted(set(hashes)-{root})
            or check["unconfirmed_interferences"] != [] or check.get("status", "verified") != "verified"):
        raise ValueError("exact check and structure must cover the same assembly and parts")
    regions = _region_inventory(dict(file=root, interference=dict(check, status="verified")))
    if regions is None or any(name not in parts for pair, _ in regions for name, _ in pair):
        raise ValueError("need exact, located interferences of the captured occurrences")
    return parts, regions


def _name(value):
    if (not value or Path(value).name != value or PureWindowsPath(value).name != value
            or value[-1] in " ." or any(c in value for c in '/\\:<>*?"|')
            or any(ord(c) < 32 for c in value)):
        raise ValueError("expected a single review filename")
    return value


def copy_plan(receipt):
    """Original absolute paths are opaque reference keys, never files to open on receipt."""
    structure, check = receipt.structure, receipt.interference
    parts, regions = assembly_evidence(structure, check)
    models = structure["native_sha256"]
    names = {Path(f).name: digest for f, digest in models.items()}
    if len(names) != len(models) or any(not Path(f).is_absolute() for f in models):
        raise ValueError("need distinct model names and absolute stored paths")
    root = check["file"]
    aliases = {path: Path(path).name for path in models if path != root}
    report = receipt.drawings
    pdfs = {}
    if report is not None:
        files, sheets = view_plan(report, structure)
        coverage = report["coverage"]
        if (files != receipt.native_sha256 or report["assembly"]["model"] != root
                or report["assembly"]["model_sha256"] != models[root]
                or {r["model"] for r in coverage} != set(aliases) or len(coverage) != len(aliases)):
            raise ValueError("review set does not cover this assembly")
        for row in coverage:
            if (row["model_sha256"] != models[row["model"]]
                    or {cfg for path, cfg, _ in parts.values() if path == row["model"]} != {row["configuration"]}):
                raise ValueError("component configuration or digest changed")
            if row["status"] == "linked" and row["matches"][0]["model_sha256"] != row["model_sha256"]:
                raise ValueError("different model on linked sheet")
        for item in sheets:
            name, saved = item["drawing"], item["reviewed_model"]
            if (Path(name).suffix.lower() != ".slddrw" or not Path(saved).is_absolute()
                    or Path(saved).name != item["model"] or item["model"] not in names):
                raise ValueError("unexpected drawing or saved reference")
            aliases[saved] = item["model"]
            pdfs[Path(name).stem+".pdf"] = item["reviewed_pdf_sha256"]
    elif names != receipt.native_sha256:
        raise ValueError("unexpected assembly-only file list")
    files = receipt.native_sha256
    if len({_name(n).casefold() for n in files}) != len(files):
        raise ValueError("ambiguous review filenames")
    return dict(assembly=Path(root).name, aliases=aliases, pdfs=pdfs, occurrences=len(parts),
                interference_count=sum(regions.values()))
