# Self-Evolving Capability-Based AI Agent

An AI agent that starts with minimal tools and **grows its own library** of reusable "capability tools." For each task, the agent searches its capability registry and chooses one of four operations: **REUSE**, **COMPOSE**, **ADAPT**, or **CREATE**. The trusted master remains in control of the live registry; an experimental isolated worker can run against its own disposable project copy and return a patch for review.

## Core Agent Architecture

Three independent blocks, loosely coupled:

```
┌─────────────┐     execute(name, args)      ┌─────────────┐
│   Agent     │ ◄──────────────────────────► │   Harness   │
│ (agent_loop) │                              │ (harness.py) │
└──────┬──────┘                               └──────┬──────┘
       │                                             │
       │  JSON protocol only                         │  Sandbox (Docker/subprocess)
       │  (no native tool calling)                   │  + Registry (atomic)
       │                                             │
┌──────┴──────┐                               ┌──────┴──────┐
│    LLM      │                               │   Tools     │
│ (response)  │                               │ codebase/   │
└─────────────┘                               └─────────────┘
```

1. **LLM + Agent** — Plans tasks and selects actions using the JSON protocol.
2. **Harness** — The trusted master harness handles capability discovery, execution, validation, versioning, health tracking, and live registry updates.
3. **Tool Codebase** — Versioned tool folders, manifests, and `registry.json`. The live master registry is changed only through the harness and its review process.

