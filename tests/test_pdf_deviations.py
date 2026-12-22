from contextlib import closing
import hashlib

import pytest
import pypdfium2 as pdfium

from cadmcp.gateway import server
from cadmcp.learn.pdf_deviations import Run, _attach_signs, inspect_pdf_deviations, inspect_runs
from fake_pdf import add_pdf_balloon_text


def stack(angle=0, high="-0.05", low="-0.03"):
    def run(text, x, y, r, t):
        return Run(text, angle, {0: (x, y, r, t), 90: (-t, x, -y, r),
                                 180: (-r, -t, -x, -y), 270: (y, -r, t, -x)}[angle])
    return [run(low, 13, 0, 23, 4), run("40", 0, 0, 10, 10), run(high, 13, 6, 23, 10)]


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_order_follows_text_axes(angle):
    result = inspect_runs(stack(angle))
    assert result["reversed_count"] == 1
    row, = result["readings"]
    assert (row["nominal"], row["upper"], row["lower"]) == ("40", "-0.05", "-0.03")
    assert not result["complete_verified"] and not result["production_release"]


def test_ambiguous_and_missing_marks():
    a, b, c = stack()
    for values in ([a, b], [a, b, b, c], [a, b, c, c], [a, b, Run(c.text, 90, c.box)],
                   [a, b, Run(c.text, 0, c.box, True)]):
        assert not inspect_runs(values)["readings"]
    assert inspect_runs(stack(high="+0.03", low="+0.03"))["readings"][0]["status"] == "equal_limits"


def test_split_signs_and_zero_on_nominal_baseline():
    values = [Run("0", 0, (16, 1, 19, 9)), Run("4", 0, (0, 0, 6, 10)),
              Run("0.02", 0, (16, 15, 30, 23)), Run("+", 0, (10, 16, 15, 22))]
    row, = inspect_runs(list(_attach_signs(values)))["readings"]
    assert (row["upper"], row["lower"]) == ("+0.02", "0")
    assert not inspect_runs(list(_attach_signs(values + values[-1:])))["readings"]


def test_through_bore_zero_above_negative_on_nominal_baseline():
    # a quantity diameter callout puts the upper 0 above the first digit,
    # leaving the minus sign in a separate PDF text object.
    values = [Run("16.04", 0, (0, 0, 23.4, 8.8)), Run("0", 0, (34.7, 13.1, 37.9, 21.4)),
              Run("-", 0, (28.1, 3.5, 33.2, 4.3)), Run("0.016", 0, (34.7, 0, 56, 8.8))]
    row, = inspect_runs(list(_attach_signs(values)))["readings"]
    assert (row["nominal"], row["upper"], row["lower"]) == ("16.04", "0", "-0.016")
    assert not inspect_runs(list(_attach_signs(values[:2] + values[-1:])))["readings"]
    assert not inspect_runs(list(_attach_signs(values + values[1:2])))["readings"]


def make_pdf(path, visible, high="-0.05", low="-0.03"):
    with closing(pdfium.PdfDocument.new()) as doc, closing(doc.new_page(240, 240)) as page:
        for text, xy in [(low, (32, 18.8)), ("40", (26, 20)), (high, (32, 21.2))]:
            add_pdf_balloon_text(page, text, xy, visible=visible)
        page.gen_content()
        doc.save(path)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_hidden_layer_needs_ink(tmp_path):
    path = tmp_path/"hidden.pdf"
    report = inspect_pdf_deviations(path, make_pdf(path, False))
    assert not report["readings"] and report["unconfirmed_groups"] == 1


def test_hash_page_and_access(svc, tmp_path):
    server.init(svc)
    path = svc.policy.workspace_root/"limits.pdf"
    path.parent.mkdir(exist_ok=True, parents=True)
    digest = make_pdf(path, True)
    read = server.cad_read_pdf_deviations
    result = read(str(path), digest)
    assert result["reversed_count"] == 1
    assert result["readings"][0]["source"] == "printed_text"
    assert read(str(tmp_path.parent/"outside.pdf"), digest)["error"]["code"] == "POLICY_DENIED"
    assert "digest" in read(str(path), "0"*64)["error"]["message"]
    assert read(str(path), digest, 2)["error"]["code"] == "SPEC_INVALID"


def test_print_requires_unambiguous_counts_and_visible_text(tmp_path):
    from cadmcp.learn.pdf_deviations import verify_printed_deviations

    path = tmp_path / "seat.pdf"
    spec = dict(ref="Seat", nominal=40, lower=-.05, upper=-.03)
    digest = make_pdf(path, True, "-0.03", "-0.05")
    with pytest.raises(ValueError, match="positional"):
        verify_printed_deviations(path, [spec, dict(spec, ref="Other", lower=-.06)], digest)
    with pytest.raises(ValueError, match="expected 2"):
        verify_printed_deviations(path, [spec, dict(spec, ref="Other")], digest)
    digest = make_pdf(path, False, "-0.03", "-0.05")
    with pytest.raises(ValueError, match="unresolved"):
        verify_printed_deviations(path, [spec], digest)
