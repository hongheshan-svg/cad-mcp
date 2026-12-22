"""SolidWorks geometric tolerance frames, in the drawing's displayed units."""
from decimal import Decimal, InvalidOperation
from itertools import product
from math import dist, isfinite
from xml.etree.ElementTree import Element, SubElement, canonicalize, fromstring, tostring

from .executor import MM, OpFailed
from .table_layout import CLEARANCE, read as read_sheet_space


# Names in the ISO library in gtol.sym.
ISO_SYMBOLS = {
    "flatness": "FLAT", "straightness": "STRAIGHT", "roundness": "CIRC", "cylindricity": "CYL",
    "parallelism": "PARA", "perpendicularity": "PERP", "angularity": "ANGULAR", "position": "POSI",
    "coaxiality": "CONC", "symmetry": "SYMMETRY", "circular_runout": "SRUN", "total_runout": "TRUN",
}

def drawing_value(value_mm, mm_per_unit):
    value = Decimal(str(value_mm))
    if not value.is_finite() or value <= 0:
        raise ValueError("geometric tolerance must be positive and finite")
    return format(Decimal(format(value / Decimal(str(mm_per_unit)), ".12g")), "f")


def _read_frame_xml(xml):
    frame = fromstring(xml)
    if frame.tag != "GtolFrame" or frame.findtext("ToleranceRangeInfo/SecondaryToleranceValue"):
        raise ValueError("expected a native frame with a single tolerance value")
    symbol = frame.findtext("ToleranceSymbol")
    value = frame.findtext("ToleranceRangeInfo/PrimaryToleranceValue", default="")
    zone = frame.findtext("ToleranceRangeInfo/PrimaryRangeSymbol", default="")
    datums = []
    for compartment in frame.findall("DatumCompartment"):
        letters = [node.text for node in compartment.findall(".//DatumLetter")]
        if not letters:
            continue  # Native SW pads the XML with empty, undisplayed datum slots.
        if len(letters) != 1 or not letters[0]:
            raise ValueError("expected one datum per compartment")
        datums.extend(letters)
    if zone not in {"", "phi"}:
        raise ValueError(f"unexpected native tolerance zone {zone!r}")
    return symbol, Decimal(value), zone == "phi", datums


def read_frame(gtol, index=1, *, modern):
    if modern:
        return _read_frame_xml(gtol.GetFrame(index).GetSymbolXml())

    symbols = gtol.GetFrameSymbols2(index)
    value, _, *references = gtol.GetFrameValues(index)
    diameter, _ = gtol.GetFrameDiameterSymbols(index)
    return symbols[0].strip("<>"), Decimal(value), bool(diameter), [datum for datum in references if datum]


def _legacy_rows(gtol, count):
    # Some releases include an unused last slot. Read actual content, including
    # the last index on releases whose count includes only displayed rows.
    for index in range(1, count + 1):
        values = gtol.GetFrameValues(index)
        if values and any(values):
            yield index, values


def _modern_frames(gtol):
    for index in range(1, gtol.GetFrameCount() + 1):
        frame = gtol.GetFrame(index)
        xml = frame.GetSymbolXml() if frame is not None else None
        if not xml:
            continue
        tree = fromstring(xml)
        if not tree.findtext("ToleranceSymbol"):
            if any(node.text for node in tree.findall(".//DatumLetter")) or tree.findtext("ToleranceRangeInfo/SecondaryToleranceValue"):
                raise ValueError("native tolerance row has values or datums without a control symbol")
            continue  # SW 2024 returns an unused trailing frame with an empty symbol.
        yield xml


def snapshot(gtol):
    """Capture displayed text and the native fields behind each tolerance row."""
    get_format = getattr(gtol, "GetFormat", None)
    count = gtol.GetFrameCount()
    text = [gtol.GetTextAtIndex(index) for index in range(gtol.GetTextCount())]
    if get_format is not None and get_format() == 2:
        frames = [canonicalize(xml) for xml in _modern_frames(gtol)]
        if not frames:
            raise ValueError("SolidWorks returned no native geometric tolerance rows")
        return {"text": text, "frames": frames}
    frames = [{"values": list(values), "symbols": list(gtol.GetFrameSymbols2(index)),
               "diameter": list(gtol.GetFrameDiameterSymbols(index))}
              for index, values in _legacy_rows(gtol, count)]
    if not frames and not any(text):
        raise ValueError("SolidWorks returned no readable geometric tolerance content")
    return {"text": text, "frames": frames}


