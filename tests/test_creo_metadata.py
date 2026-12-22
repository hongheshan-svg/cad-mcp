"""Synthetic UGC fragments only. No production model data or CAD process required."""
import hashlib

import pytest

from cadmcp.learn import creo_metadata
from cadmcp.learn.creo_metadata import read_creo_metadata


def _pair(key, value, backup=None, *, labelled=False):
    tag = b"\xe0\nvalue(s_val)\0" if labelled else b""
    return (b"\xe3"+key+b"\0'\x88 \xe33"+tag+value+b"\0\xf7\x14\xe33"
            +(value if backup is None else backup)+b"\0\xf7\x15")


def _row(text):
    assert len(text) <= 80
    return text.ljust(80, b"#")+b"\n"


def _ugc(kind=b"PART", props=b"", models=None, *, duplicate_section=False, adjacent=None,
         unit=b"mmNs", creo3=False, family=None):
    header = b"#UGC:2 "+kind+b" 1905 1360 810 1 1 15 3600 2018050 00000000 \\\n#-END_OF_UGC_HEADER\n"
    header = header.replace(b"00000000", b"%08x" % len(header))
    version = b"#Creo  TM  5.0  synthetic metadata fixture 5.0.0.0\n"
    encoding = 1835 if creo3 else 1905
    if creo3:
        header = header.replace(b"1905", b"1835", 1)
        version = b"#Creo  TM  3.0  synthetic metadata fixture M030\n"
    table = _row(b"#UGC_TOC 2 2 81 17")
    sections = [
        (b"BasicText", b"\xe0\0Sld_BasicText\0\xe0\nprincipal_sys_units\0\xf2"+unit
         +b"\0\xe0\x01_principal_sys_units_id\0X\xf2"),
        (b"LargeText", b"\xe0\0Sld_LargeText\0"+_pair(b"PARTNO", b"wrong-context")
         +b"\xe0\0symtbl\0"+props+b"\xe0\0p_sym_data_arr\0\xf2"),
        (b"Other", _pair(b"DESCRIPTION", b"outside-section")),
    ]
    if family is not None:
        sections.append((b"FamilyInf", family))
    if models is not None:
        sections.append((b"Dwg_Models", b"\xe0\0Models\0\xe2\xe0\nmodel_names\0\xf8"+models+b"\xf1"))
    if duplicate_section:
        sections.append(sections[0])
    if adjacent:
        sections.insert(1, adjacent)
    payload = bytearray()
    entries = []
    for name, data in sections:
        start = len(version)+3*81+len(payload)
        body = b"#"+name+b"\n"+data
        legacy = (name, data) == adjacent
        entry = b"%s %x %x %x %d 9 -1 0000 0000" % (name, start, len(body), len(data), 1422 if legacy else encoding)
        entries.append(_row(entry))
        payload += body + (b"" if legacy else b"#\n")
    tail = _row(b"#UGC_TOC 2 %d 81 17" % len(entries))+b"".join(entries[1:])+_row(b"")
    link = _row(b"NEXT_TOC_ENTRY %x %x 0 %d 1 -1 0000 0000" % (len(version)+3*81+len(payload), len(tail), encoding))
    return header+version+table+entries[0]+link+payload+tail+b"#END_OF_UGC\n"


def _read(tmp_path, data):
    path = tmp_path/"misleading_description.asm.7"
    path.write_bytes(data)
    result = read_creo_metadata(path)
    assert result["file"] == str(path) and result["source"] == "creo"
    assert result["geometry_verified"] is False and result["size"] == len(data)
    assert result["sha256"] == hashlib.sha256(data).hexdigest() and path.read_bytes() == data
    return result


