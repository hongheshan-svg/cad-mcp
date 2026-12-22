"""Saved-field inventory is independent of the native survey corpus."""
import hashlib
import json
import os

import pytest

from cadmcp.learn import creo_scan
from cadmcp.learn.creo_scan import scan_creo_metadata
from test_creo_metadata import _pair, _ugc


def _rows(corpus):
    return [json.loads(line) for line in (corpus / "creo-metadata.jsonl").read_bytes().splitlines()]


def test_reader_upgrade_retries_a_previously_unknown_document(tmp_path):
    corpus = tmp_path / "out"
    corpus.mkdir()
    model = tmp_path / "part.prt.1"
    model.write_bytes(_ugc())
    stat = model.stat()
    old = dict(abs=str(model.resolve()), size=stat.st_size, mtime_ns=stat.st_mtime_ns, status="unsupported")
    (corpus / "creo-metadata.jsonl").write_text(json.dumps(old) + "\n", encoding="utf8")
    assert scan_creo_metadata([tmp_path], corpus)["ok"] == 1
    assert scan_creo_metadata([tmp_path], corpus)["unchanged"] == 1
    assert len(_rows(corpus)) == 2 and _rows(corpus)[0] == old


def test_latest_only_and_no_native_records(tmp_path):
    root = tmp_path / "input"
    corpus = tmp_path / "out"
    root.mkdir()
    corpus.mkdir()
    native = corpus / "records.jsonl"
    native.write_bytes(b"existing native data\n")
    (root / "pin.prt.9").write_bytes(_ugc())
    pin = root / "Pin.PRT.11"
    data = _ugc(props=_pair(b"PARTNO", b"P12"))
    pin.write_bytes(data)
    (root / "part.sldprt").write_bytes(data)
    (root / "drawing.pdf").write_bytes(data)
    (root / "backup").mkdir()
    (root / "backup" / "pin.prt.12").write_bytes(data)
    (root / "图纸.drw.2").write_bytes(_ugc(b"DRAWING", models=b"\x01PIN.PRT\0"))
    (root / "assembly.asm").write_bytes(_ugc(b"ASSEMBLY"))
    stats = scan_creo_metadata([root, root], corpus)
    assert stats == dict(total=3, ok=3, invalid=0, unsupported=0, error=0, unchanged=0)
    rows = {r["kind"]: r for r in _rows(corpus)}
    assert rows["part"]["abs"] == str(pin.resolve())
    assert rows["part"]["file"] == pin.name
    assert rows["part"]["size"] == len(data)
    assert rows["part"]["mtime_ns"] == pin.stat().st_mtime_ns
    assert rows["part"]["sha256"] == hashlib.sha256(data).hexdigest()
    assert rows["part"]["properties"] == {"PARTNO": "P12"}
    assert rows["drawing"]["drawing_models"] == ["PIN.PRT"]
    assert all(row["read_level"] == "saved_metadata" and not row["geometry_verified"] for row in rows.values())
    assert native.read_bytes() == b"existing native data\n"
    assert {p.name for p in corpus.iterdir()} == {"records.jsonl", "creo-metadata.jsonl"}


def test_incremental_by_absolute_path_size_and_nanoseconds(tmp_path):
    roots = [tmp_path / "first", tmp_path / "second"]
    corpus = tmp_path / "out"
    stamp = 1_700_000_000_000_000_000
    for root in roots:
        root.mkdir()
        path = root / "pin.prt.1"
        path.write_bytes(_ugc())
        os.utime(path, ns=(stamp, stamp))
    assert scan_creo_metadata(roots, corpus, limit=1)["ok"] == 1
    assert scan_creo_metadata(roots, corpus, limit=1)["unchanged"] == 1
    assert len({r["abs"] for r in _rows(corpus)}) == 2
    assert scan_creo_metadata(roots, corpus)["unchanged"] == 2
    os.utime(path, ns=(stamp, stamp + 10_000))
    assert scan_creo_metadata(roots, corpus)["ok"] == 1
    path.write_bytes(_ugc(props=_pair(b"PARTNO", b"fresh")))
    os.utime(path, ns=(stamp, stamp + 10_000))
    assert scan_creo_metadata(roots, corpus)["ok"] == 1
    assert _rows(corpus)[-1]["properties"] == {"PARTNO": "fresh"}
    newer = path.with_suffix(".2")
    newer.write_bytes(path.read_bytes())
    os.utime(newer, ns=(stamp, stamp + 10_000))
    assert scan_creo_metadata(roots, corpus)["ok"] == 1
    assert _rows(corpus)[-1]["file"] == newer.name


