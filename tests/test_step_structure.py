"""Synthetic STEP structure fixtures. No CAD or archive files required."""
import pytest

from cadmcp.learn import step_structure as step


def exchange(*records):
    return ("ISO-10303-21;HEADER;FILE_SCHEMA(('CONFIG_CONTROL_DESIGN'));ENDSEC;DATA;\n"
            + "\n".join(records) + "\nENDSEC;END-ISO-10303-21;").encode()


def item(n, name, code="A"):
    return (f"#{n} = PRODUCT_DEFINITION('a,#998', $, #{n+100}, #900);\n"
            f"#{n+100}=PRODUCT_DEFINITION_FORMATION('', '', #{n+200});\n"
            f"#{n+200}=PRODUCT('{code}', '{name}', $, (#901));")


def link(n, parent, child):
    return (f"#{n} = NEXT_ASSEMBLY_USAGE_OCCURRENCE('1', 'ref, #998', $, "
            f"#{parent}, /* ; , #888 */ #{child}, $);")


def sample():
    return exchange(item(1, "Root"), item(2, "Post"), link(10, 1, 2))


def test_expand_shared_definition_per_path_and_read_product_name():
    data = exchange(
        "/* #2=PRODUCT('', '', $, (#999));*/",
        item(1, "主装配;#1"), item(2, "O''Neil;/*;*/#8, 日本"),
        item(3, r"\X2\95e8\X0\ \X4\0001F600\X0\ \X\DF \\X"),
        link(10, 1, 2), link(11, 2, 3), link(12, 1, 2),
    ).replace(b"FORMATION('', '', #201)", b"FORMATION_WITH_SPECIFIED_SOURCE('', '', #201, .MADE.)")
    assert step.step_occurrences(data) == [
        {"definition": "#1", "name": "主装配;#1", "path": []},
        {"definition": "#2", "name": "O'Neil;/*;*/#8, 日本", "path": ["#10"]},
        {"definition": "#3", "name": "门 😀 ß \\X", "path": ["#10", "#11"]},
        {"definition": "#2", "name": "O'Neil;/*;*/#8, 日本", "path": ["#12"]},
        {"definition": "#3", "name": "门 😀 ß \\X", "path": ["#12", "#11"]},
    ]


def test_duplicate_labels_preserve_definition_identity_and_empty_name_falls_back_to_id():
    data = exchange(item(1, "Root"), item(2, "Post"), item(3, "", code="Post"),
                    link(10, 1, 2), link(11, 1, 3))
    assert step.step_occurrences(data)[1:] == [
        {"definition": "#2", "name": "Post", "path": ["#10"]},
        {"definition": "#3", "name": "Post", "path": ["#11"]},
    ]


def test_ignore_style_usage_and_allow_internal_single_pass_collection():
    extra = "#501=SURFACE_STYLE_USAGE(.BOTH., #502);"
    data = exchange(item(1, "Root"), extra, item(2, "Post"), link(10, 1, 2))
    seen = {}

    def collect(key, kind, statement):
        assert key not in seen
        seen[key] = (kind, statement)

    assert step.step_occurrences(data, _visit=collect) == step.step_occurrences(sample())
    assert seen[501] == (b"SURFACE_STYLE_USAGE", extra[:-1].encode())
    assert len(seen) == 8


def test_comment_across_buffer_boundary_and_footer_comment():
    data = sample()
    start = data.index(b"#10 =")
    padding = b" " * (256 * 1024 - 1 - start)
    data = data[:start] + padding + b"/* #10 = ( ; */" + data[start:] + b" /* end */ "
    assert step.step_occurrences(data) == step.step_occurrences(sample())


@pytest.mark.parametrize("old,new", [
    (b"ISO-10303-21;", b""),
    (b"HEADER;", b""),
    (b"DATA;", b""),
    (b"END-ISO-10303-21;", b""),
    (b"ENDSEC;END-ISO", b"END-ISO"),
    (b"END-ISO-10303-21;", b"END-ISO-10303-21;#22=OTHER();"),
    (b"#102,", b"#404,"),
    (b"#202)", b"#203)"),
    (b"#10 =", b"#001 ="),
    (b"#10 =", b"#10 = OTHER();#10 ="),
    (b"#10 =", b"#9 = ASSEMBLY_COMPONENT_USAGE();#10 ="),
    (b"#10 =", b"#9 = SPECIFIED_HIGHER_USAGE_OCCURRENCE();#10 ="),
    (b"#10 =", b"#9 = (NEXT_ASSEMBLY_USAGE_OCCURRENCE());#10 ="),
    (b"#2, $", b"#3, $"),
    (b"#2, $", b"$, $"),
    (b"#2, $", b"#2, #2, $"),
    (b"'Post'", b"'bad\\X2\\FF\\X0\\'"),
    (b"'Post'", b"'bad\\X4\\FFFFFFFF\\X0\\'"),
    (b"'Post'", b"'bad\\S\\x'"),
    (b"'Post'", b"'bad\\X2\\0000\\X0\\'"),
])
def test_reject_partial_or_malformed_evidence(old, new):
    assert old in sample()
    with pytest.raises(ValueError):
        step.step_occurrences(sample().replace(old, new, 1))


