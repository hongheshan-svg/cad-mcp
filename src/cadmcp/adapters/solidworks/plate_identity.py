"""Keep visually similar plate drawings bound to their own model and title cell."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

from .executor import OpFailed, standard_view_role


_MARKER = "CADMCP_PlateViewIdentity"
_CHECKSUM = _MARKER + "SHA256"
_CHUNK = _MARKER + "_Chunk_"
_CHUNK_SIZE = 192  # Fallback write size, not a SolidWorks property limit.


def _standard_views(views):
    bindings = {}
    for view in views:
        role = standard_view_role(view)
        cfg = view.ReferencedConfiguration
        model = view.ReferencedDocument
        if (not role or role in bindings or not cfg or cfg != model.ConfigurationManager.ActiveConfiguration.Name
                or model.GetSaveFlag()):
            raise OpFailed(f"{view.Name}: unresolved plate view orientation, configuration or unsaved master")
        bindings[role] = [view.Name, cfg]
    if len({cfg for _, cfg in bindings.values()}) != 1:
        raise OpFailed("Plate drawing views refer to different configurations")
    return bindings


def _fields(props):
    names = {}
    for name in props.GetNames() or ():
        key = name.casefold()
        if key in (_MARKER.casefold(), _CHECKSUM.casefold()) or key.startswith(_CHUNK.casefold()):
            if key in names:
                raise OpFailed("Ambiguous plate view identity properties")
            names[key] = name
    return names


def _read(ex):
    props = ex.model.Extension.CustomPropertyManager("")
    names = _fields(props)
    if not names:
        return None

    def literal(field):
        _, raw, value, _, linked = props.Get6(names[field.casefold()], False)
        if linked or not isinstance(raw, str) or value != raw:
            raise ValueError("expected literal plate metadata")
        return raw

    try:
        raw = literal(_MARKER)
        identity = json.loads(raw)
        if not isinstance(identity, dict):
            raise ValueError("invalid plate record")
        chunks = [k for k in names if k.startswith(_CHUNK.casefold())]
        if chunks or "chunks" in identity:
            count, width = identity["chunks"], identity["width"]
            if (set(identity) != {"chunks", "width"} or type(count) is not int or not count
                    or count != len(chunks) or type(width) is not int or not 64 <= width <= _CHUNK_SIZE):
                raise ValueError("invalid plate record manifest")
            parts = [literal(_CHUNK + str(i)) for i in range(count)]
            if any(len(p) != width for p in parts[:-1]) or not 0 < len(parts[-1]) <= width:
                raise ValueError("incomplete plate record")
            encoded = "".join(parts)
            raw = base64.b64decode(encoded, validate=True).decode("utf8")
            if base64.b64encode(raw.encode()).decode() != encoded:
                raise ValueError("invalid plate record encoding")
            identity = json.loads(raw)
            if not isinstance(identity, dict) or identity.get("version") != 2:
                raise ValueError("invalid segmented plate identity")
        # Earlier drawings have neither the version nor the companion digest.
        # Require both on new ones, including when one property was deleted.
        if "version" in identity or _CHECKSUM.casefold() in names:
            if identity["version"] != 2 or literal(_CHECKSUM) != hashlib.sha256(raw.encode()).hexdigest():
                raise ValueError("changed plate identity")
        model = Path(identity["model"])
        if (model.suffix.lower() != ".sldprt" or ".." in model.parts
                or not model.is_absolute() and model.name != identity["model"]
                or not isinstance(identity["part_no"], str) or not identity["part_no"].strip()
                or type(identity["require_title"]) is not bool or type(identity["number_cells"]) is not int
                or identity["number_cells"] < int(identity["require_title"])
                or not isinstance(identity["standard_views"], dict) or not identity["standard_views"]
                or not isinstance(identity["views"], list) or not identity["views"]):
            raise ValueError("invalid plate identity fields")
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise OpFailed("Invalid plate view identity in saved drawing") from exc
    return identity


def _write(ex, identity):
    props = ex.model.Extension.CustomPropertyManager("")
    names = _fields(props)
    previous = props.Get6(names[_MARKER.casefold()], False)[1] if _MARKER.casefold() in names else None
    # Never allow a previous longer record to contribute stale segments.
    for key, name in names.items():
        if key.startswith(_CHUNK.casefold()):
            props.Delete2(name)
    raw = json.dumps(identity, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    ex.op_set_custom_properties({_MARKER: raw, _CHECKSUM: digest})
    name = _fields(props).get(_MARKER.casefold())
    stored = props.Get6(name, False)[1] if name else ""
    # Preserve the existing single-property format wherever it round-trips.
    # Some hosts can reject or shorten a long text value on write.
    if isinstance(stored, str) and stored != raw and (raw.startswith(stored) or stored == previous):
        width = min(_CHUNK_SIZE, len(stored)) if stored and raw.startswith(stored) else 64
        if width < 64:
            raise OpFailed("SolidWorks plate metadata cannot hold the digest")
        encoded = base64.b64encode(raw.encode()).decode()
        parts = {_CHUNK + str(i): encoded[start:start+width] for i, start in enumerate(range(0, len(encoded), width))}
        manifest = json.dumps(dict(chunks=len(parts), width=width), separators=(",", ":"))
        ex.op_set_custom_properties({**parts, _MARKER: manifest, _CHECKSUM: digest})
    if _read(ex) != identity:
        raise OpFailed("SolidWorks did not save the plate view identities")


def recover(ex):
    """Mixed-hole plates have no editable ordinate recipe on a cold reprint."""
    from .plate_drawing import _native_views

    identity = _read(ex)
    if identity is not None:
        verify(ex, _native_views(ex)[1:], identity)
    return identity


def _section_sources(views, sections):
    """A derived SW section may expose its document only through its base view."""
    by_name = {v.Name: v for v in views}
    sources = {}
    for binding in sections.values():
        name, parent_name = binding["name"], binding["parent_name"]
        section, parent = by_name.get(name), by_name.get(parent_name)
        if (section is None or parent is None or section.Type != 2 or name == parent_name
                or standard_view_role(parent) != binding["parent"]):
            raise OpFailed(f"{name}: missing plate section or wrong parent orientation")
        base = section.GetBaseView()
        config = binding["configuration"]
        if (base is None or base.Name != parent_name or not config
                or parent.ReferencedConfiguration != config or base.ReferencedConfiguration != config
                or section.ReferencedConfiguration not in ("", None, config)
                or base.ReferencedDocument is None or parent.ReferencedDocument is None
                or base.ReferencedDocument.GetPathName() != parent.ReferencedDocument.GetPathName()):
            raise OpFailed(f"{name}: incorrect plate section parent or configuration")
        sources[name] = parent.ReferencedDocument
    return sources


def _check_views(ex, views, path, part_no, sections=None):
    if not part_no or ex.model.GetCustomInfoValue("", "PartNo") != part_no:
        raise OpFailed(f"Drawing PartNo does not match {part_no!r}")
    sources = _section_sources(views, sections) if sections else {}
    names = []
    for view in views:
        model = view.ReferencedDocument
        if model is None:
            model = sources.get(view.Name)
        if model is None or not (loaded := model.GetPathName()) or Path(loaded).resolve() != path:
            raise OpFailed(f"{view.Name}: expected plate master {path}, found a different or unresolved model")
        if model.GetCustomInfoValue("", "PartNo") != part_no:
            raise OpFailed(f"{view.Name}: plate master PartNo does not match {part_no!r}")
        config = getattr(view, "ReferencedConfiguration", None)
        if isinstance(config, str) and config and model.GetCustomInfoValue(config, "PartNo") not in ("", None, part_no):
            raise OpFailed(f"{view.Name}: configuration {config} overrides the expected PartNo {part_no!r}")
        names.append(view.Name)
    if not names or len(names) != len(set(names)):
        raise OpFailed("Missing or ambiguous plate drawing views")
    return sorted(names)


def check_title(cells, identity, *, printed=False):
    numbers = [cell for cell in cells if cell["property"] == "PartNo"]
    if not numbers and not identity["require_title"] and not identity.get("number_cells"):
        return
    # Some GB formats repeat the drawing number. Every registered cell must survive.
    if (not numbers or len(numbers) != identity.get("number_cells", len(numbers))
            or any(cell.get("native_value") != identity["part_no"] or cell.get("link") != '$PRP:"PartNo"'
                   or printed and cell.get("status") != "verified" for cell in numbers)):
        raise OpFailed(f"Missing or incorrect PartNo title cell for {identity['part_no']!r}")


def record(ex, expected):
    source = Path(expected["model"]).resolve()
    if set(ex.views) != set(expected["roles"]):
        raise OpFailed("SolidWorks did not create the expected plate views")
    sections = {role: dict(name=ex.views[role].Name, parent=parent, parent_name=ex.views[parent].Name,
                           configuration=ex.views[parent].ReferencedConfiguration)
                for role, parent in expected.get("section_parents", {}).items()}
    names = _check_views(ex, ex.views.values(), source, expected["part_no"], sections)
    # Generated peer files are moved together at release. Do not pin the old
    # workspace directory in a drawing that will be reopened in its new location.
    model = source.name if source.parent == ex.out_dir.resolve() else str(source)
    cells = ex.readback.get("title_metadata_cells", ())
    identity = dict(model=model, part_no=expected["part_no"], views=names,
                    require_title=expected["require_title"] or ex.has_sheet_format,
                    number_cells=sum(cell["property"] == "PartNo" for cell in cells))
    check_title(cells, identity)
    if sections:
        identity["sections"] = sections
        if lines := expected.get("section_lines"):
            from . import plate_sections

            identity["section_lines"] = plate_sections.verify(ex, ex.views.values(), sections, lines)
    if expected.get("bind_standard_views"):
        bindings = _standard_views(ex.views.values())
        if any(bindings.get(role, [None])[0] != view.Name for role, view in ex.views.items()):
            raise OpFailed("SolidWorks created different plate view orientations")
        identity.update(standard_views=bindings, version=2)
        # Mixed plates have no editable plain-hole recipe. Keep the planned
        # coordinates and their native IDs alongside the checked view bindings.
        if plan := expected.get("hole_ordinates"):
            groups = []
            for group in plan["groups"]:
                rows = ex.readback.get("ordinate_groups", {}).get((group["view"], group["orient"]), ())
                if len(rows) != len(group["values"]) or {r["ref"] for r in rows} != group["values"].keys():
                    raise OpFailed("Missing mixed plate ordinate bindings")
                groups.append(dict(group, bindings=[dict(ref=r["ref"], name=r["name"]) for r in rows]))
            through = {}
            for ref, item in plan.get("through", {}).items():
                name = ex.readback.get("plain_diameters", {}).get(ref, {}).get("name")
                if not name:
                    raise OpFailed(f"{ref}: missing mixed plate diameter binding")
                through[ref] = dict(item, name=name)
            # Normalize tuples from the dimensional plan before comparing the
            # JSON property with the original in-memory drawing record.
            identity["hole_ordinates"] = json.loads(json.dumps(dict(plan, groups=groups, through=through)))
        _write(ex, identity)
    ex.readback["plate_identity"] = identity
    return identity


def verify(ex, views, identity, *, expected=None):
    drawing = Path(ex.model.GetPathName()).resolve()
    if ex.saved_path is None or drawing != Path(ex.saved_path).resolve():
        raise OpFailed("SolidWorks reopened a different plate drawing")
    source = (drawing.parent / identity["model"]).resolve()
    if expected and (source != Path(expected["model"]).resolve() or identity["part_no"] != expected["part_no"]
                     or len(identity["views"]) != len(expected["roles"])
                     or expected["require_title"] and not identity["require_title"]):
        raise OpFailed("Plate identity changed between creation and reopening")
    sections = identity.get("sections", {})
    if expected and {role: s["parent"] for role, s in sections.items()} != expected.get("section_parents", {}):
        raise OpFailed("Plate drawing lost its registered sections")
    names = _check_views(ex, views, source, identity["part_no"], sections)
    if names != identity["views"]:
        raise OpFailed("SolidWorks changed the set of plate drawing views")
    if expected and (lines := expected.get("section_lines")):
        from . import plate_sections

        saved = plate_sections.verify(ex, views, sections, lines)
        original = identity.get("section_lines", {})
        if any(original.get(role, {}).get("reversed") != row["reversed"] for role, row in saved.items()):
            raise OpFailed("Saved plate drawing lost or reversed a section cut")
        identity["saved_section_lines"] = saved
    if expected and expected.get("bind_standard_views") and (
            not identity.get("standard_views") or _read(ex) != identity):
        raise OpFailed("Saved drawing lost the registered plate view identities")
    if "standard_views" in identity and _standard_views(views) != identity["standard_views"]:
        raise OpFailed("Saved plate drawing changed view orientation or configuration")
    if identity["require_title"] or identity.get("number_cells"):
        check_title(ex.drawing_title_metadata_cells(), identity)
    ex.readback["plate_identity"] = identity
