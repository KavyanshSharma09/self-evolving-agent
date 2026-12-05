"""Tests for the local, read-only worker run observer."""

import json
import pathlib
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

import observer_server


def _create_run(root, run_id, status="completed", *, finished_at="2026-01-01T00:00:00+00:00"):
    run_dir = root / run_id
    baseline = run_dir / "baseline"
    worker = run_dir / "worker"
    baseline.mkdir(parents=True)
    worker.mkdir()
    (baseline / "modified.txt").write_bytes(b"old line\n")
    (worker / "modified.txt").write_bytes(b"new line\n")
    (baseline / "deleted.txt").write_bytes(b"removed\n")
    (worker / "added.txt").write_bytes(b"created\n")
    (baseline / "binary.bin").write_bytes(b"\xffold")
    (worker / "binary.bin").write_bytes(b"\xffnew")
    (run_dir / "run.json").write_text(json.dumps({
        "run_id": run_id,
        "status": status,
        "created_at": "2026-01-01T00:00:00+00:00",
        "started_at": "2026-01-01T00:01:00+00:00",
        "finished_at": finished_at,
        "exit_code": 0 if status == "completed" else 1,
        "error": None if status == "completed" else "worker_failed",
    }), encoding="utf-8")
    (run_dir / "events.jsonl").write_text("\n".join([
        json.dumps({
            "run_id": run_id,
            "sequence": 1,
            "timestamp": "2026-01-01T00:01:01+00:00",
            "type": "run_started",
            "summary": "Worker started.",
        }),
        json.dumps({
            "run_id": run_id,
            "sequence": 2,
            "timestamp": "2026-01-01T00:01:02+00:00",
            "type": "progress",
            "summary": "<img src=x onerror=alert(1)>",
        }),
        json.dumps({
            "run_id": run_id,
            "sequence": 3,
            "timestamp": "2026-01-01T00:01:03+00:00",
            "type": "progress",
            "summary": "API_KEY=example-not-a-real-key",
        }),
    ]) + "\n", encoding="utf-8")
    (run_dir / "changes.patch").write_text(
        "--- baseline/modified.txt\n+++ worker/modified.txt\n",
        encoding="utf-8",
    )
    return run_dir


@pytest.fixture
def observer(tmp_path):
    server = observer_server.create_server(tmp_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base_url
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _get_json(url):
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.status, json.loads(response.read().decode("utf-8"))


def test_runs_list_only_finished_records_and_detail_preserves_event_order(tmp_path, observer):
    _create_run(tmp_path, "finished-a", "completed", finished_at="2026-01-01T00:00:00+00:00")
    _create_run(tmp_path, "failed-b", "failed", finished_at="2026-01-02T00:00:00+00:00")
    _create_run(tmp_path, "active-c", "running", finished_at=None)
    (tmp_path / "invalid-id!").mkdir()

    status, data = _get_json(f"{observer}/api/runs")
    assert status == 200
    assert [run["run_id"] for run in data["runs"]] == ["failed-b", "finished-a"]
    assert all(run["status"] in {"completed", "failed"} for run in data["runs"])

    status, detail = _get_json(f"{observer}/api/runs/finished-a")
    assert status == 200
    assert detail["run"]["run_id"] == "finished-a"
    assert [event["sequence"] for event in detail["events"]] == [1, 2, 3]
    assert detail["events"][1]["summary"] == "<img src=x onerror=alert(1)>"
    assert detail["events"][2]["summary"] == "[REDACTED]"
    assert "<img" not in pathlib.Path("observer/app.js").read_text(encoding="utf-8")
    assert "innerHTML" not in pathlib.Path("observer/app.js").read_text(encoding="utf-8")
    assert "textContent" in pathlib.Path("observer/app.js").read_text(encoding="utf-8")


def test_malformed_event_records_are_ignored_without_breaking_later_events(tmp_path, observer):
    run_dir = _create_run(tmp_path, "malformed-run")
    valid_event = {
        "run_id": "malformed-run",
        "sequence": 2,
        "timestamp": "2026-01-01T00:01:02+00:00",
        "type": "progress",
        "summary": "Later valid event.",
    }
    (run_dir / "events.jsonl").write_text("\n".join([
        json.dumps({"run_id": "malformed-run", "sequence": 1, "type": [], "summary": "bad"}),
        json.dumps(valid_event),
    ]) + "\n", encoding="utf-8")

    _, detail = _get_json(f"{observer}/api/runs/malformed-run")

    assert [event["sequence"] for event in detail["events"]] == [2]


def test_observer_exposes_only_sanitized_runtime_candidate_metadata(tmp_path, observer):
    run_dir = _create_run(tmp_path, "runtime-review")
    record_path = run_dir / "run.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["worker_runtime"] = {
        "active_sha256": "a" * 64,
        "parent_sha256": "a" * 64,
        "candidate_sha256": "b" * 64,
        "candidate_status": "pending_review",
        "tests_passed": True,
        "reason": "API_KEY=example-not-a-real-key",
        "benchmark": {
            "profile": "worker-runtime-contract-v1",
            "suite_sha256": "c" * 64,
            "status": "passed",
            "baseline": {"runtime_sha256": "a" * 64, "score": 0.9},
            "candidate": {"runtime_sha256": "b" * 64, "score": 1.0},
            "score_delta": 0.1,
            "untrusted": "must not be exposed",
        },
        "untrusted": {"secret": "must not be exposed"},
    }
    record_path.write_text(json.dumps(record), encoding="utf-8")

    _, detail = _get_json(f"{observer}/api/runs/runtime-review")

    assert detail["run"]["worker_runtime"] == {
        "active_sha256": "a" * 64,
        "parent_sha256": "a" * 64,
        "candidate_sha256": "b" * 64,
        "candidate_status": "pending_review",
        "tests_passed": True,
        "reason": "[REDACTED]",
        "benchmark": {
            "profile": "worker-runtime-contract-v1",
            "status": "passed",
            "suite_sha256": "c" * 64,
            "baseline": {"runtime_sha256": "a" * 64, "score": 0.9},
            "candidate": {"runtime_sha256": "b" * 64, "score": 1.0},
            "score_delta": 0.1,
        },
    }