@pytest.mark.parametrize("links", [
    [],
    [link(10, 1, 2)],  # orphan
    [link(10, 1, 2), link(11, 3, 2)],  # multiple roots
    [link(10, 1, 2), link(11, 2, 3), link(12, 3, 1)],  # cycle with no root
    [link(10, 1, 2), link(11, 2, 3), link(12, 3, 2)],  # reachable cycle
    [link(10, 1, 2), link(11, 3, 3)],  # disconnected cycle
])
def test_require_one_complete_acyclic_assembly(links):
    with pytest.raises(ValueError):
        step.step_occurrences(exchange(item(1, "A"), item(2, "B"), item(3, "C"), *links))


def test_non_assembly_and_misleading_comment_rejected():
    with pytest.raises(ValueError, match="expected a STEP assembly"):
        step.step_occurrences(exchange(item(1, "Part"), "/* NEXT_ASSEMBLY_USAGE_OCCURRENCE(); */"))


@pytest.mark.parametrize("bound,limit", [
    ("MAX_STEP_BYTES", 100), ("_MAX_ROWS", 6), ("_MAX_DEPTH", 1), ("_MAX_PATH_ITEMS", 6),
])
def test_no_partial_result_on_expansion_or_input_limit(monkeypatch, bound, limit):
    monkeypatch.setattr(step, bound, limit)
    data = exchange(item(1, "A"), item(2, "B"), item(3, "C"),
                    link(10, 1, 2), link(11, 1, 2), link(12, 2, 3), link(13, 2, 3))
    with pytest.raises(ValueError):
        step.step_occurrences(data)


def test_optional_usage_label_keeps_positional_references():
    data = sample().replace(b"'ref, #998'", b"$")
    assert step.step_occurrences(data) == step.step_occurrences(sample())
    with pytest.raises(ValueError):
        step.step_occurrences(data.replace(b"#2, $", b"$, $"))


@pytest.mark.parametrize("attached", [True, False])
def test_index_does_not_guess_bom_from_product_order(tmp_path, attached):
    from cadmcp.geom.step_text import read_step
    from cadmcp.learn.records import new_record

    p = tmp_path / "multi.stp"
    usage = link(10, 1, 2) if attached else "/* " + link(10, 1, 2).replace("/* ; , #888 */", "") + " */"
    p.write_bytes(exchange(item(2, "Pad", "P"), item(1, "Root", "R"), usage))
    record = read_step(p, new_record(p, tmp_path, "step", "model"))
    assert record["kind"] == ("assembly" if attached else "model")
    assert record["texts"] == ["P", "R"]
    assert "components" not in record and "product" not in record["properties"]
    assert record["step_structure"] == dict(product_count=2, usage_count=int(attached),
                                             complete=True, tree_verified=False)


def test_old_step_product_order_is_rechecked_without_touching_source(tmp_path):
    import json
    from cadmcp.learn.scan import _done, load

    old = dict(abs="old.step", source="step", kind="assembly", status="ok", size=4, mtime=7,
               components=[dict(name="wrong")], properties={"product": "wrong"})
    path = tmp_path / "records.jsonl"
    path.write_text(json.dumps(old) + "\n", encoding="utf8")
    assert not _done(tmp_path)
    clean, = load(tmp_path)
    assert clean["kind"] == "model" and not clean["properties"] and "components" not in clean
    assert json.loads(path.read_text("utf8")) == old
    with path.open("a", encoding="utf8") as stream:
        stream.write(json.dumps(dict(old, components=[], step_structure={"usage_count": 1})) + "\n")
    assert _done(tmp_path) == {"old.step": (4, 7)}
    assert load(tmp_path)[0]["kind"] == "assembly"


