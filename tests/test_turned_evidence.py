import hashlib
from types import SimpleNamespace

import pytest

from cadmcp.turned_evidence import TurnedEvidence, _labels, checked_labels


ROWS = [("外圆", "X", 0, 0, 17, 16, 16), ("B1", "X", 0, 0, 6, 9.06, 9.06)]
LINES = ["9.06 ±0.04", "M16*1.5 配作", "装配面不得划伤"]


@pytest.fixture
def req():
    return TurnedEvidence(file="purchase.pdf", expected_sha256=hashlib.sha256(b"pdf").hexdigest(),
                          step_sha256="b"*64, revision="A1", material="SUS303", basis="section XZ",
                          bore_tolerances=[dict(bore="B1", diameter_mm=9.06, plus_minus_mm=.04)],
                          external_thread=dict(diameter_mm=16, pitch_mm=1.5), notes=[LINES[-1]])


def test_callouts(req):
    labels = _labels(req, ROWS, LINES)
    assert "Φ9.06 ±0.04" in labels[1] and "M16×1.5 配作" in labels[2]
    assert labels[3] == LINES[-1]


@pytest.mark.parametrize("rows,lines", [
    (ROWS, LINES+["Φ9.06 ±0.05"]),
    (ROWS, LINES+["M16×2"]),
    (ROWS, LINES[:2]+["装配面不得划伤，另有要求"]),
    (ROWS, ["9.07 ±0.04", *LINES[1:]]),
    (ROWS, [LINES[0], "M16×2", LINES[-1]]),
    (ROWS, [LINES[0], "M16×1.5 左旋", LINES[-1]]),
    (ROWS+ROWS[1:], LINES),
    (ROWS+ROWS[:1], LINES),
    (ROWS[:1]+[("B2", "X", 0, 0, 6, 9.06, 9.06)], LINES),
    (ROWS[:1]+[("B1", "X", 0, 0, 6, 9.06, 10)], LINES),
])
def test_reject_unbound_callout(req, rows, lines):
    with pytest.raises(ValueError):
        _labels(req, rows, lines)


def test_purchase_source(req):
    source = SimpleNamespace(expected_sha256=req.step_sha256, file="nutA1.step")
    with pytest.raises(ValueError, match="source_mismatch"):
        checked_labels(req, b"changed", None, source, ROWS)
    with pytest.raises(ValueError, match="pdf_unreadable"):
        checked_labels(req, b"pdf", None, source, ROWS)
    source.expected_sha256 = "c"*64
    with pytest.raises(ValueError, match="source_mismatch"):
        checked_labels(req, b"pdf", None, source, ROWS)


def test_purchase_title_fields(req, monkeypatch):
    import pypdfium2 as pdf

    class Page:
        def close(self):
            pass

        def get_textpage(self):
            return self

        def count_chars(self):
            return 100

        def get_text_bounded(self):
            return "\n".join(LINES)

    class Document(list):
        def close(self):
            pass

    monkeypatch.setattr(pdf, "PdfDocument", lambda data: Document([Page()]))
    title = dict(code="nutA1", name="nut", material="SUS303", revision="A1")
    monkeypatch.setattr("cadmcp.turned_evidence.purchase_title", lambda *args: title)
    info = SimpleNamespace(part_no="nutA1", title="nut")
    source = SimpleNamespace(expected_sha256=req.step_sha256, file="nutA1.step")
    assert checked_labels(req, b"pdf", info, source, ROWS) == _labels(req, ROWS, LINES)
    for key in title:
        with monkeypatch.context() as ctx:
            ctx.setitem(title, key, "wrong")
            with pytest.raises(ValueError, match="title_mismatch"):
                checked_labels(req, b"pdf", info, source, ROWS)
    req.page = 2
    with pytest.raises(ValueError, match="page_missing"):
        checked_labels(req, b"pdf", info, source, ROWS)