def test_legacy_drawing_only_reports_backed_model_names(tmp_path):
    data = _ugc(b"DRAWING", _pair(b"DESCRIPTION", b"ignore"), models=b"\x01BRACKET.PRT\0", creo3=True)
    row = _read(tmp_path, data)
    assert row["issues"] == ["legacy_references_only"] and not row["properties"]
    assert row["unit_system"] is None and set(row["evidence"]["sections"]) == {"Dwg_Models"}
    # The legacy drawing has a model table without the Creo 5 text sections.
    data = data.replace(b"BasicText", b"OtherText").replace(b"LargeText", b"ExtraText")
    row = _read(tmp_path, data)
    assert row["status"] == "ok" and row["read_level"] == "saved_references"
    assert row["version"] == "3.0 M030" and row["drawing_models"] == ["BRACKET.PRT"]
    assert row["unit_system"] is None and not row["properties"]
    for bad in (data.replace(b"1835", b"1905", 1), data.replace(b"M030", b"M031"),
                data.replace(b"Dwg_Models", b"Old_Models"), data.replace(b"1835 9", b"1905 9")):
        assert _read(tmp_path, bad)["status"] != "ok"


@pytest.mark.parametrize("kind,unit", [(b"PART", b"Custom"), (b"ASSEMBLY", b"millimeter Newton Second (mmNs)")])
def test_legacy_models_keep_unverified_fields_separate(tmp_path, kind, unit):
    value = "试验支座".encode()
    data = _ugc(kind, _pair(b"DESCRIPTION", value)+_pair(b"MATERIAL", b"A", b"B"), unit=unit, creo3=True)
    row = _read(tmp_path, data)
    assert row["status"] == "ok" and row["read_level"] == "saved_metadata"
    assert row["version"] == "3.0 M030" and row["kind"] == kind.decode().lower()
    assert row["unit_system"] == unit.decode() and row["evidence"]["unit_system"] == data.index(unit)
    assert row["properties"] == {"DESCRIPTION": value.decode()} and not row["drawing_models"]
    assert row["evidence"]["properties"] == {"DESCRIPTION": [data.index(value), data.rindex(value)]}
    expected = ["unverified_custom_units"] if unit == b"Custom" else []
    assert row["issues"] == expected+["unverified_property:MATERIAL"]
    for bad in (data.replace(b"1835", b"1905", 1), data.replace(b"M030", b"M031"),
                data.replace(b"1835 9", b"1905 9", 1), data.replace(b"LargeText", b"ExtraText"),
                data.replace(b"principal_sys_units", b"unrelated_sys_units"),
                _ugc(kind, models=b"\x01A.PRT\0", creo3=True),
                _ugc(kind+b"/MANIKIN_SEGMENT", creo3=True)):
        result = _read(tmp_path, bad)
        assert result["status"] != "ok" and not result["properties"] and not result["drawing_models"]


def test_content_over_filename_and_backed_values(tmp_path):
    text = "套环".encode()
    data = _ugc(props=_pair(b"DESCRIPTION", text, labelled=True)+_pair(b"PARTNO", b"R-009")
                +_pair(b"MATERIAL", b"X")+_pair(b"TREATMENT", b"\xe8"+"磨砂".encode())
                +_pair(b"DESIGNER", b"ignore")+_pair(b"PRO_MP_MASS", b"34.22"))
    row = _read(tmp_path, data)
    assert row["status"] == "ok" and row["read_level"] == "saved_metadata"
    assert row["kind"] == "part" and row["version"] == "5.0.0.0" and row["unit_system"] == "mmNs"
    assert row["properties"] == {"DESCRIPTION": "套环", "PARTNO": "R-009", "MATERIAL": "X", "TREATMENT": "磨砂"}
    assert row["evidence"]["properties"]["DESCRIPTION"] == [data.index(text), data.rindex(text)]
    assert row["evidence"]["unit_system"] == data.index(b"mmNs")
    assert not row["issues"] and not row["drawing_models"]


def test_assembly_without_attributes_retains_only_saved_system(tmp_path):
    row = _read(tmp_path, _ugc(b"ASSEMBLY"))
    assert row["kind"] == "assembly" and row["status"] == "ok"
    assert row["subtype"] is None
    assert not row["properties"] and not row["drawing_models"] and "bbox_mm" not in row


