"""Export a saved TechDraw page using the native FreeCAD GUI printer."""
import json
import os
from pathlib import Path


def main(request_file, response_file):
    try:
        import FreeCAD as App
        import FreeCADGui as Gui
        import TechDrawGui

        from techdraw import read_drawing

        request = json.loads(Path(request_file).read_text(encoding="utf-8"))
        doc = App.openDocument(request["path"])
        page = doc.getObject("CADMCP_Drawing") if doc else None
        if page is None or page.TypeId != "TechDraw::DrawPage":
            raise ValueError("PDF/SVG export requires a CADMCP TechDraw document")
        App.setActiveDocument(doc.Name)
        page.ViewObject.show()
        Gui.updateGui()
        read_drawing(doc, page)
        export = {"pdf": TechDrawGui.exportPageAsPdf, "svg": TechDrawGui.exportPageAsSvg}[request["format"]]
        export(page, request["output"])
        result = {}
    except Exception as exc:
        result = {"error": f"{type(exc).__name__}: {exc}"}
    Path(response_file).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    # Recompute can mark linked models as modified. Never save them or open a close dialog.
    os._exit(0)
