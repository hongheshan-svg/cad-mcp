"""CI 分片不能漏跑或重复跑测试文件。"""
import re
from pathlib import Path

from scripts import ci_shard

ROOT = Path(__file__).resolve().parents[1]


def test_every_file_runs_exactly_once():
    files = ci_shard.test_files()
    assert "tests/test_ci_shard.py" in files
    for total in (1, 2, 3, 5):
        for seconds in ({}, {files[0]: 100.0, "tests/test_deleted.py": 9.0}):
            shards = ci_shard.split(files, seconds, total)
            assert len(shards) == total and all(shards)
            assert sorted(f for shard in shards for f in shard) == files


def test_workflow_lists_every_shard():
    text = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    found = re.findall(r'os: ([\w-]+), shard: "(\d+)/(\d+)"', text)
    assert {os for os, _, _ in found} == {"ubuntu-latest", "windows-latest", "macos-latest"}
    for system in {os for os, _, _ in found}:
        rows = [(int(i), int(n)) for os, i, n in found if os == system]
        assert sorted(rows) == [(k, len(rows)) for k in range(1, len(rows) + 1)]


def test_record_groups_cases_by_file(tmp_path):
    report = tmp_path / "r.xml"
    report.write_text('<testsuites><testsuite><testcase classname="tests.test_ci_shard" time="1.25"/>'
                      '<testcase classname="tests.test_ci_shard.TestX" time="2"/></testsuite></testsuites>', encoding="utf-8")
    assert ci_shard.record(report) == {"tests/test_ci_shard.py": 3.2}