@pytest.mark.parametrize("kind,subtype", [
    ("ASSEMBLY", "MANIKIN_SEGMENT"), ("ASSEMBLY", "MANIKIN"),
    ("PART", "MANIKIN_SEGMENT"), ("PART", "SKEL_MODEL"), ("PART", "SHEETMETAL"),
])
def test_known_document_subtypes_keep_identity_and_verify_text(tmp_path, kind, subtype):
    data = _ugc(f"{kind}/{subtype}".encode(), props=_pair(b"DESCRIPTION", b"example"))
    row = _read(tmp_path, data)
    assert row["status"] == "ok" and row["read_level"] == "saved_metadata"
    assert (row["kind"], row["subtype"]) == (kind.lower(), subtype)
    assert row["properties"] == {"DESCRIPTION": "example"}
    damaged = _read(tmp_path, data.replace(b"#BasicText\n", b"#WrongText\n"))
    assert damaged["status"] == "invalid" and not damaged["properties"]


@pytest.mark.parametrize("tag", [
    b"PART/OTHER", b"ASSEMBLY/SKEL_MODEL", b"PART/MANIKIN", b"ASSEMBLY/SHEETMETAL",
    b"DRAWING/MANIKIN_SEGMENT", b"PART/SKEL_MODEL/OTHER", b"PART/SHEETMETAL_EXTRA",
])
def test_unverified_subtype_combinations_are_not_normalized(tmp_path, tag):
    row = _read(tmp_path, _ugc(tag, props=_pair(b"PARTNO", b"X")))
    assert row["status"] == "unsupported" and row["issues"] == ["unsupported_ugc_header"]
    assert row["kind"] is row["subtype"] is None and not row["properties"]


@pytest.mark.parametrize("section,terminator", [
    (b"UD~DHI_ADAM~HTY", b"\xf2"), (b"UD~DHI_ADAM~HNM", b"\xf2"),
    (b"UD~DHI_ADAM~X3D", b"\xf2"), (b"UD~MECHANICA~PART_TIMESTAMP_WSTR", b"\xf1"),
])
def test_adjacent_manikin_userdata_is_skipped_and_checked(tmp_path, section, terminator):
    block = section, b"\xe0\x00"+_pair(b"MATERIAL", b"untrusted")+terminator
    raw = _ugc(b"ASSEMBLY/MANIKIN", _pair(b"DESCRIPTION", b"label"), adjacent=block)
    assert _read(tmp_path, raw)["properties"] == {"DESCRIPTION": "label"}
    for bad in (raw.replace(b"1422 9", b"1905 9"), raw.replace(b"1422 9", b"1422 8"),
                raw.replace(section, b"?"*len(section)), raw.replace(terminator+b"#LargeText", b"!#LargeText"),
                _ugc(b"PART", adjacent=block)):
        row = _read(tmp_path, bad)
        assert row["status"] == "invalid" and not row["properties"]


def test_drawing_keeps_declared_names_without_resolving_paths(tmp_path):
    row = _read(tmp_path, _ugc(b"DRAWING", models=b"\x02F1.ASM\0"+ "试件.PRT".encode()+b"\0"))
    assert row["kind"] == "drawing" and row["drawing_models"] == ["F1.ASM", "试件.PRT"]


@pytest.mark.parametrize("bad,issue", [
    (_pair(b"PARTNO", b"new", b"old"), "unverified_property:PARTNO"),
    (_pair(b"PARTNO", b"new")+_pair(b"PARTNO", b"new"), "duplicate_property:PARTNO"),
    (_pair(b"PARTNO", b"\xff"), "invalid_text:PARTNO"),
    (_pair(b"PARTNO", b"a\nb"), "invalid_text:PARTNO"),
    (_pair(b"PARTNO", b"X")[:-4], "unverified_property:PARTNO"),
])
def test_uncertain_property_is_omitted_but_other_fields_remain(tmp_path, bad, issue):
    row = _read(tmp_path, _ugc(props=_pair(b"QTY", b"3")+bad))
    assert row["properties"] == {"QTY": "3"} and row["issues"] == [issue]


