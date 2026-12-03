"""Mocked CLI-to-observer flow that never changes live master files."""

import json
import pathlib
import threading
import urllib.parse
import urllib.request

import main
import observer_server


def _get_json(url):
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def test_worker_task_can_be_reviewed_without_changing_live_harness_or_registry(
    monkeypatch, capsys, tmp_path
):
    project_root = pathlib.Path(main.__file__).resolve().parent
    live_harness = project_root / "harness.py"
    live_registry = project_root / "tools" / "registry.json"
    harness_before = live_harness.read_bytes()
    registry_before = live_registry.read_bytes() if live_registry.is_file() else None
    runs_root = tmp_path / "runs"
    task = "Modify the agent harness and registry in an isolated copy"

    def fake_run_worker_task(received_task, source_paths=None):
        assert received_task == task
        assert source_paths == ["harness.py"]
        run = main.worker_runner.create_worker_run(
            source_root=project_root,
            runs_root=runs_root,
            run_id="reviewflow1",
            source_paths=source_paths,
        )
        worker_harness = run["worker_dir"] / "harness.py"
        worker_harness.write_bytes(worker_harness.read_bytes() + b"\n# isolated review edit\n")
        worker_registry = run["worker_dir"] / "tools" / "registry.json"
        worker_registry.parent.mkdir(parents=True, exist_ok=True)
        worker_registry.write_text('{"candidate": true}\n', encoding="utf-8")
        worker_workspace = run["worker_dir"] / "workspace"
        worker_workspace.mkdir(parents=True, exist_ok=True)
        (worker_workspace / "worker-note.txt").write_text("worker output\n", encoding="utf-8")

        record_path = run["run_dir"] / "run.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record.update({
            "status": "completed",
            "started_at": "2026-01-01T00:00:01+00:00",
            "finished_at": "2026-01-01T00:00:03+00:00",
            "exit_code": 0,
            "error": None,
        })
        main.worker_runner._write_record(run["run_dir"], record)

        events = [
            {
                "run_id": run["run_id"],
                "sequence": 1,
                "timestamp": "2026-01-01T00:00:01+00:00",
                "type": "run_started",
                "summary": "Worker task started.",
                "status": "running",
            },
            {
                "run_id": run["run_id"],
                "sequence": 2,
                "timestamp": "2026-01-01T00:00:02+00:00",
                "type": "progress",
                "summary": "The isolated harness and workspace edits are ready for review.",
            },
        ]
        (run["run_dir"] / "events.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
        )
        changes = main.worker_runner.compute_file_changes(
            run["baseline_dir"], run["worker_dir"]
        )
        patch_path = main.worker_runner._write_patch(run["run_dir"], changes)
        return {
            "ok": True,
            "run_id": run["run_id"],
            "status": "completed",
            "run_dir": str(run["run_dir"]),
            "patch_path": str(patch_path),
            "file_changes": [
                {"path": item["path"], "status": item["status"]}
                for item in changes
            ],
        }

    monkeypatch.setattr(main.worker_runner, "run_worker_task", fake_run_worker_task)
    assert main._should_route_to_worker(task)
    assert not main._should_route_to_worker("Calculate the average in a workspace CSV")
    main.main(["--worker-files=harness.py", task])
    output = capsys.readouterr().out
    assert "Worker run status: completed" in output
    assert "No changes were applied to the master" in output
    assert "python main.py --observer" in output

    server = observer_server.create_server(runs_root)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        runs = _get_json(f"{base_url}/api/runs")["runs"]
        assert [run["run_id"] for run in runs] == ["reviewflow1"]
        detail = _get_json(f"{base_url}/api/runs/reviewflow1")
        assert [event["sequence"] for event in detail["events"]] == [1, 2]
        assert detail["events"][1]["summary"].startswith("The isolated harness")

        files = _get_json(f"{base_url}/api/runs/reviewflow1/files")["files"]
        changes = {item["path"]: item["status"] for item in files}
        assert changes["harness.py"] == "modified"
        assert changes["tools/registry.json"] == "added"
        assert changes["workspace/worker-note.txt"] == "added"

        query = urllib.parse.urlencode({"path": "harness.py"})
        harness_view = _get_json(
            f"{base_url}/api/runs/reviewflow1/file?{query}"
        )
        assert "# isolated review edit" in harness_view["diff"]
        with urllib.request.urlopen(
            f"{base_url}/api/runs/reviewflow1/patch", timeout=5
        ) as response:
            patch = response.read().decode("utf-8")
        assert "# isolated review edit" in patch
        assert "candidate" in patch
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    assert live_harness.read_bytes() == harness_before
    assert (live_registry.read_bytes() if live_registry.is_file() else None) == registry_before


def test_observer_cli_starts_read_only_server(monkeypatch):
    started = []
    monkeypatch.setattr(main.observer_server, "serve", lambda: started.append(True))

    main.main(["--observer"])

    assert started == [True]


def test_worker_runtime_task_auto_selects_runtime_and_focused_test(monkeypatch, capsys):
    captured = []
    monkeypatch.setattr(
        main.worker_runner,
        "run_worker_task",
        lambda task, source_paths=None: captured.append((task, source_paths))
        or {
            "ok": True,
            "status": "completed",
            "run_id": "runtimeauto1",
            "file_changes": [],
        },
    )

    main.main(["Fix the isolated worker runtime"])

    assert captured == [
        (
            "Fix the isolated worker runtime",
            ["isolated_worker/runtime.py", "tests/test_worker_runtime.py"],
        )
    ]
    assert "Selected source files:" in capsys.readouterr().out


def test_source_inference_skips_unsafe_and_secret_paths(monkeypatch, tmp_path):
    project = tmp_path / "project"
    (project / "isolated_worker").mkdir(parents=True)
    (project / "tests").mkdir()
    (project / "isolated_worker" / "runtime.py").write_text("", encoding="utf-8")
    (project / "tests" / "test_worker_runtime.py").write_text("", encoding="utf-8")
    (project / ".env").write_text("secret", encoding="utf-8")
    monkeypatch.setattr(main.worker_runner, "PROJECT_ROOT", project)

    selected = main._infer_worker_source_paths(
        "Update isolated_worker/runtime.py and tests/test_worker_runtime.py; "
        "do not include .env or ../outside.py."
    )

    assert selected == [
        "isolated_worker/runtime.py",
        "tests/test_worker_runtime.py",
    ]


def test_main_keeps_workspace_tasks_on_master_and_supports_forced_worker(
    monkeypatch, capsys
):
    master_tasks = []
    worker_tasks = []
    monkeypatch.setattr(main, "run_agent", lambda task: master_tasks.append(task) or "done")
    monkeypatch.setattr(
        main.worker_runner,
        "run_worker_task",
        lambda task, source_paths=None: worker_tasks.append(task) or {
            "ok": True,
            "status": "completed",
            "run_id": "forcedrun1",
            "file_changes": [],
        },
    )

    main.main(["Calculate the average in a workspace CSV"])
    main.main(["--worker", "Inspect this disposable project copy"])
    capsys.readouterr()

    assert master_tasks == ["Calculate the average in a workspace CSV"]
    assert worker_tasks == ["Inspect this disposable project copy"]