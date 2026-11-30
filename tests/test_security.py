import json
import pathlib

import pytest

import harness
import sandbox


def test_corrupt_registry_fails_without_overwriting_file(monkeypatch, tmp_path):
    registry_path = tmp_path / "registry.json"
    original = "{invalid json"
    registry_path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(harness, "REGISTRY_PATH", registry_path)

    with pytest.raises(harness.RegistryLoadError):
        harness.load_registry()

    assert registry_path.read_text(encoding="utf-8") == original


def test_candidate_examples_use_disposable_workspace_copies(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "source.txt").write_text("preserve me", encoding="utf-8")
    monkeypatch.setattr(harness, "WORKSPACE_DIR", workspace)
    seen_workspaces = []

    def fake_run_tool(entry, payload, timeout, cwd):
        candidate_workspace = pathlib.Path(cwd)
        seen_workspaces.append(candidate_workspace)
        assert (candidate_workspace / "source.txt").read_text(encoding="utf-8") == "preserve me"
        (candidate_workspace / "candidate-output.txt").write_text("temporary", encoding="utf-8")
        return {"ok": True, "output": {"value": 1}}

    monkeypatch.setattr(harness, "run_tool", fake_run_tool)
    result = harness._run_example_tests(
        "pass",
        {"examples": [{"input": {}, "output": {"value": 1}}]},
    )

    assert result["ok"] is True
    assert len(seen_workspaces) == 3
    assert len(set(seen_workspaces)) == 3
    assert not (workspace / "candidate-output.txt").exists()
    assert (workspace / "source.txt").read_text(encoding="utf-8") == "preserve me"


def test_workflow_requires_schemas_and_rejects_missing_tools():
    missing_schema = harness._validate_manifest(
        {
            "name": "workflow_one",
            "version": "1.0.0",
            "description": "A workflow missing its contract",
            "kind": "workflow",
            "steps": [],
        },
        {},
    )
    assert any("Missing input_schema" in item for item in missing_schema["details"])
    assert any("Missing output_schema" in item for item in missing_schema["details"])

    workflow = {
        "name": "workflow_two",
        "version": "1.0.0",
        "description": "A workflow with an unknown dependency",
        "kind": "workflow",
        "input_schema": {"type": "object", "properties": {}},
        "output_schema": {"type": "object", "properties": {}},
        "steps": [{"id": "first", "tool": "missing_tool", "input": {}}],
        "output": {},
    }
    result = harness._validate_manifest(workflow, {})
    assert any("references unknown tool" in item for item in result["details"])


def test_workflow_rejects_indirect_dependency_cycle(monkeypatch, tmp_path):
    tools_dir = tmp_path / "tools"
    monkeypatch.setattr(harness, "TOOLS_DIR", tools_dir)
    loop_manifest = {
        "name": "loop_a",
        "version": "1.0.0",
        "description": "A workflow that points back to its caller",
        "kind": "workflow",
        "input_schema": {"type": "object", "properties": {}},
        "output_schema": {"type": "object", "properties": {"result": {"type": "number"}}},
        "steps": [{"id": "back", "tool": "candidate", "input": {}}],
        "output": {"result": 1},
    }
    manifest_path = tools_dir / "loop_a" / "1.0.0" / "manifest.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(json.dumps(loop_manifest), encoding="utf-8")
    registry = {
        "candidate": {"active": "1.0.0", "versions": {"1.0.0": {}}},
        "loop_a": {"active": "1.0.0", "versions": {"1.0.0": {}}},
    }
    workflow = {
        "name": "candidate",
        "version": "2.0.0",
        "description": "A workflow that would create a dependency cycle",
        "kind": "workflow",
        "input_schema": {"type": "object", "properties": {}},
        "output_schema": {"type": "object", "properties": {"result": {"type": "number"}}},
        "steps": [{"id": "first", "tool": "loop_a", "input": {}}],
        "output": {"result": "$steps.first.result"},
    }

    result = harness._validate_manifest(workflow, registry)

    assert any("workflow cycle" in item for item in result["details"])


def test_workspace_snapshot_retention_and_size_limit(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "data.txt").write_text("small", encoding="utf-8")
    (workspace / "extra.txt").write_text("also small", encoding="utf-8")
    monkeypatch.setattr(sandbox, "MAX_WORKSPACE_BACKUPS", 2)

    sandbox._backup_workspace(workspace)
    sandbox._backup_workspace(workspace)
    latest = sandbox._backup_workspace(workspace)
    backups = list((tmp_path / ".agent_workspace_backups" / "workspace").glob("snapshot-*.zip"))

    assert len(backups) == 2
    assert latest in backups

    monkeypatch.setattr(sandbox, "MAX_WORKSPACE_SNAPSHOT_FILES", 1)
    with pytest.raises(ValueError, match="file limit"):
        sandbox._backup_workspace(workspace)

    monkeypatch.setattr(sandbox, "MAX_WORKSPACE_SNAPSHOT_FILES", 10000)
    monkeypatch.setattr(sandbox, "MAX_WORKSPACE_SNAPSHOT_BYTES", 2)
    with pytest.raises(ValueError, match="snapshot exceeds"):
        sandbox._backup_workspace(workspace)
    assert len(list((tmp_path / ".agent_workspace_backups" / "workspace").glob("snapshot-*.zip"))) == 2