@pytest.mark.parametrize("data,status", [
    (b"garbage"+_pair(b"DESCRIPTION", b"decoy"), "unsupported"),
    (_ugc().replace(b"1905", b"2005", 1), "unsupported"),
    (_ugc().replace(b"TM  5.0", b"TM  8.0"), "unsupported"),
    (_ugc()[:-5], "invalid"),
    (_ugc().replace(b"#BasicText\n", b"#WrongText\n"), "invalid"),
    (_ugc().replace(b"Sld_BasicText", b"Bad_BasicText"), "unsupported"),
    (_ugc().replace(b"NEXT_TOC_ENTRY ", b"NEXT_TOC_ENTRY f"), "invalid"),
    (_ugc().replace(b"principal_sys_units", b"unrelated_sys_units"), "unsupported"),
    (_ugc(duplicate_section=True), "invalid"),
    (_ugc(b"DRAWING"), "invalid"),
    (_ugc(b"DRAWING", models=b"\x02One.PRT\0"), "invalid"),
    (_ugc(b"DRAWING", models=b"\x01../bad.PRT\0"), "unsupported"),
])
def test_unknown_or_corrupt_content_is_not_admitted(tmp_path, data, status):
    row = _read(tmp_path, data)
    assert row["status"] == status
    assert row["read_level"] is None and row["issues"] and not row["evidence"]
    assert not row["drawing_models"] and not row["properties"]


def test_io_errors_and_oversize(tmp_path, monkeypatch):
    path = tmp_path/"absent.prt"
    assert read_creo_metadata(str(path))["status"] == "error"
    path.write_bytes(b"12345")
    monkeypatch.setattr(creo_metadata, "_LIMIT", 4)
    row = read_creo_metadata(path)
    assert row["status"] == "unsupported" and row["issues"] == ["file_too_large"]
    assert row["sha256"] is None and row["read_level"] is None


def test_compare_creo_drawing_iterations(tmp_path):
    from cadmcp.learn.creo_history import audit_directory

    def draw(name, *refs):
        table = bytes([len(refs)]) + b"".join(ref + b"\0" for ref in refs)
        (tmp_path / name).write_bytes(_ugc(b"DRAWING", models=table))

    draw("frame.drw.2", b"A.PRT")
    draw("FRAME.DRW.10", b"A.ASM")
    draw("pair.drw.1", b"A.PRT", b"B.ASM")
    draw("pair.drw.2", b"b.asm", b"a.prt")
    draw("multi.drw.1", b"A.PRT")
    draw("multi.drw.2", b"A.PRT", b"A.PRT")
    draw("gap.drw.1", b"A.PRT")
    draw("gap.drw.3", b"A.PRT")
    draw("amb.drw.1", b"A.PRT")
    draw("amb.drw.01", b"A.PRT")
    draw("unknown.drw", b"A.PRT")
    draw("unknown.drw.1", b"A.PRT")
    draw("broken.drw.1", b"A.PRT")
    (tmp_path / "broken.drw.2").write_bytes(b"invalid")
    for file in ("a.prt.1", "a.prt.2", "b.asm.3"):
        (tmp_path / file).touch()
    other = tmp_path / "other"
    other.mkdir()
    (other / "a.asm.1").touch()
    result = audit_directory(tmp_path)
    assert not result["native_verified"] and not result["production_release"]
    assert result["counts"]["unusable"] == 1
    rows = {r["drawing"]: r for r in result["reports"]}
    frame = rows["frame.drw"]
    assert frame["status"] == "changed" and frame["missing_ranges"] == [[3, 9]]
    assert frame["latest_observed"] == "FRAME.DRW.10"
    assert frame["versions"][-1]["links"][0]["status"] == "missing_local"
    assert frame["versions"][0]["model_table"]
    assert rows["multi.drw"]["status"] == "changed"
    pair = rows["pair.drw"]
    assert pair["status"] == "same_observed_references"
    assert [x["status"] for x in pair["versions"][0]["links"]] == ["multiple_local", "name_only"]
    assert rows["gap.drw"]["status"] == "inconclusive"
    for key in ("amb.drw", "unknown.drw", "broken.drw"):
        assert rows[key]["status"] == "inconclusive" and rows[key]["latest_observed"] is None