def _bounds(points):
    x, y = zip(*(point[:2] for point in points), strict=True)
    return min(x), min(y), max(x), max(y)


def frame_box(gtol, annotation):
    """Measure native frame borders independently of any leaders."""
    leader_segments = []
    for index in range(annotation.GetLeaderCount()):
        leader = annotation.GetLeaderPointsAtIndex(index)
        if not leader or len(leader) < 6 or len(leader) % 3:
            raise OpFailed("SolidWorks could not measure the tolerance frame leader")
        points = [tuple(leader[i:i + 3]) for i in range(0, len(leader), 3)]
        leader_segments.extend(zip(points, points[1:]))
    frame_points = []
    for i in range(gtol.GetLineCount()):
        line = gtol.GetLineAtIndex(i)
        if not line or len(line) != 7 or not all(map(isfinite, line)):
            raise OpFailed("SolidWorks could not measure a native tolerance frame border")
        start, end = tuple(line[1:4]), tuple(line[4:7])
        if not any((dist(start, a) <= 1e-8 and dist(end, b) <= 1e-8)
                   or (dist(start, b) <= 1e-8 and dist(end, a) <= 1e-8) for a, b in leader_segments):
            frame_points.extend((start, end))
    if not frame_points:
        raise OpFailed("SolidWorks did not return tolerance frame borders")
    return _bounds(frame_points)


def _project(ex, view, point):
    native = ex._qi(ex.math.CreatePoint(point), "MathPoint")
    return ex._qi(native.MultiplyTransform(view.ModelToViewTransform), "MathPoint").ArrayData


def clear_plate_borders(ex, sheet_views, views, stock_bounds):
    """Move exterior frames away from the rebuilt rectangular plate outline."""
    moved = []
    for role, view in views.items():
        if role not in {"front", "back", "left", "right"}:
            continue
        placed = {}
        for annotation in view.GetAnnotations() or ():
            if (annotation.GetType() != ex._k("swGTol", 5) or not ex._native_annotation_visible(annotation)
                    or len(ex._native_annotation_targets(annotation)) != 1 or annotation.GetLeaderCount() != 1):
                continue
            gtol = ex._qi(annotation.GetSpecificAnnotation(), "Gtol")
            attach = tuple(gtol.GetAttachPos() or ())
            if len(attach) != 3 or not all(map(isfinite, attach)):
                raise OpFailed("SolidWorks could not measure a tolerance's plate attachment")
            point = _project(ex, view, attach)
            model_axes = [tuple(p * MM for p in stock_bounds[i:i + 2]) for i in (0, 2, 4)]
            outline = _bounds(_project(ex, view, corner) for corner in product(*model_axes))
            sides = [index for index, edge in enumerate(outline) if abs(point[index % 2] - edge) <= 0.002 * MM]
            if not sides:
                continue
            frame = frame_box(gtol, annotation)
            # For a corner attachment prefer the side the frame already lies nearest to clearing.
            gaps = [(outline[i] - frame[i + 2] if i < 2 else frame[i - 2] - outline[i], i) for i in sides]
            clearance, side = max(gaps)
            if clearance >= 0.999 * MM:
                continue
            space = read_sheet_space(ex, sheet_views, include_frame=True, exclude_view_outline=view.Name)
            axis = side % 2
            delta = (CLEARANCE - clearance) * (-1 if side < 2 else 1)
            target_box = tuple(coord + (delta if i % 2 == axis else 0.) for i, coord in enumerate(frame))
            if not space.contains(target_box):
                raise OpFailed(f"SolidWorks has no clear space for tolerance frame {annotation.GetName()} on the plate view")
            if any(
                not _separated(target_box, placed.get(other.GetName()) or frame_box(
                    ex._qi(other.GetSpecificAnnotation(), "Gtol"), other))
                for other in view.GetAnnotations() or ()
                if other.GetName() != annotation.GetName() and other.GetType() == ex._k("swGTol", 5)
                and ex._native_annotation_visible(other)
            ):
                raise OpFailed(f"SolidWorks tolerance frame {annotation.GetName()} would overlap another tolerance")
            position = list(annotation.GetPosition())
            position[axis] += delta
            if not ex.model.ActivateView(view.Name) or not annotation.SetPosition2(*position):
                raise OpFailed(f"SolidWorks could not move tolerance frame {annotation.GetName()}")
            # The display segments can retain their prior coordinates until the
            # document is saved and reopened. Check the live anchor here and the
            # actual frame borders on the independently reopened drawing.
            if dist(annotation.GetPosition()[:2], position[:2]) > 0.02 * MM or dist(gtol.GetAttachPos(), attach) > 0.002 * MM:
                raise OpFailed(f"SolidWorks changed the expected frame or plate attachment for {annotation.GetName()}")
            placed[annotation.GetName()] = target_box
            moved.append({"view": view.Name, "name": annotation.GetName(), "frame_mm": [v / MM for v in target_box],
                          "stock_mm": [v / MM for v in outline], "attach_m": list(attach),
                          "clearance_mm": round((clearance + abs(delta)) / MM, 3)})
    return moved


