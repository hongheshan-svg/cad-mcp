import anyio
import pytest

from cadmcp.gateway.server import init
from cadmcp.learn.mate_notes import MateReview, review_mate_notes
from cadmcp.learn.textmine import manufacturing_note, technical_note_lines


def page(number, *lines, digest="a", index=1):
    return dict(part_no=number, sha256=digest*64, page=index, lines=list(lines))


def pair(*pages):
    return MateReview(active=("A-01", "B-02C"), basis="fixture, station 2", other_numbers=["B-02"], pages=list(pages))


def test_revision_mismatch_and_split_line():
    result = review_mate_notes(pair(page("A-01", "与“B-02”", "配作及拧进/出灵活合理"),
                                    page("B-02C", "注：灵活拧入A-01", digest="b")))
    assert not result["reciprocal_mentions"]
    assert result["missing_peer_mentions"] == ["A-01"]
    assert result["findings"][0]["lines"] == [1, 2]
    assert result["findings"][0]["status"] == "other_mentioned"
    assert result["findings"][0]["numbers"] == ["B-02"]


@pytest.mark.parametrize("line", ["与B-02C配做", "与图号为:B-02C的图纸配合制作", "B-02C能轻松放入",
                                  "与B-02C配磨", "与B-02C配钻", "与B-02C配铰"])
def test_alternate_wording(line):
    assert manufacturing_note(line)
    assert technical_note_lines([line]) == [line]
    assert review_mate_notes(pair(page("A-01", line)))["findings"][0]["status"] == "peer_mentioned"


def test_no_page_join_self_or_prefix_match():
    result = review_mate_notes(pair(page("A-01", "与B-02C"),
                                    page("A-01", "配作", "装配作业", "与B-02C1配做", "与B-02C和B-02配做",
                                         "不与B-02C配作", "与A-01配作", "与样件配做", index=2)))
    assert [r["status"] for r in result["findings"]] == ["unresolved"] + ["ambiguous"]*4 + ["unresolved"]
    assert not result["reciprocal_mentions"]


def test_deduplication_and_distinct_sources():
    a = page("A-01", "与B-02C配做")
    b = page("B-02C", "与A-01配做", digest="b")
    result = review_mate_notes(pair(a, a, b, dict(b, sha256="c"*64)))
    assert result["unique_pages"] == 3 and result["duplicate_pages"] == 1
    assert result["reciprocal_mentions"] and result["multiple_sources"] == ["B-02C"]
    assert not result["production_release"] and not result["source_verified"]
    with pytest.raises(ValueError):
        review_mate_notes(pair(a, dict(b, sha256=a["sha256"])))
    with pytest.raises(ValueError):
        review_mate_notes(pair(a, dict(a, lines=["与样件配做"])))


def test_tool(svc):
    server = init(svc)

    async def run():
        req = pair(page("A-01", "与B-02C配作"))
        result = await server.call_tool("cad_review_mate_notes", {"request": req.model_dump(mode="json")})
        assert result.structured_content["missing_peer_mentions"] == ["B-02C"]

    anyio.run(run)