def test_observer_sanitizes_plan_validation_retry_and_workspace_sync(tmp_path, observer):
    run_dir = _create_run(tmp_path, "planned-review")
    record_path = run_dir / "run.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["validation"] = {
        "status": "passed",
        "tests_passed": True,
        "checks": [{
            "id": "focused-test",
            "status": "passed",
            "detail": "API_KEY=example-not-a-real-key",
        }],
        "untrusted": "not exposed",
    }
    record["retry"] = {
        "attempted": True,
        "first_run_id": "first-run",
        "outcome": "passed",
        "untrusted": "not exposed",
    }
    record["workspace_sync"] = {
        "status": "applied",
        "paths": ["workspace/output.txt", "../../outside.txt"],
    }
    record_path.write_text(json.dumps(record), encoding="utf-8")
    plan_event = {
        "run_id": "planned-review",
        "sequence": 4,
        "timestamp": "2026-01-01T00:01:04+00:00",
        "type": "task_plan",
        "summary": "Plan accepted.",
        "plan": {
            "goal": "Avoid token=example-secret",
            "steps": [{"id": "inspect", "description": "Inspect the requested inputs."}],
            "acceptance_checks": [{
                "id": "focused-test",
                "description": "Run the focused test.",
                "input": {},
                "expected": True,
                "test_paths": ["tests/test_example.py"],
            }],
        },
    }
    with (run_dir / "events.jsonl").open("a", encoding="utf-8") as event_file:
        event_file.write(json.dumps(plan_event) + "\n")

    _, detail = _get_json(f"{observer}/api/runs/planned-review")

    assert detail["events"][-1]["plan"]["goal"] == "Avoid [REDACTED]"
    assert detail["run"]["validation"]["checks"][0]["detail"] == "[REDACTED]"
    assert detail["run"]["retry"] == {
        "attempted": True,
        "first_run_id": "first-run",
        "outcome": "passed",
    }
    assert detail["run"]["workspace_sync"] == {
        "status": "applied",
        "paths": ["workspace/output.txt"],
    }


