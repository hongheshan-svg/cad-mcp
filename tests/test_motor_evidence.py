import pytest

from cadmcp.learn.motor_evidence import motor_review
from cadmcp.learn.store import Learned, build_index


def part(**values):
    return dict({"name": "感应电机", "kind": "part", "source": "solidworks",
                 "abs": "D:/test/drive.sldprt", "properties": {"名称": "异步电机"},
                 "feature_names": ["外形"] * 399 + ["P123／4 无刷直流减速电机"]}, **values)


def test_native_motor_mismatch_search(tmp_path):
    store = Learned(tmp_path)
    store._write("index.json", build_index([part()]))
    for query in ("感应电机", "P123／4", "无刷直流", "P123/4"):
        row, = store.find_similar(kind="part", text=query)
        review = row["motor_review"]
        assert review["basis"] == "native" and review["native_limit_reached"]
        assert review["selection_verified"] is False and "铭牌" in row["why"]
        assert review["evidence"][-1]["first_line"] == 400
        assert review["evidence"][-1]["family"] == "brushless_dc"


def test_saved_index_after_excerpt_and_repeated_lines():
    saved = {"text_fields": {"feature_text": "x"*500 + "\n" + "stepper motor\n"*600},
             "truncated_fields": ["feature_text"]}
    row, = build_index([part(read_level="saved_index", saved_index=saved, size=60, mtime=1)])
    review = row["motor_review"]
    assert review["basis"] == "saved_index" and review["truncated_fields"] == ["feature_text"]
    assert review["evidence"][-1]["matching_lines"] == 600
    assert len(review["evidence"]) == 3 and review["evidence"][-1]["family"] == "stepper"
    assert "stepper" not in row["saved_index"]["text_excerpts"]["feature_text"]


@pytest.mark.parametrize("change", [
    dict(kind="assembly"), dict(source="creo"), dict(read_level="drawing_reference"),
    dict(errors=["partial"]), dict(name="电机座", properties={}),
    dict(feature_names=["induction motor", "BLDC123", "减速电机", "伺服电机"]),
    dict(read_level="saved_index", saved_index={}),
])
def test_missing_or_ambiguous_motor_evidence(change):
    assert motor_review(part(**change)) is None


def test_labels_alone_can_conflict():
    review = motor_review(part(name="BLDC", properties={"Description": "asynchronous motor"}, feature_names=[]))
    assert {e["family"] for e in review["evidence"]} == {"induction", "brushless_dc"}
