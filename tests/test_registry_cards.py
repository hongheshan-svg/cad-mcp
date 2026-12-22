import ast
import re
from pathlib import Path

import pytest

from cadmcp.errors import CadError
from cadmcp.registry import cards

REPO = Path(__file__).resolve().parent.parent
ENTRIES = cards.entries()
IDS = [e.id for e in ENTRIES]
CODE = "\n".join(p.read_text(encoding="utf-8") for p in (REPO / "src" / "cadmcp").rglob("*.py"))
# 知识卡里字母数字混排的词只应是规则号、公差等级和粗糙度代号；其他编号、批次号和本机路径一律不收。
PUBLIC_CODE = re.compile(r"[A-Z]\d{3}|IT\d{1,2}|Ra\d*")
PRIVATE = re.compile(r"batch\s*\d+|(?<![A-Za-z])[A-Za-z]:[\\/]|[A-Za-z] ?盘|/Users/|/Volumes/", re.IGNORECASE)


def _unlisted_codes(text):
    words = re.findall(r"(?<![A-Za-z0-9])[A-Za-z0-9]{3,}(?![A-Za-z0-9])", text)
    return [w for w in words if re.search("[A-Za-z]", w) and re.search(r"\d", w) and not PUBLIC_CODE.fullmatch(w)]


def test_all_cards_load():
    assert len(ENTRIES) == len(list(cards.ROOT.glob("*.md"))) >= 20
    for e in ENTRIES:
        assert e.kind == "card" and (cards.ROOT / f"{e.id.split('/')[1]}.md").is_file()
        assert e.status == "draft" and e.stability == "experimental" and e.approved_by is None
        assert e.stages and e.tags


@pytest.mark.parametrize("entry", ENTRIES, ids=IDS)
def test_card_content(entry):
    body = cards.read(entry.id)["content"]
    assert 300 <= len(body) <= 1200, len(body)
    text = (cards.ROOT / f"{entry.id.split('/')[1]}.md").read_text(encoding="utf-8")
    assert not PRIVATE.findall(text) and not _unlisted_codes(text)


@pytest.mark.parametrize("entry", ENTRIES, ids=IDS)
def test_card_references(entry):
    for part in entry.source.split(";"):
        file, _, heading = part.strip().partition("#")
        path = REPO / file
        assert path.is_file(), file
        if heading:
            headings = re.findall(r"^#{1,6} (.+?)\s*$", path.read_text(encoding="utf-8"), re.MULTILINE)
            assert heading in headings, f"{file}#{heading}"
    for rule in entry.rules:
        assert re.search(rf"""["']{rule}["']""", CODE), rule
    for ref in entry.related:
        assert ref in IDS or ref.startswith("module/"), ref


@pytest.mark.parametrize("entry", ENTRIES, ids=IDS)
def test_card_conditions(entry):
    for condition in [*entry.applies_when, *entry.excludes_when]:
        try:
            from cadmcp.expr import evaluate_condition
        except ImportError:
            tree = ast.parse(condition, mode="eval")
            allowed = (ast.Expression, ast.Compare, ast.BoolOp, ast.UnaryOp, ast.Name, ast.Constant,
                       ast.Load, ast.cmpop, ast.boolop, ast.unaryop)
            assert all(isinstance(n, allowed) for n in ast.walk(tree)), condition
        else:
            assert evaluate_condition(condition, {}) is None, condition


def _card(tmp_path, name, head, body="正文"):
    (tmp_path / name).write_text(f"---\n{head}\n---\n{body}\n", encoding="utf-8")


HEAD = "id: card/a\ntitle: 甲\nsummary: 摘要\nsource: docs/DESIGN.md"


def test_injected_root(tmp_path):
    _card(tmp_path, "a.md", HEAD)
    assert [e.id for e in cards.entries(tmp_path)] == ["card/a"]
    assert cards.read("card/a", tmp_path) == {"content": "正文"}
    with pytest.raises(CadError, match="card/none"):
        cards.read("card/none", tmp_path)


@pytest.mark.parametrize("text,match", [
    ("没有文件头", "缺少"),
    ("---\nid: card/a\n", "结束"),
    ("---\nid: [\n---\n正文", "非法"),
    (f"---\n{HEAD}\nextra: 1\n---\n正文", "非法"),
    (f"---\n{HEAD}\nstatus: approved\n---\n正文", "非法"),
    (f"---\n{HEAD}\n---\n", "正文为空"),
    (f"---\n{HEAD.replace('card/a', 'card/b')}\n---\n正文", "文件名不符"),
])
def test_bad_card(tmp_path, text, match):
    (tmp_path / "a.md").write_text(text, encoding="utf-8")
    with pytest.raises(CadError, match=match):
        cards.entries(tmp_path)


def test_duplicate_id(tmp_path):
    _card(tmp_path, "a.md", HEAD)
    _card(tmp_path, "a-copy.md", HEAD)
    with pytest.raises(CadError, match="重复"):
        cards.entries(tmp_path)


def test_missing_root(tmp_path):
    with pytest.raises(CadError, match="不存在"):
        cards.entries(tmp_path / "none")