def test_file_api_reports_added_modified_deleted_and_complete_text_views(tmp_path, observer):
    _create_run(tmp_path, "file-review")

    status, data = _get_json(f"{observer}/api/runs/file-review/files")
    assert status == 200
    assert {item["path"]: item["status"] for item in data["files"]} == {
        "added.txt": "added",
        "binary.bin": "modified",
        "deleted.txt": "deleted",
        "modified.txt": "modified",
    }

    query = urllib.parse.urlencode({"path": "modified.txt"})
    status, file_data = _get_json(f"{observer}/api/runs/file-review/file?{query}")
    assert status == 200
    assert file_data["baseline"] == "old line\n"
    assert file_data["current"] == "new line\n"
    assert "-old line" in file_data["diff"]
    assert "+new line" in file_data["diff"]
    assert file_data["binary"] is False

    query = urllib.parse.urlencode({"path": "deleted.txt"})
    _, deleted = _get_json(f"{observer}/api/runs/file-review/file?{query}")
    assert deleted["baseline"] == "removed\n"
    assert deleted["current"] is None

    query = urllib.parse.urlencode({"path": "binary.bin"})
    _, binary = _get_json(f"{observer}/api/runs/file-review/file?{query}")
    assert binary["binary"] is True
    assert binary["baseline"] is None
    assert "Binary files" in binary["diff"]


def test_observer_rejects_path_traversal_and_unknown_runs(tmp_path, observer):
    _create_run(tmp_path, "safe-run")
    traversal = urllib.parse.urlencode({"path": "../safe-run/run.json"})
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(
            f"{observer}/api/runs/safe-run/file?{traversal}", timeout=5
        )
    assert error.value.code == 400

    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(f"{observer}/api/runs/../safe-run", timeout=5)
    assert error.value.code in {400, 404}

    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(f"{observer}/api/runs/missing-run", timeout=5)
    assert error.value.code == 404


def test_percent_encoded_filename_is_not_decoded_twice(tmp_path, observer):
    run_dir = _create_run(tmp_path, "percent-run")
    (run_dir / "worker" / "literal%2e.txt").write_bytes(b"percent filename\n")
    query = urllib.parse.urlencode({"path": "literal%2e.txt"})

    status, file_data = _get_json(f"{observer}/api/runs/percent-run/file?{query}")
    assert status == 200
    assert file_data["path"] == "literal%2e.txt"
    assert file_data["current"] == "percent filename\n"


def test_empty_file_addition_and_deletion_have_visible_diff_headers(tmp_path, observer):
    run_dir = _create_run(tmp_path, "empty-run")
    (run_dir / "baseline" / "removed-empty.txt").write_bytes(b"")
    (run_dir / "worker" / "added-empty.txt").write_bytes(b"")

    added_query = urllib.parse.urlencode({"path": "added-empty.txt"})
    _, added = _get_json(f"{observer}/api/runs/empty-run/file?{added_query}")
    deleted_query = urllib.parse.urlencode({"path": "removed-empty.txt"})
    _, deleted = _get_json(f"{observer}/api/runs/empty-run/file?{deleted_query}")

    assert "--- /dev/null\n+++ worker/added-empty.txt\n" == added["diff"]
    assert "--- baseline/removed-empty.txt\n+++ /dev/null\n" == deleted["diff"]


def test_observer_rejects_symlinked_run_content_and_is_read_only(tmp_path, observer):
    run_dir = _create_run(tmp_path, "link-run")
    outside = tmp_path / "outside.txt"
    outside.write_text("must not be served", encoding="utf-8")
    try:
        (run_dir / "worker" / "linked.txt").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable on this Windows configuration")

    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(f"{observer}/api/runs/link-run/files", timeout=5)
    assert error.value.code == 400

    request = urllib.request.Request(
        f"{observer}/api/runs/link-run", data=b"{}", method="POST",
        headers={"Content-Type": "application/json"},
    )
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(request, timeout=5)
    assert error.value.code == 405


def test_patch_is_downloadable_and_static_routes_are_allowlisted(tmp_path, observer):
    _create_run(tmp_path, "patch-run")
    with urllib.request.urlopen(f"{observer}/api/runs/patch-run/patch", timeout=5) as response:
        patch = response.read().decode("utf-8")
        assert response.headers["Content-Disposition"] == 'attachment; filename="patch-run.patch"'
    assert "baseline/modified.txt" in patch

    with urllib.request.urlopen(f"{observer}/", timeout=5) as response:
        assert response.headers.get_content_type() == "text/html"
        assert "Worker run observer" in response.read().decode("utf-8")
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(f"{observer}/worker_runner.py", timeout=5)
    assert error.value.code == 404


def test_observer_refuses_non_loopback_bind_addresses(tmp_path):
    with pytest.raises(ValueError, match="127.0.0.1"):
        observer_server.create_server(tmp_path, host="0.0.0.0")
