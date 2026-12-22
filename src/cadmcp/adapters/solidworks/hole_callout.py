"""Locate visible native hole callouts on a saved SolidWorks drawing."""

from .executor import MM


def read(ex, view, sheet, displays):
    results = []
    for raw in displays:
        display = ex._qi(raw, "DisplayDimension")
        is_callout = getattr(display, "IsHoleCallout", None)
        if not callable(is_callout) or is_callout() is not True:
            continue
        annotation = ex._qi(display.GetAnnotation(), "Annotation")
        if not ex._native_annotation_visible(annotation):
            continue
        row = {"sheet": sheet, "view": view.Name, "annotation": annotation.GetName(),
               "associative": bool(ex._native_annotation_targets(annotation))}
        # The displayed quantity is independent of the number of callout leaders.
        try:
            data = ex._qi(display.GetDisplayData(), "DisplayData")
            runs = [str(data.GetTextAtIndex(i) or "") for i in range(data.GetTextCount())]
            if any(text.strip() for text in runs):
                row["display_text_runs"] = runs
        except (AttributeError, TypeError, ValueError, getattr(getattr(ex, "pythoncom", None), "com_error", OSError)):
            pass
        position = annotation.GetPosition()
        if position:
            row["position_mm"] = [round(v / MM, 3) for v in position[:2]]
        results.append(row)
    return results