The optional worker design and its current implementation status are described in
[Isolated Worker Architecture and Design](#isolated-worker-architecture-and-design).

## Key Features

### Step 1: Versioned Tool Storage + Registry
- Tools stored as `tools/<name>/<semver>/` with immutable versions
- Atomic `tools/registry.json` with per-tool stats, health, and quarantine flags
- Auto-migration from flat `tools/<name>/` layout to `tools/<name>/1.0.0/`
- `search_capabilities(query)` — keyword search over name, tags, description, and examples

### Step 2: 6-Stage Validation Pipeline
Every submitted tool passes through:
1. **Manifest Lint** — required fields, semver, JSON Schema validation
2. **Static Checks** — tree-sitter-based code parsing for import/call analysis against declared permissions
3. **Example Tests** — sandbox execution + determinism check
4. **Regression Tests** — backward compatibility for same-MAJOR versions
5. **Permission Escalation** — blocks new permissions without approval
6. **Promote** — installs as immutable version with duplicate warnings

### Step 3: Health Tracking, Fallback & Quarantine
- Input/output schema validation before and after each call
- Automatic fallback to healthy older versions on crash
- Quarantine after 3 consecutive failures (hidden from search)
- `run_code()` is the always-available sandboxed code tool; rollback is harness-internal

### Step 4: Four Operations + Workflow Composition
- **REUSE** — existing tool fits the task
- **COMPOSE** — chain tools via workflow manifests
- **ADAPT** — create a higher version of an existing tool
- **CREATE** — build a new tool from scratch
- Workflow tools use `kind: "workflow"` with step references (`$input.<field>`, `$steps.<id>.<field>`)

The agent receives the available harness tools and installed capability schemas for
each task, searches capabilities before acting, and decides for itself whether to
reuse, compose, use a basic tool, or create a capability. Users do not need to ask it
to create one: when a task reveals a missing operation worth reusing, the agent can
submit it through the validation pipeline. A validated model submission is staged
for review and is not added to the registry until a person approves it; simple
one-off tasks can use the existing basic tools instead.

Review staged capabilities with `python harness.py review_tools`. Inspect the displayed
manifest and source, then type the exact approval phrase shown to install the
capability. Pending submissions are stored under `tools/_pending_review/` and are
not executable by the agent.

### Step 5: Sandbox Hardening
- Windows-safe subprocess sandbox with `SYSTEMROOT` env handling
- Hardened Docker backend (enable with `USE_DOCKER=true`): pinned image, no network,
  non-root user, dropped capabilities, no-new-privileges, PID/resource limits, and
  read-only container root
- Docker executions save recoverable workspace snapshots under
  `.agent_workspace_backups/<workspace-name>/` before tools run; this is recovery
  support, not a substitute for isolation or a separate backup strategy. Retention is
  limited to 10 snapshots per workspace, and each snapshot is limited to 256 MiB and
  10,000 uncompressed regular files; an oversized workspace is not run in Docker mode
- Candidate code examples run against disposable copies of regular workspace files;
  symlinks are excluded and validation-side changes are discarded
- Workflow manifests require input/output schemas, valid registered tool references,
  valid input/output templates, and an acyclic dependency graph
- Defense-in-depth: tools never imported into harness process
- The subprocess fallback is best-effort, not a security boundary; do not use it to
  run untrusted tools
- User prompts and tool results are sent to the configured model provider; do not
  include API keys or other secrets in tasks or workspace data sent to the model
- Model-facing built-ins include workspace tools, capability search, sandboxed code,
  and validated capability submission; rollback and registry introspection remain unavailable

## Isolated Worker Architecture and Design

The worker is an optional path for tasks that need to evolve or test the agent
harness and tools. The trusted master stays unchanged: it creates a fresh
baseline and mutable worker copy, launches the worker in Docker, and keeps the returned
changes as a patch for a person to review. The worker may change its own copied
harness, tools, and workspace; it does not receive a mount of the live project.

```mermaid
flowchart LR
    U[User] --> M[Trusted master CLI and agent loop]
    M --> H[Master harness and live capabilities]
    M --> R[Worker runner]
    R --> B[Baseline copy]
    R --> C[Mutable worker copy]
    C --> W[Worker container]
    W -->|scoped model and event requests| G[Private relay]
    G --> X[Per-run exchange directory]
    X <--> HB[Host broker using response.py]
    HB --> P[Configured model provider]
    HB --> E[Persisted run record and events]
    R --> D[Host-computed diff and patch]
    E --> O[Loopback read-only observer]
    D --> V[Manual review and application]
```

The worker-to-relay connection is limited to a per-run internal Docker network. The
relay has no provider credentials; it exchanges bounded requests with the trusted
host broker through that run's mounted exchange directory. The host broker calls the
existing `response.py` client, so provider credentials remain on the host. The worker
gets only a scoped run token and gateway address. Worker events contain concise
progress/tool/validation summaries, not private chain-of-thought or unrestricted
transcripts.

### Implemented now

- `worker_runner.run_worker_task()` creates separate `baseline` and `worker` trees
  under `.agent_worker_runs/<run-id>/`, runs the worker in Docker, and computes
  added/modified/deleted files and a patch on the host.
- The copy step excludes known secret files such as `.env` files and private-key
  extensions, plus `.git`, `.junie`, virtual environments, caches, logs, and other
  transient directories. Copy size and run-retention limits are enforced. This is
  not a general secret scanner: do not keep secrets in files that could be copied.
- `Dockerfile.worker` and `Dockerfile.gateway` provide pinned Python images. The
  worker and relay use non-root identities, read-only container roots, dropped
  capabilities, `no-new-privileges`, resource/PID limits, and no Docker socket.
- `sandbox.py` creates and verifies a run-specific internal bridge network, checks
  relay reachability and blocked public egress, and fails closed if Docker or those
  checks are unavailable. The worker copy is its only writable project mount.
- `worker_gateway.py` provides authenticated, run-scoped model and event endpoints.
  The host broker validates and bounds requests, calls `response.py`, redacts
  sensitive-looking text, and persists ordered structured events. Run records,
  events, source copies, and `changes.patch` are stored under the ignored
  `.agent_worker_runs/` directory.
- Inside worker mode only, `worker_list_files`, `worker_read_file`, and
  `worker_write_file` inspect or change text files within the disposable project
  copy; `worker_run_tests` runs bounded `pytest` checks there without forwarding the
  relay token. These project tools are not advertised or dispatchable by the master.

### Run and review worker tasks

- Harness, worker-runtime, and project-source edit tasks are routed to a disposable
  worker when the request names a code target and an edit, test, or review action. Use
  `--worker` to explicitly run any task in an isolated copy. Ordinary workspace
  tasks continue through the existing master-agent path.
- If a worker attempt fails, the trusted master retries the task with a restricted
  tool allowlist: workspace listing/writing and capability search only, plus
  `run_code` when Docker is both enabled and reachable. It does not expose capability
  submission or installed capability execution in this fallback. The master tools
  cannot edit the live harness; when Docker is unavailable, no Python code is run.
- Build the pinned local images from the project root, and rebuild the worker image
  whenever `Dockerfile.worker` or `requirements-worker.txt` changes:

  ```powershell
  docker build -f Dockerfile.worker -t self-evolving-agent-worker:0.1.0 .
  docker build -f Dockerfile.gateway -t self-evolving-agent-gateway:0.1.0 .
  ```

- Configure the host model provider as described in the configuration section, then
  start a worker task or the observer:

  ```powershell
  python main.py --worker "Update the agent harness to ..."
  python main.py --observer
  ```

- In interactive mode, enter `worker <task>` to force an isolated run or `observer`
  to open the review page. A completed or failed run is retained under
  `.agent_worker_runs/<run-id>/`; the CLI prints its status and patch path.
- The observer binds only to `127.0.0.1:8766`. It shows finished runs, persisted
  events, changed-file status, baseline/current text, full text diffs, and the
  host-generated patch. Open the local URL printed by the server and refresh the
  run list after a task finishes; there is no live streaming. UTF-8 file views are
  bounded to 2 MiB per file and 12 MiB per diff; binary files are identified but
  not rendered as text, and patch downloads are capped at 20 MiB.
- The patch is for manual review and application. Neither the CLI nor observer
  applies it or promotes capabilities automatically. If Docker, the private relay,
  or network isolation checks fail, the worker does not fall back to local execution.
  The separate master fallback remains workspace-scoped and does not execute worker
  code or grant it access to the master repository.

### Intended workflow

1. The master keeps ordinary workspace tasks on its existing agent path and routes
   detected harness/tool-evolution tasks to a fresh worker copy; `--worker` forces
   that route when automatic detection is not appropriate.
   If the worker cannot run, the master may retry with its restricted workspace-only
   tools; harness changes still require a successful isolated worker and manual patch
   review.
2. The worker inspects and changes its copy, uses the brokered model interface, and
   reports safe progress and lifecycle events. For code changes it inspects relevant
   source and tests, edits through the worker-only project tools, runs focused tests,
   fixes failures, and reruns the checks before reporting completion.
3. After the worker exits, the host records the result and calculates the authoritative
   baseline-to-worker diff and patch.
4. Run `python main.py --observer` to view the persisted timeline and changed-file
   views. The user reviews the patch and decides whether to apply it outside the
   worker; no automatic promotion occurs.

Automatic task routing is intentionally conservative and keyword-based; use
`--worker` for an explicit handoff. Docker networking and host reachability vary by
platform, so worker startup remains fail-closed if the required boundary cannot be
verified. The observer displays local run data and is not intended for public or
LAN access.

## Quick Start

### Prerequisites
- Python 3.12
- Windows 11 (POSIX-only APIs are not used)

### Installation
```bash
# Clone the repository
git clone https://github.com/KavyanshSharma09/self-evolving-agent.git
cd self-evolving-agent

# Create and activate virtual environment
python -m venv .venv
.venv\Scripts\activate

# Install dependencies
pip install openai python-dotenv jsonschema pytest tree-sitter tree-sitter-python
```

### Configuration
Create a `.env` file in the project root and configure one provider.

For an OpenAI-compatible provider:
```
API_KEY=your_api_key_here
BASE_URL=your_api_base_url_here
MODEL=your_model_name
USE_DOCKER=true
```

For Gemini, use these settings instead:
```
GEMINI_API_KEY=your_gemini_api_key_here
GEMINI_BASE_URL=https://generativelanguage.googleapis.com/v1beta
MODEL=gemini-flash-lite-latest
USE_DOCKER=true
```
Gemini requests are spaced by at least four seconds within each running process. On
HTTP 429, the client honors the provider's retry delay and retries once, waiting no
more than 120 seconds automatically. Separate agent processes still share the
provider's quota, so avoid running multiple model clients concurrently.
Keep `.env` out of version control and never place provider keys in worker copies or
task/workspace content.

### Running the Agent
```bash
# Run the interactive agent
python main.py

# Run with a specific task
python main.py "Your task description here"

# Force an isolated harness worker
python main.py --worker "Update the agent harness ..."

# Review completed worker runs
python main.py --observer

# Run the evaluation script
python eval.py

# Run the full test suite
python -m pytest -q
```

## Project Structure

```
self-evolving-agent/
├── agent_loop.py           # Main agent loop: ask model → parse → execute → repeat
├── harness.py              # Core: versioned storage, registry, validation, health tracking
├── sandbox.py              # Hardened Docker and best-effort subprocess execution
├── protocol.py             # JSON protocol parser and system prompt builder
├── response.py             # Host-side model client (Gemini and OpenAI-compatible)
├── main.py                 # Master CLI entry point
├── worker_runner.py        # Disposable worker copies and host-computed patches
├── worker_gateway.py       # Private relay endpoints and host-side broker
├── Dockerfile.worker       # Pinned, restricted worker image
├── Dockerfile.gateway      # Credential-free relay image
├── requirements-worker.txt # Pinned worker runtime dependencies
├── observer_server.py      # Loopback read-only run APIs and server
├── observer/               # Timeline, changed-file explorer, and diff UI
├── .agent_worker_runs/     # Ignored per-run copies, records, events, and patches
├── eval.py                 # Evaluation script with ~10 tasks
├── logs/                   # Validation logs (JSON lines, auto-generated)
│   └── validation.json     # Every submit_tool run with stages and outcomes
├── tests/                  # All tests, grouped by the module/feature under test
│   ├── test_agent_scenarios.py
│   ├── test_harness_registry.py
│   ├── test_harness_validation.py
│   ├── test_observer.py
│   ├── test_regressions.py
│   ├── test_response.py
│   ├── test_sandbox.py
│   ├── test_security.py
│   ├── test_worker_fallback.py
│   ├── test_worker_gateway.py
│   ├── test_worker_observer_e2e.py
│   ├── test_worker_project_tools.py
│   └── test_worker_runner.py
├── pytest.ini              # Test discovery and root import configuration
├── capability_registry.py  # (Deprecated) absorbed into harness.py
├── tools/
│   ├── registry.json       # Atomic registry of all tools
│   └── create_tool/
│       └── 1.0.0/          # Versioned tool storage
│           ├── manifest.json
│           └── main.py
├── workspace/              # Agent's working directory
└── .gitignore
```

The worker path requires the two local image tags shown above and a reachable Docker
daemon. The observer can run without Docker and reads only persisted finished-run
data. Run patches remain review artifacts; there is no automatic patch application.

## Tool Format

Each tool consists of a `manifest.json` and `main.py`:

**manifest.json:**
```json
{
  "name": "add",
  "version": "1.0.0",
  "description": "Adds two numbers together.",
  "input_schema": {
    "type": "object",
    "properties": {
      "a": {"type": "number"},
      "b": {"type": "number"}
    },
    "required": ["a", "b"]
  },
  "output_schema": {
    "type": "object",
    "properties": {
      "result": {"type": "number"}
    }
  },
  "examples": [
    {"input": {"a": 1, "b": 2}, "output": {"result": 3}}
  ],
  "permissions": {}
}
```

**main.py:**
```python
import sys, json

def main(args):
    return {"result": args["a"] + args["b"]}

if __name__ == "__main__":
    args = json.loads(sys.stdin.read())
    result = main(args)
    print(json.dumps(result))
```

## Core Tools

All routed through `execute(name, args)`:

| Tool | Description |
|------|-------------|
| `ws_write(path, content)` | Write file to workspace (path-escape protected) |
| `ws_list(path)` | List workspace directory contents |
| `search_capabilities(query, limit)` | Search the tool registry by keyword |
| `submit_tool(manifest, code)` | Submit a new/updated tool for validation |
| `rollback_tool(name, version)` | Harness-internal rollback; not exposed as a model-facing tool |
| `run_code(code, timeout)` | Run arbitrary Python in sandbox (always-available fallback) |

## Testing

The tests mock model requests and do not require a live API key. Docker-backed
isolation and relay tests require a reachable Docker daemon; worker integration also
requires the two image tags built above.

```bash
# Run all tests, including sandbox and regression coverage
python -m pytest -q

# Run focused worker, observer, and isolation tests
python -m pytest tests/test_worker_runner.py tests/test_worker_gateway.py tests/test_observer.py tests/test_worker_observer_e2e.py tests/test_sandbox.py -q
```

### Test Coverage
- Create → Search → Reuse workflow
- Adapt with backward compatibility
- Static check rejection (undeclared imports)
- Non-deterministic tool rejection
- Workflow composition
- Runtime fallback to previous versions
- Quarantine after 3 failures
- Bad input doesn't hurt health
- Permission escalation handling
- Workspace path escape protection
- Finished-run observer timelines, file diffs, path validation, and safe rendering
- Worker-to-observer patch review without changes to the live harness or registry
- Timeout handling for infinite loops
- `execute()` never raises on any input
- Registry stays valid JSON after failures

## Evaluation

Run `eval.py` to exercise deterministic harness scenarios in a temporary codebase:
it does not run an LLM or measure the model's operation choices.

```bash
python eval.py
```

The summary reports successful tool submissions and reuse calls, rejected
submissions, and a fallback exercised by deliberately failing the active version.

## Validation Logging

Every `submit_tool` call is automatically logged to `logs/validation.json` as JSON lines
(one JSON object per line). Each entry contains:

- **timestamp** — when the validation ran (UTC)
- **tool** — tool name
- **version** — submitted version
- **status** — `accepted`, `rejected`, or `needs_approval`
- **dry_run** — whether this was a dry run
- **stages** — all 6 validation stages with their pass/fail status and details

This makes it easy to audit why a tool was rejected, track validation trends, and debug
agent behavior. The log directory is excluded from git (`.gitignore`).

```bash
# View recent validation logs
tail -n 20 logs/validation.json | python -m json.tool
```

## Design Principles

1. **`execute(name, args)` never raises** — every failure returns a structured dict
2. **Tools are never imported** — they only run via the sandbox
3. **Registry stays valid JSON** — atomic writes via `os.replace()`
4. **Immutable versions** — never edit an installed version in place
5. **Harness interface doesn't change** — new tools don't require harness modifications
6. **No dedicated `ws_read` core tool** — `ws_list` lists workspace paths; `run_code` can read workspace files

## Security Notes

### Validation and Workspace Access

Candidate validation examples run against a temporary copy of regular files from the
workspace; symlinks are omitted and changes to that copy are discarded. Normal Docker
tool runs still mount the configured workspace read/write, so tools can change or
delete its contents. Snapshots are recoverable archives, not automatic rollback.

### Subprocess Sandbox

The subprocess fallback is **best-effort and not a security boundary**. Python-level
wrappers and static checks do not comprehensively restrict filesystem, process, or
network access. Docker mode is implemented and applies OS/container restrictions, but
is not a guarantee against every container escape; use it for untrusted capabilities
and keep important data outside the writable workspace.

If `tools/registry.json` is unreadable or corrupt, the harness now stops rather than
silently replacing it with an empty registry. Preserve and repair the registry file
before restarting the agent.

## License

This project is provided as-is for educational and research purposes.