def test_creo_history_rejects_changes(tmp_path, monkeypatch):
    from cadmcp.learn import creo_history

    with pytest.raises(ValueError, match="未找到"):
        creo_history.audit_directory(tmp_path)
    original = creo_history.read_creo_metadata

    def changed(path):
        row = original(path)
        (tmp_path / "other.prt.1").touch()
        return row

    (tmp_path / "test.drw.1").write_bytes(b"bad")
    monkeypatch.setattr(creo_history, "read_creo_metadata", changed)
    with pytest.raises(ValueError, match="变化"):
        creo_history.audit_directory(tmp_path)


def test_creo_history_external_models_are_candidates(tmp_path):
    from cadmcp.learn.creo_history import audit_directory

    directory = tmp_path / "3D"
    directory.mkdir()
    refs = b"\x06a.prt\0b.prt\0c.asm\0d.prt\0e<generic>.prt\0f.prt\0"
    (tmp_path / "old.drw.5").write_bytes(_ugc(b"DRAWING", models=refs))
    for name in ("a.prt.2", "a.prt.11", "b.prt.1", "b.prt.01", "c.asm.1", "generic.prt.1"):
        (directory / name).write_bytes(_ugc())
    (tmp_path / "f.prt.1").touch()
    result = audit_directory(tmp_path, directory)
    rows = {r["reference"]: r for r in result["external"]["references"]}
    assert result["external"]["counts"] == dict(candidate=1, ambiguous_iteration=1, unusable=1,
                                                  not_found=1, instance_review=1)
    assert rows["a.prt"]["observed_file"] == "a.prt.11"
    assert not any(r["binding_verified"] for r in rows.values())
    assert "f.prt" not in rows and not rows["e<generic>.prt"]["files"]


def _family_table():
    return (b"\xe0\x00Sld_FamilyInfo\x00\xe0\x00instances\x00\xf8\x02\xf7\r\xfb\xe3"
            b"\xe0\x00user_visible_name\x00\xe3\xf7\x05\x02SHORT\x00" + b"\xe1"*5
            + b"\xe0\nptc_common_name\x00\x00\xe0\x00drv_tbl_ptr\x00\xe3\xf7\x03\x1f\xe3\x02BASE\x00"
            + b"\xe1"*5 + b"\xf7\x0c\x02\xe3\xe3\x02LONG\x00" + b"\xe1"*5
            + b"\xf7\x0flong.prt\x00\xe3\x1f\xe3\x02BASE\x00" + b"\xe1"*5 + b"\xf7\x0c\x02\xf2")


@pytest.mark.parametrize("case", ["match", "missing", "wrong_generic", "duplicate", "count",
                                  "multiple_files", "unrelated", "label", "legacy", "wrong_type"])
def test_creo_family_history(tmp_path, case):
    from cadmcp.learn.creo_history import audit_directory

    folder = tmp_path / "models"
    folder.mkdir()
    instance = b"MISSING" if case == "missing" else b"LONG"
    (tmp_path / "sheet.drw.1").write_bytes(_ugc(b"DRAWING", models=b"\x01"+instance+b"<BASE>.PRT\0"))
    table = _family_table()
    if case == "wrong_generic":
        table = table.replace(b"BASE", b"OTHER")
    if case == "duplicate":
        table = table.replace(b"SHORT", b"LONG")
    if case == "count":
        table = table.replace(b"\xf8\x02", b"\xf8\x03")
    if case == "label":
        table = table.replace(b"long.prt", b"wrong.prt")
    data = _ugc(b"ASSEMBLY" if case == "wrong_type" else b"PART", creo3=case == "legacy",
                props=table if case == "unrelated" else b"", family=None if case == "unrelated" else table)
    (folder / "base.prt.1").write_bytes(data)
    if case == "multiple_files":
        (folder / "base.prt.2").write_bytes(data)
    result = audit_directory(tmp_path, folder)
    row, = result["external"]["references"]
    assert not row["binding_verified"] and "properties" not in row
    if case == "match":
        assert row["status"] == "saved_instance_candidate" and row["instance_count"] == 2
        for field, value in (("instance", b"LONG"), ("generic", b"BASE")):
            start, end = row["offsets"][field]
            assert data[start:end] == value
            assert row["section"][0] <= start < end <= row["section"][1]
    else:
        assert row["status"] == "instance_review" and row["reason"]
