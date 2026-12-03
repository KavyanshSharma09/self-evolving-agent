"""Security checks for the restricted master path after worker failure."""

import json

import agent_loop
import main
import pytest


def test_worker_failure_falls_back_to_workspace_only_master(monkeypatch, capsys):
    task = "Modify harness.py and add a workspace note"
    received = {}

    monkeypatch.setattr(
        main.worker_runner,
        "run_worker_task",
        lambda task: {"ok": False, "status": "failed", "error": "docker_unavailable"},
    )
    monkeypatch.setattr(main, "is_docker_enabled", lambda: True)
    monkeypatch.setattr(main, "is_docker_available", lambda: False)

    def fake_run_agent(received_task, *, allowed_tools):
        received["task"] = received_task
        received["allowed_tools"] = allowed_tools
        return "handled by restricted master"

    monkeypatch.setattr(main, "run_agent", fake_run_agent)

    main._run_task(task)
    output = capsys.readouterr().out

    assert received["task"] == task
    assert received["allowed_tools"] == {"ws_list", "ws_write", "search_capabilities"}
    assert "master fallback" in output.lower()
    assert "handled by restricted master" in output


def test_worker_exception_uses_restricted_master_fallback(monkeypatch, capsys):
    received = {}
    monkeypatch.setattr(
        main.worker_runner,
        "run_worker_task",
        lambda task: (_ for _ in ()).throw(RuntimeError("private detail")),
    )
    monkeypatch.setattr(main, "is_docker_enabled", lambda: False)
    monkeypatch.setattr(main, "is_docker_available", lambda: True)
    monkeypatch.setattr(
        main,
        "run_agent",
        lambda task, *, allowed_tools: received.update(
            task=task, allowed_tools=allowed_tools
        ) or "fallback completed",
    )

    main._run_worker_task("Update the agent harness")
    output = capsys.readouterr().out

    assert received["allowed_tools"] == {"ws_list", "ws_write", "search_capabilities"}
    assert "private detail" not in output
    assert "fallback completed" in output


def test_fallback_allows_code_only_with_enabled_reachable_docker(monkeypatch):
    monkeypatch.setattr(main, "is_docker_enabled", lambda: True)
    monkeypatch.setattr(main, "is_docker_available", lambda: True)

    assert main._master_fallback_tools() == {
        "ws_list", "ws_write", "search_capabilities", "run_code"
    }


@pytest.mark.parametrize(
    "task",
    [
        "Modify the project source code",
        "Refactor this repository",
        "Update the codebase",
    ],
)
def test_project_code_edits_route_to_isolated_worker(task):
    assert main._should_route_to_worker(task)


def test_restricted_agent_never_dispatches_hidden_tools_or_migrates_registry(monkeypatch):
    replies = iter([
        json.dumps({"tool": "search_capabilities", "args": {"query": "workspace"}}),
        json.dumps({"tool": "submit_tool", "args": {"manifest": {}, "code": ""}}),
        json.dumps({"final": "The task is outside the available fallback tools."}),
    ])
    prompts = []
    calls = []

    monkeypatch.setattr(
        agent_loop,
        "_ensure_migrated",
        lambda: (_ for _ in ()).throw(AssertionError("fallback must not mutate master registry")),
    )
    monkeypatch.setattr(
        agent_loop,
        "list_available_tools",
        lambda: [
            {"name": "ws_list"},
            {"name": "ws_write"},
            {"name": "search_capabilities"},
            {"name": "submit_tool"},
            {"name": "run_code"},
            {"name": "installed_capability"},
        ],
    )

    def fake_ask(history, system, timeout=None):
        prompts.append(system)
        return next(replies)

    monkeypatch.setattr(agent_loop, "ask", fake_ask)
    monkeypatch.setattr(
        agent_loop,
        "execute",
        lambda name, args: calls.append(name) or {"result": []},
    )

    result = agent_loop.run_agent(
        "Update the harness", allowed_tools={"ws_list", "ws_write", "search_capabilities"}
    )

    assert result == "The task is outside the available fallback tools."
    assert calls == ["search_capabilities"]
    assert '"name": "submit_tool"' not in prompts[0]
    assert '"name": "run_code"' not in prompts[0]
    assert '"name": "installed_capability"' not in prompts[0]