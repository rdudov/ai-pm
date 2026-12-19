"""Fixture workspaces are not required reports; genuine recursive evidence is."""

from datetime import datetime, timezone
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import product_memory as memory
import startup_context as startup


BOUNDARY = "2026-10-26T12:04:54.435431+00:00"
STAMP = datetime.fromisoformat(BOUNDARY).timestamp()


@pytest.fixture
def sources(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    content = tmp_path / "content"
    content.mkdir()
    config = tmp_path / "threads.json"
    config.write_text(json.dumps({"tasks_repo": str(repo)}))
    monkeypatch.setattr(memory, "ROOT", content)
    monkeypatch.setattr(memory, "CONFIG", config)
    return repo / "tasks"


def record(tasks, relative, body=b"genuine evidence", stamp=STAMP + 1):
    path = tasks / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    os.utime(path, (stamp, stamp))
    return path


def test_task_records_keep_real_nested_and_unknown_directories(sources):
    expected = set()
    for name in memory.TASK_RECORD_NAMES:
        for parent in ("", "evidence/real", "evidence/unclassified",
                       "test-runtime-notes", "evidence/test-runtime.txt"):
            expected.add(record(sources, f"101-real/{parent}/{name}"))
        for parent in ("test-runtime/case", "evidence/test-runtime/case", ".runner"):
            record(sources, f"101-real/{parent}/{name}", body=b"\xfffixture")
    record(sources, "102-other/findings.md")
    record(sources, "101-real/evidence/unknown.bin")
    assert set(memory.task_records(101)) == expected


def pytest_case(tasks, workspace, *, relative_link=False):
    base = tasks / workspace
    case = base / "test_archive20"
    case.mkdir(parents=True)
    target = case.name if relative_link else case
    (base / "test_archive2current").symlink_to(target, target_is_directory=True)
    return str(case.relative_to(tasks))


def test_task_records_require_a_direct_pytest_tmp_path_link(sources):
    case = pytest_case(sources, "101-real/evidence/arbitrary-workspace", relative_link=True)
    record(sources, f"{case}/findings.md", b"\xfffixture")
    base = Path(case).parent
    expected = {
        record(sources, f"101-real/evidence/pytest-manual/findings.md"),
        record(sources, f"{base}/manifest.json"),
        record(sources, f"{base}/test_archive21/findings.md"),
        record(sources, f"{base}/test_unknown0/verification.md"),
        record(sources, f"{base}/test_dangling0/task.md"),
        record(sources, f"{base}/test_foreign0/plan.md"),
    }
    (sources / base / "test_unknowncurrent").mkdir()
    (sources / base / "test_danglingcurrent").symlink_to("test_dangling1")
    foreign = record(sources, "102-other/test_foreign0/findings.md")
    (sources / base / "test_foreigncurrent").symlink_to(foreign.parent)
    (sources / base / "test_chaincurrent").symlink_to("test_chain0")
    (sources / base / "test_chain0").symlink_to("test_foreign0")
    expected.add(record(sources, f"{base}/test_chain1/progress.json"))
    assert set(memory.task_records(101)) == expected


def attest(sources, task, reports, *, destination=None):
    task_root = sources / task
    records = {}
    for path in reports:
        info = path.stat()
        records[path.relative_to(task_root).as_posix()] = {
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "st_dev": info.st_dev, "st_ino": info.st_ino, "st_size": info.st_size,
            "st_mtime_ns": info.st_mtime_ns, "st_ctime_ns": info.st_ctime_ns,
        }
    document = {"schema_version": 1, "task": task, "records": records}
    path = (destination or task_root) / "product-owner/task-record-provenance.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))
    config = json.loads(memory.CONFIG.read_text())
    config["task_record_provenance"] = {
        "task": task, "bytes": path.stat().st_size,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    memory.CONFIG.write_text(json.dumps(config))
    return path


def publish_at_boundary(plan):
    memory.publish_plan({**plan, "read_through": "2026-10-25T00:00:00+00:00"})
    memory.publish_plan({"read_through": BOUNDARY}, expect_revision=1)
    return memory.current_plan()


@pytest.mark.parametrize("approved", [True, False])
def test_real_parametrized_tmp_paths_use_explicit_proof_in_both_consumers(sources, approved):
    task = sources / "101-real"
    task.mkdir(parents=True)
    suite = task / "test_fixture_suite.py"
    suite.write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('case', range(4))\n"
        "def test_fixture_generation_in_a_workspace(tmp_path, case):\n"
        "    (tmp_path / 'findings.md').write_bytes(bytes([255, case]))\n"
        "@pytest.mark.parametrize('case', range(2))\n"
        "def test_capture_report_in_isolation(tmp_path, case):\n"
        "    (tmp_path / 'verification.md').write_bytes(bytes([255, case]))\n",
        encoding="utf-8",
    )
    workspace = task / "arbitrary-workspace"
    subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "--basetemp", str(workspace), str(suite)],
        cwd=task, check=True, env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
    )
    cases = sorted(p for p in workspace.iterdir() if not p.is_symlink())
    assert len(cases) == 6
    assert len(list(workspace.glob("*current"))) == 2
    reports = [p for case in cases for p in case.iterdir()]
    for path in reports:
        os.utime(path, (STAMP + 1, STAMP + 1))
    if approved:
        attest(sources, task.name, reports)

    genuine = record(sources, "102-real/evidence/nested/findings.md")
    linked_plan = {
        "accepted_at": BOUNDARY, "read_through": BOUNDARY,
        "now": ["previous result"],
        "outcome_links": [{"now": 1, "next": [], "tasks": [101, 102]}],
    }
    if approved:
        assert [row["source"] for row in startup.post_cursor(linked_plan)] == [str(genuine)]
    else:
        legacy_targets = {path.resolve() for path in workspace.glob("*current")}
        expected = [path for path in reports if path.parent not in legacy_targets]
        assert len(expected) == 4
        assert set(memory.task_records(101)) == set(expected)
        with pytest.raises(startup.InputLimitError, match=str(min(expected))):
            startup.post_cursor(linked_plan)
    plan = publish_at_boundary(linked_plan)
    assert plan["unread_tasks"] == ([102] if approved else [101, 102])
    assert plan["read_through"] == BOUNDARY