def test_type_mismatch_and_unreadable_formats_do_not_supply_properties(tmp_path):
    corpus = tmp_path / "out"
    (tmp_path / "wrong.asm.3").write_bytes(_ugc(props=_pair(b"PARTNO", b"not-an-assembly")))
    (tmp_path / "bad.prt").write_bytes(_ugc()[:-20])
    (tmp_path / "other.prt").write_bytes(b"other format")
    stats = scan_creo_metadata([tmp_path], corpus)
    assert stats == dict(total=3, ok=0, invalid=2, unsupported=1, error=0, unchanged=0)
    rows = _rows(corpus)
    wrong = next(t for t in rows if t["file"] == "wrong.asm.3")
    assert wrong["expected_kind"] == "assembly" and wrong["kind"] == "part"
    assert wrong["issues"] == ["suffix_kind_mismatch"]
    assert all(not t["properties"] and not t["evidence"] and t["read_level"] is None for t in rows)
    assert scan_creo_metadata([tmp_path], corpus)["unchanged"] == 3
    assert _rows(corpus) == rows


@pytest.mark.parametrize("mode", ["modify", "remove", "read_error", "transient_size", "reader_detected"])
def test_failed_reads_are_retried(tmp_path, monkeypatch, mode):
    target = tmp_path / "a.prt"
    original = _ugc(props=_pair(b"QTY", b"1"))
    target.write_bytes(original)
    (tmp_path / "b.prt").write_bytes(original)
    corpus = tmp_path / "out"
    reader = creo_scan.read_creo_metadata

    def race(path):
        row = reader(path)
        if path == target:
            if mode == "remove":
                target.unlink()
            elif mode == "modify":
                target.write_bytes(_ugc(props=_pair(b"QTY", b"12")))
            elif mode == "transient_size":
                row["size"] += 1
            elif mode == "reader_detected":
                row.update(status="invalid", issues=["file_size_changed"])
            else:
                raise OSError("transient")
        return row

    monkeypatch.setattr(creo_scan, "read_creo_metadata", race)
    stats = scan_creo_metadata([tmp_path], corpus)
    assert stats["ok"] == stats["error"] == 1
    first = _rows(corpus)[0]
    assert first["status"] == "error" and first["issues"]
    assert not first["properties"] and not first["sha256"]
    monkeypatch.setattr(creo_scan, "read_creo_metadata", reader)
    if mode == "remove":
        target.write_bytes(original)
    stats = scan_creo_metadata([tmp_path], corpus)
    assert stats["ok"] == stats["unchanged"] == 1
    assert _rows(corpus)[-1]["properties"] == {"QTY": "12" if mode == "modify" else "1"}


def test_replacement_with_same_size_and_mtime_is_not_a_stable_read(tmp_path, monkeypatch):
    corpus = tmp_path / "out"
    path = tmp_path / "original.prt"
    path.write_bytes(_ugc(props=_pair(b"QTY", b"1")))
    stamp = path.stat().st_mtime_ns
    other = tmp_path / "swap.tmp"
    other.write_bytes(_ugc(props=_pair(b"QTY", b"2")))
    os.utime(other, ns=(stamp, stamp))
    reader = creo_scan.read_creo_metadata

    def replace(path):
        row = reader(path)
        other.replace(path)
        return row

    monkeypatch.setattr(creo_scan, "read_creo_metadata", replace)
    assert scan_creo_metadata([tmp_path], corpus)["error"] == 1
    assert _rows(corpus)[0]["issues"] == ["file_changed_during_read"]
    monkeypatch.setattr(creo_scan, "read_creo_metadata", reader)
    assert scan_creo_metadata([tmp_path], corpus)["ok"] == 1
    assert _rows(corpus)[1]["properties"] == {"QTY": "2"}


@pytest.mark.parametrize("tail", [b'{"file":"\xe6', b'{"file":', b""])
def test_interruption_and_partial_last_record(tmp_path, monkeypatch, tail):
    corpus = tmp_path / "out"
    for stem in ("a", "b"):
        (tmp_path / f"{stem}.prt").write_bytes(_ugc())
    reader = creo_scan.read_creo_metadata

    def interrupt(path):
        if path.name == "b.prt":
            raise KeyboardInterrupt
        return reader(path)

    monkeypatch.setattr(creo_scan, "read_creo_metadata", interrupt)
    with pytest.raises(KeyboardInterrupt):
        scan_creo_metadata([tmp_path], corpus)
    log = corpus / "creo-metadata.jsonl"
    assert len(_rows(corpus)) == 1
    log.write_bytes(log.read_bytes() + tail if tail else log.read_bytes().rstrip(b"\n"))
    monkeypatch.setattr(creo_scan, "read_creo_metadata", reader)
    stats = scan_creo_metadata([tmp_path], corpus)
    assert stats["ok"] == stats["unchanged"] == 1
    assert [r["file"] for r in _rows(corpus)] == ["a.prt", "b.prt"]


@pytest.mark.parametrize("bad", [True, 1.5, -1])
def test_invalid_limit(tmp_path, bad):
    with pytest.raises(ValueError, match="limit"):
        scan_creo_metadata([tmp_path], tmp_path / "out", bad)
