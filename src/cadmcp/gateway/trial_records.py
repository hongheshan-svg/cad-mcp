"""Keep large paired assembly observations off the MCP transport by default."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..changeset import _sha256
from ..errors import CHECKS_NOT_PASSED, CadError
from ..learn.guide_travel import GuideReadback


def save_trial(out: Path, structure, interference, *, include_records=False):
    root = interference["file"]
    files = structure["native_sha256"]
    config = structure["configuration"]
    references = set(files) - {root}
    if (root not in files or not config or structure["suppressed"] or not structure["locations"]
            or structure.get("subassembly_save_flags") or set(interference["references"]) != references
            or interference["count"] != len(interference["interferences"])
            or type(interference.get("root_flag_after_measurement")) is not bool
            or files != interference["native_sha256"] or interference["method"] != "exact"
            or [row["definition"] for row in structure["native"] if not row["path"]] != [root+"|"+config]
            or {row["definition"].rsplit("|", 1)[0] for row in structure["locations"]} != references):
        raise CadError(CHECKS_NOT_PASSED, "incomplete trial or inconsistent assembly references")
    with TemporaryDirectory(dir=out, prefix=".capture-") as staging:
        base = Path(staging)
        dest = out / ("trial-"+base.name.removeprefix(".capture-"))
        fields = {}
        for key, record in (("structure", structure), ("interference", interference)):
            file = base / (key+".json")
            with file.open("x", encoding="utf8") as stream:
                json.dump(record, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            fields[key] = str(dest / file.name)
            fields[key+"_sha256"] = _sha256(file)
        readback = GuideReadback(configuration=config, assembly_sha256=files[root], **fields)
        base.rename(dest)
    response = dict(ok=True, readback=readback.model_dump(), occurrences=len(structure["locations"]),
                    confirmed=interference["count"], unconfirmed=len(interference["unconfirmed_interferences"]),
                    root_flag_after_measurement=interference["root_flag_after_measurement"],
                    production_release=False)
    if include_records:
        response.update(structure=structure, interference=interference)
    return response