@pytest.mark.parametrize("fault", [
    "different-bytes", "same-bytes-new-inode", "edited-in-place", "symlink",
    "new-neighbor", "missing", "wrong-task", "bad-digest", "invalid-format",
    "bad-record-hash", "nested-proof",
])
def test_unconfirmed_files_keep_their_read_and_retention_obligations(sources, fault):
    task = "101-real"
    original = record(sources, f"{task}/evidence/manual-workspace/test_capture0/findings.md",
                      b"fixture")
    proof = attest(sources, task, [original],
                   destination=original.parent if fault == "nested-proof" else None)
    expected = original
    if fault == "different-bytes":
        replacement = record(sources, f"{task}/replacement", b"\xffeport!")
        replacement.replace(original)
    elif fault == "same-bytes-new-inode":
        replacement = record(sources, f"{task}/replacement", b"fixture")
        replacement.replace(original)
    elif fault == "edited-in-place":
        record(sources, str(original.relative_to(sources)), b"report!")
    elif fault == "symlink":
        replacement = record(sources, f"{task}/replacement", b"report!")
        original.unlink()
        original.symlink_to(replacement)
    elif fault == "new-neighbor":
        expected = record(sources, str(original.parent.relative_to(sources) / "verification.md"))
    elif fault == "missing":
        proof.unlink()
    elif fault == "wrong-task":
        moved = sources / "101-moved"
        (sources / task).rename(moved)
        expected = moved / original.relative_to(sources / task)
        config = json.loads(memory.CONFIG.read_text())
        config["task_record_provenance"]["task"] = moved.name
        memory.CONFIG.write_text(json.dumps(config))
    elif fault == "bad-digest":
        proof.write_bytes(proof.read_bytes().replace(b"schema_version", b"schema-versioN"))
    elif fault in {"invalid-format", "bad-record-hash"}:
        document = json.loads(proof.read_text())
        if fault == "invalid-format":
            document["records"] = []
        else:
            row, = document["records"].values()
            row["sha256"] = "0" * 64
        proof.write_text(json.dumps(document))
        config = json.loads(memory.CONFIG.read_text())
        config["task_record_provenance"]["sha256"] = hashlib.sha256(proof.read_bytes()).hexdigest()
        config["task_record_provenance"]["bytes"] = proof.stat().st_size
        memory.CONFIG.write_text(json.dumps(config))
    plan = {
        "accepted_at": BOUNDARY, "read_through": BOUNDARY, "now": ["result"],
        "outcome_links": [{"now": 1, "next": [], "tasks": [101]}],
    }
    assert list(memory.task_records(101)) == [expected]
    if fault == "different-bytes":
        with pytest.raises(startup.InputLimitError, match=str(expected)):
            startup.post_cursor(plan)
    else:
        assert [row["source"] for row in startup.post_cursor(plan)] == [str(expected)]
    assert publish_at_boundary(plan)["unread_tasks"] == [101]


@pytest.mark.parametrize("condition", ["ordinary-parent", "ordinary-child", "gap",
                                       "collision", "dangling", "foreign", "chain", "full-private"])
