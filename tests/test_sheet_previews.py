from contextlib import closing

import pypdfium2 as pdfium
import pytest
from PIL import Image

from cadmcp.changeset import _sha256
from cadmcp.drawing_review import _preview_gallery, render_sheet_previews


def _drawing(root):
    pdf = root / "001.pdf"
    with closing(pdfium.PdfDocument.new()) as doc:
        for width, height in ((400, 200), (200, 400)):
            doc.new_page(width, height).close()
        doc.save(pdf)
    return dict(name="装配 <A>", native=dict(status="verified", dangling=0),
                pdf=dict(file=pdf.name, status="verified", sha256=_sha256(pdf), page_count=2))


def test_preview_pages_and_portable_links(tmp_path):
    row = _drawing(tmp_path)
    previews = render_sheet_previews(tmp_path, [row])
    assert [item["page"] for item in previews] == [1, 2]
    for item, dimensions in zip(previews, [(1440, 720), (720, 1440)], strict=True):
        path = tmp_path / item["file"]
        assert item["pdf_sha256"] == row["pdf"]["sha256"] and _sha256(path) == item["sha256"]
        with Image.open(path) as image:
            assert image.size == dimensions
    html = _preview_gallery(previews)
    assert "001.pdf#page=2" in html and "001-p002.png" in html and "装配 &lt;A&gt;" in html
    assert "<A>" not in html


@pytest.mark.parametrize("field", ["pdf", "native", "dangling"])
def test_unverified_pages_are_not_presented(tmp_path, field):
    row = _drawing(tmp_path)
    if field == "dangling":
        row["native"]["dangling"] = 1
    else:
        row[field]["status"] = "failed"
    assert render_sheet_previews(tmp_path, [row]) == []
    assert not list(tmp_path.glob("*.png"))


@pytest.mark.parametrize("change", [dict(file="../001.pdf"), dict(page_count=1), dict(sha256="f"*64)])
def test_reject_mismatched_pdf(tmp_path, change):
    row = _drawing(tmp_path)
    row["pdf"].update(change)
    with pytest.raises(ValueError):
        render_sheet_previews(tmp_path, [row])
    assert not list(tmp_path.glob("*.png"))
