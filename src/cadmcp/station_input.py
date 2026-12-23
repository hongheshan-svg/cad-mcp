"""Source-bound product and process intake. Saved CAD evidence is not a fresh regeneration."""
from __future__ import annotations



from .design import slides
from .process_diagram import diagram_draft, linked_labels


def slide_text(data, pages):
    """Return source paragraphs only, in XML order, not process order."""
    return read_slides(data, pages)[0]


def read_slides(data, pages, diagram=None):
    """Read the requested diagram and source paragraphs from the same document."""
    if diagram and diagram.page not in pages:
        raise ValueError("flow diagram page must be selected")
    draft = None
    callouts = []

    def visit(slide, page, rows, skip):
        nonlocal draft
        if page == diagram.page:
            draft = diagram_draft(slide, diagram, rows, skip)
        for item in linked_labels(slide, page, rows, skip):
            if len(callouts) >= 512:
                raise ValueError("too many diagram callouts, select fewer slides")
            callouts.append(item)

    rows = slides.read_slides(data, pages, visit if diagram else None)
    if draft is not None:
        draft["linked_labels"] = callouts
    return rows, draft