def test_unconfirmed_earlier_instance_stays_required(sources, condition):
    workspace = sources / "101-real/evidence/pytest-manual"
    workspace.mkdir(parents=True, mode=0o700)
    if condition == "ordinary-parent":
        workspace.chmod(0o755)
    earlier = record(sources, "101-real/evidence/pytest-manual/test_capture0/findings.md")
    earlier.parent.chmod(0o755 if condition == "ordinary-child" else 0o700)
    target_number = {"gap": 2, "collision": 11}.get(condition, 1)
    for index in range(1, target_number + 1):
        if condition != "gap" or index != 1:
            (workspace / f"test_capture{index}").mkdir(mode=0o700)
    target = workspace / f"test_capture{target_number}"
    if condition == "collision":
        (workspace / "test_capture1current").symlink_to("test_capture10")
    elif condition == "dangling":
        target = workspace / "test_capture2"
    elif condition == "foreign":
        target = record(sources, "102-real/test_capture1/findings.md").parent
    elif condition == "chain":
        target = workspace / "test_capture2"
        target.symlink_to("test_capture1")
    (workspace / "test_capturecurrent").symlink_to(target)
    assert list(memory.task_records(101)) == [earlier]


@pytest.mark.parametrize("workspace", ["test-runtime", "evidence/test-runtime",
                                      "evidence/with arbitrary name"])
@pytest.mark.parametrize("task_scope", ["outcome_links", "unread_tasks"])
def test_post_cursor_excludes_non_utf8_fixtures_and_preserves_source_identity(
        sources, workspace, task_scope):
    fixture_parent = (pytest_case(sources, f"101-real/{workspace}")
                      if workspace == "evidence/with arbitrary name"
                      else f"101-real/{workspace}/case")
    for name in memory.TASK_RECORD_NAMES:
        record(sources, f"{fixture_parent}/{name}", b"\xfffixture")
    expected = [record(sources, f"101-real/{name}", "текст отчёта".encode())
                for name in ("task.md", "evidence/nested/findings.md",
                             "deliverables/manifest.json", "evidence/unclassified/status.json")]
    record(sources, "101-real/old/verification.md", stamp=STAMP)
    record(sources, "101-real/future/progress.json", stamp=STAMP + 3)
    plan = {"accepted_at": BOUNDARY, "read_through": BOUNDARY, task_scope:
            [101] if task_scope == "unread_tasks" else [{"tasks": [101]}]}
    before = copy.deepcopy(plan)
    ceiling = datetime.fromtimestamp(STAMP + 2, timezone.utc)
    records = startup.post_cursor(plan, frozen_at=ceiling)
    assert plan == before
    assert {r["source"] for r in records} == {str(p) for p in expected}
    for row in records:
        raw = Path(row["source"]).read_bytes()
        assert row["sha256"] == startup.digest_text(raw.decode())
        assert row["bytes"] == len(raw)
        assert row["chars"] == len(raw.decode())
        assert row["manifested"] is True
    assert startup.MAX_PACKET_CHARS == 480_000
    assert startup.MAX_PROMPT_CHARS == 600_000


@pytest.mark.parametrize("relative", ["findings.md", "evidence/nested/findings.md",
                                     "evidence/pytest-suite/test_unconfirmed0/findings.md",
                                     "evidence/unclassified/manifest.json"])
def test_post_cursor_still_refuses_non_utf8_required_report(sources, relative):
    required = record(sources, f"101-real/{relative}", b"\xfffixture")
    record(sources, "101-real/test-runtime/case/findings.md", b"\xfffixture")
    plan = {"accepted_at": BOUNDARY, "read_through": BOUNDARY, "unread_tasks": [101]}
    with pytest.raises(startup.InputLimitError) as error:
        startup.post_cursor(plan)
    assert str(required) in str(error.value)
    assert "не прочитан обязательный источник" in str(error.value)
    assert plan["read_through"] == BOUNDARY


@pytest.mark.parametrize("workspace", ["test-runtime", "pytest-suite"])
def test_plan_retention_uses_only_real_unread_records(sources, workspace):
    record(sources, "101-real/findings.md", stamp=STAMP - 1)
    fixture_parent = (pytest_case(sources, f"101-real/evidence/{workspace}")
                      if workspace == "pytest-suite" else "101-real/evidence/test-runtime/case")
    record(sources, f"{fixture_parent}/findings.md", b"\xfffixture")
    fresh = record(sources, "102-real/evidence/nested/findings.md")
    record(sources, "102-real/test-runtime/case/findings.md", b"\xfffixture")
    memory.publish_plan({"read_through": "2026-10-25T00:00:00+00:00",
                         "now": ["previous result"], "outcome_links": [
                             {"now": 1, "next": [], "tasks": [101, 102]}]})
    memory.publish_plan({"read_through": BOUNDARY}, expect_revision=1)
    plan = memory.current_plan()
    assert plan["unread_tasks"] == [102]
    assert plan["read_through"] == BOUNDARY
    assert [row["source"] for row in startup.post_cursor(plan)] == [str(fresh)]