def test_streamed_tree_and_hash_equal_byte_reader(tmp_path, monkeypatch):
    import hashlib
    from cadmcp.learn.step_review import review_step

    data = sample()
    # A comment delimiter crosses the 256 KiB buffer boundary.
    data = b" " * (256*1024-1) + b"/* ignore; */" + data + b"/* end */"
    src = tmp_path / "test.step"
    src.write_bytes(data)
    expected = step.step_occurrences(data)
    monkeypatch.setattr(step, "MAX_STEP_BYTES", 10)
    with pytest.raises(ValueError):
        step.step_occurrences(data)
    result = review_step(src)
    assert result["exchange"] == expected
    assert result["sha256"]["step"] == hashlib.sha256(data).hexdigest()
    assert not result["production_release"]


@pytest.mark.parametrize("suffix", [b"/* unfinished", b"x", b"'", b";", b"/", b"*", b"#20=OTHER()"])
def test_stream_rejects_extra_or_unfinished_data(tmp_path, suffix):
    src = tmp_path / "broken.step"
    src.write_bytes(sample()+suffix)
    with pytest.raises(ValueError):
        step.read_step_tree(src)


def test_stream_limits_and_detects_replaced_source(tmp_path, monkeypatch):
    src = tmp_path / "file.stp"
    src.write_bytes(sample())
    with monkeypatch.context() as patch:
        patch.setattr(step, "MAX_TREE_BYTES", 1)
        with pytest.raises(ValueError):
            step.read_step_tree(src)

    old = step._expand

    def change(records, collect=None):
        result = old(records, collect)
        with src.open("ab") as stream:
            stream.write(b" ")
        return result

    monkeypatch.setattr(step, "_expand", change)
    with pytest.raises(ValueError, match="changed"):
        step.read_step_tree(src)


def test_stream_rejects_long_unterminated_statement_and_duplicate_high_id(tmp_path):
    src = tmp_path / "file.stp"
    src.write_bytes(exchange(item(1, "Root"), item(2, "Post"), link(10, 1, 2),
                             "#15000001=X();#15000001=Y();"))
    with pytest.raises(ValueError, match="duplicate"):
        step.read_step_tree(src)
    src.write_bytes(sample()+b" "*(9*1024**2))
    with pytest.raises(ValueError, match="too large"):
        step.read_step_tree(src)


def test_product_bytes_preserve_gbk_without_accepting_identity(tmp_path):
    raw = "门板".encode("gbk")
    path = tmp_path / "legacy.stp"
    path.write_bytes(sample().replace(b"Post", raw))
    with pytest.raises(UnicodeDecodeError):
        step.read_step_tree(path)
    result = step.review_product_bytes(path)
    assert not result["identity_verified"] and not result["production_release"]
    assert result["occurrences"][1] == {"path": ["#10"], "definition": "#2", "product": "#202"}
    product = result["products"]["#202"]
    assert product["candidates"] == {"gbk": "门板"}
    assert bytes.fromhex(product["name_hex"]) == b"'" + raw + b"'"
    assert "exchange" not in result


def test_product_bytes_preserve_alternatives_invalid_and_empty_fields(tmp_path):
    path = tmp_path / "mixed.stp"
    path.write_bytes(exchange(item(1, "轴承"), item(2, "", code="O''Neil"), item(3, "Bad"),
                              link(10, 1, 2), link(11, 1, 3)).replace(b"Bad", b"\xff"))
    products = step.review_product_bytes(path)["products"]
    assert products["#201"]["candidates"] == {"utf-8": "轴承", "gbk": "杞存壙"}
    assert products["#202"]["selected"] == "identifier"
    assert products["#202"]["candidates"]["gbk"] == "O'Neil"
    assert products["#203"]["candidates"] == {}


def test_product_bytes_still_rejects_missing_parent(tmp_path):
    path = tmp_path / "broken.stp"
    path.write_bytes(exchange(item(1, "Root"), item(2, "Child"), link(12, 3, 2)))
    with pytest.raises(ValueError, match="unresolved"):
        step.review_product_bytes(path)


def test_byte_review_cli_is_separate_from_identity(tmp_path, capsys):
    import json
    from cadmcp.cli import main

    path = tmp_path / "sample.step"
    path.write_bytes(sample())
    args = ["learn", "step-structure", str(path), "--review-product-bytes"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["scope"] == "product_bytes_only"
    assert main([*args, "--poses"]) == 2
    assert "cannot be combined" in capsys.readouterr().err
