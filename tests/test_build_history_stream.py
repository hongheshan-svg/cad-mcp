"""Bound work on mixed CAD journals without changing the physical retry IDs."""
import json
from types import SimpleNamespace

import pytest

from cadmcp.gateway import build_history
from cadmcp.gateway.build_retries import review_build_retries
from test_build_history import journal as journal


def test_trailing_cad_events_do_not_advertise_an_empty_page(svc, journal):
    session, failed, trial, executed = journal
    session.log("export", {}, {"nested": {"op": "checked_build_failed"}})
    session.log("read_model", {"file": "private/source"})
    page = build_history.build_history(svc, session.id, limit=3)
    assert [row["record"] for row in page["records"]] == [failed, trial, executed]
    assert page["next_after_record"] is None


def test_retry_review_decodes_each_batch_once_and_skips_unrelated_payloads(svc, journal, monkeypatch):
    session, failed, trial, executed = journal
    session.log("capture_assembly", {}, {"private": "x" * (2 << 20)})
    decoded = []

    def observe(line):
        event = json.loads(line)
        decoded.append(event["op"])
        return event

    monkeypatch.setattr(build_history, "json", SimpleNamespace(loads=observe))
    for selection in (None, failed):
        decoded.clear()
        report = review_build_retries(svc, session.id, selection)
        assert report["failure_records"] == [failed]
        assert [r["record"] for r in report["retries"]] == [trial, executed]
        assert decoded == ["checked_build_failed", "checked_rehearsal", "checked_build"]


def test_record_lookup_skips_large_rows_in_chunks_and_stops_at_selected_line(svc, journal, monkeypatch):
    session, failed, _, _ = journal
    path = session.root / "changeset.jsonl"
    first = path.read_bytes().splitlines(keepends=True)[failed-1]
    session.log("capture_assembly", {}, {"private": "x" * (2 << 20)})
    number = len(session.history())+1
    with path.open("ab") as writer:
        writer.write(first)
        end = writer.tell()
        writer.write(b"unrelated invalid tail\n")
    original = type(path).open

    class Reader:
        def __enter__(self):
            self.source = original(path, "rb")
            return self

        def __exit__(self, *args):
            self.source.close()

        def __iter__(self):
            pytest.fail("unbounded line iteration can load a skipped CAD payload")

        def readline(self, size=-1):
            line = self.source.readline(size)
            assert len(line) <= 65536 and self.source.tell() <= end
            return line

    monkeypatch.setattr(type(path), "open", lambda p, *a, **kw: Reader() if p == path else original(p, *a, **kw))
    row, = build_history.build_history(svc, session.id, record=number)["records"]
    assert row["record"] == number and row["failed_step"] == 1


def test_nonstandard_header_uses_json_fallback_and_later_failures_stay_selectable(svc, journal):
    session, failed, trial, executed = journal
    path = session.root / "changeset.jsonl"
    rows = path.read_bytes().splitlines()
    with path.open("ab") as writer:
        for i in (failed, executed):
            writer.write(json.dumps(json.loads(rows[i-1]), sort_keys=True).encode()+b"\n")
    old = review_build_retries(svc, session.id, failed)
    latest = review_build_retries(svc, session.id)
    assert old["failure_records"] == latest["failure_records"] == [failed, executed+1]
    assert [r["record"] for r in old["retries"]] == [trial, executed, executed+1, executed+2]
    assert [r["record"] for r in latest["retries"]] == [executed+2]
    assert latest["status"] == "checks_verified"


def test_earlier_comparison_stays_stopped_while_collecting_remaining_failure_ids(svc, journal):
    session, failed, trial, executed = journal
    rows = session.history()
    failure, success = rows[failed-1], rows[executed-1]
    for outcome in ("restore_unconfirmed", "rolled_back"):
        failure["result"]["report"]["outcome"] = outcome
        for event in (failure, success):
            session.log(event["op"], event["args"], event["result"])
    old = review_build_retries(svc, session.id, failed)
    assert old["status"] == "restore_unconfirmed" and old["stopped_at_record"] == executed+1
    assert old["failure_records"] == [failed, executed+1, executed+3]
    assert [r["record"] for r in old["retries"]] == [trial, executed]
    latest = review_build_retries(svc, session.id)
    assert latest["failure_record"] == executed+3 and latest["status"] == "checks_verified"