def _separated(first, second):
    return any(first[axis + 2] <= second[axis] or second[axis + 2] <= first[axis] for axis in (0, 1))


def measure_single_frame(content, mm_per_unit):
    """Translate a supported single native control frame into drawing-independent units."""
    frames = content["frames"]
    if mm_per_unit is None or len(frames) != 1:
        return None
    frame, = frames
    try:
        if isinstance(frame, str):
            symbol, value, diameter, datums = _read_frame_xml(frame)
        else:
            raw, secondary, *references = frame["values"]
            if secondary:
                return None
            symbol, value, diameter, datums = (frame["symbols"][0].strip("<>"), Decimal(raw),
                                               bool(frame["diameter"][0]), [datum for datum in references if datum])
        value_mm = float(value) * mm_per_unit
    except (ValueError, InvalidOperation):
        return None
    kind = next((name for name, code in ISO_SYMBOLS.items() if symbol == f"IGTOL-{code}"), None)
    if kind is None or not isfinite(value_mm) or value_mm <= 0:
        return None
    return {"type": kind, "value_mm": value_mm, "diameter": diameter, "datums": datums}


def _write_legacy_fields(gtol, symbol, value, diameter, datums):
    references = (list(datums) + ["", "", ""])[:3]
    gtol.SetFrameSymbols2(1, f"<{symbol}>", bool(diameter), "", False, "", "", "", "")
    if not gtol.SetFrameValues2(1, value, "", *references):
        raise ValueError("SolidWorks rejected the legacy tolerance values or datums")


def write_frame(gtol, kind, value, diameter, datums, *, modern):
    symbol = f"IGTOL-{ISO_SYMBOLS[kind]}"
    if modern:
        if gtol.GetFormat() != 2:
            if not gtol.CanConvertFormat():
                raise ValueError("SolidWorks could not convert the new tolerance to the 2022 frame format")
            # SW 2024 loses XML-only values on save when an empty legacy GTol
            # is converted first. Populate its native fields before conversion.
            _write_legacy_fields(gtol, symbol, value, diameter, datums)
            if gtol.ConvertFormat() != 0 or gtol.GetFormat() != 2:
                raise ValueError("SolidWorks could not convert the new tolerance to the 2022 frame format")
        count = gtol.GetFrameCount()
        if len(list(_modern_frames(gtol))) > 1 or (count == 0 and not gtol.AddFrame()):
            raise ValueError("could not initialize one native tolerance frame")
        frame = Element("GtolFrame")
        SubElement(frame, "ToleranceSymbol").text = symbol
        limits = SubElement(frame, "ToleranceRangeInfo")
        SubElement(limits, "PrimaryToleranceValue").text = value
        if diameter:
            SubElement(limits, "PrimaryRangeSymbol").text = "phi"
        for datum in datums:
            cell = SubElement(SubElement(frame, "DatumCompartment"), "DatumDetail")
            SubElement(cell, "DatumLetter").text = datum
        if not gtol.GetFrame(1).SetSymbolXml(tostring(frame, encoding="unicode")):
            raise ValueError("SolidWorks rejected the tolerance frame XML")
    else:
        _write_legacy_fields(gtol, symbol, value, diameter, datums)

    measured = read_frame(gtol, modern=modern)
    count = gtol.GetFrameCount()
    if modern:
        count = len(list(_modern_frames(gtol)))
    else:
        count = sum(1 for _ in _legacy_rows(gtol, count))
    if count != 1 or measured != (symbol, Decimal(value), bool(diameter), list(datums)):
        raise ValueError(f"native tolerance frame does not match the specification: {measured}")
    return {"symbol": symbol, "display_value": value, "diameter": bool(diameter), "datums": list(datums)}
