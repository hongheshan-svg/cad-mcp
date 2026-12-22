"""Persist explicit radial budgets alongside the STEP/PDF review evidence."""
import base64
import hashlib
import json

from .register_budget import RegisterBudget
from .source_review import alternate_pdfs

PREFIX = "CADMCP_RADIAL_"
_DIGEST = PREFIX+"SHA256"
_CHUNK = 180


def _fields(props, request):
    # Only the inputs are stored. Recalculate from the original files on each check.
    raw = json.dumps(request, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    text = base64.b64encode(raw).decode("ascii")
    source = [props["CADMCP_STEP_SHA256"], props.get("CADMCP_PDF_SHA256"), alternate_pdfs(props)]
    digest = hashlib.sha256(json.dumps(source).encode()+b"\n"+raw).hexdigest()
    fields = {f"{PREFIX}{i//_CHUNK:04}": text[i:i+_CHUNK] for i in range(0, len(text), _CHUNK)}
    return {**fields, _DIGEST: digest}


def radial_fields(props):
    return {key: value for key, value in props.items() if key.upper().startswith(PREFIX)}


def restore_budget(props):
    fields = radial_fields(props)
    if not fields:
        return None
    if not props.get("CADMCP_STEP_SHA256") or props.get("CADMCP_REVIEW") != "hold" or _DIGEST not in fields:
        raise ValueError("missing register budget provenance or hold")
    pieces = sorted(k for k in fields if k != _DIGEST)
    if not pieces or any(len(fields[k]) > _CHUNK for k in pieces):
        raise ValueError("invalid register budget segments")
    raw = base64.b64decode("".join(fields[k] for k in pieces), validate=True)
    budget = RegisterBudget.model_validate_json(raw)
    if _fields(props, budget.model_dump(exclude_none=True)) != fields:
        raise ValueError("register budget inputs or source references changed")
    return budget


def bind_budget(draft, clearance):
    props = draft["part"]["properties"]
    fields = _fields(props, clearance["requested"])
    clearance["input_sha256"] = fields[_DIGEST]
    minimum = clearance["minimum_gap_mm"]
    if "possible_contact" in clearance["issues"]:
        warning = "止口与孔可能接触，须复核配合。"
    elif "gap_below_requirement" in clearance["issues"]:
        warning = "止口净距低于项目要求，须复核。"
    elif minimum is None:
        warning = "止口径向公差输入不全，净距下界未定。"
    elif "required_gap_mm" in clearance["missing"]:
        warning = "止口最小净距要求待确认。"
    else:
        warning = "止口径向公差已试算，配合及承载待核。"
    if "provided_range_excludes_pdf_candidate" in clearance["issues"]:
        warning += "输入未覆盖原图候选范围。"
    notes = ["原图待核，禁止投产。", warning, *draft["drawing"]["notes"][1:]]
    if len(notes) > 8:
        # Keep all existing risk notes in the eight property slots.
        notes[1:3] = [notes[1]+notes[2]]
    draft["drawing"]["notes"] = notes
    props.update(fields)
    props.update({f"CADMCP_NOTE_{i}": line for i, line in enumerate(notes)})
    draft["status"] = props["CADMCP_REVIEW"] = "hold"
