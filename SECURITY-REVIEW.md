# Security Review

Date: 2026-12-02

## Summary

The project was reviewed for concrete security and reliability flaws. Four findings are documented below. No application code was changed during the review.

| Severity | Confidence | Finding |
|---|---:|---|
| CRITICAL | 9/10 | Untrusted capability code can execute before human approval in subprocess mode. Python-level file confinement is not an OS security boundary. |
| HIGH | 9/10 | `run_code` does not block `os.system` or `os.popen` and can execute host subprocesses in subprocess mode. |
| MEDIUM | 9/10 | Docker mode fails closed as `docker_unavailable` instead of using the documented fallback when Docker is enabled but not reachable. |
| MEDIUM | 8/10 | Capability manifests do not validate that `permissions` is an object, allowing malformed submissions to raise exceptions instead of being rejected cleanly. |

## Findings

### 1. Pre-approval capability execution is not safely isolated

**Severity:** CRITICAL

**Affected code:**

- `harness.py:1318-1380`
- `harness.py:1422-1453`
- `sandbox.py:78-136`
- `sandbox.py:200-249`

Submitted capability code reaches `_run_example_tests` before human approval and is executed by `_run_validation_example`. With Docker disabled, the subprocess backend only patches Python file APIs. It does not restrict `subprocess`, `os.system`, `os.popen`, or other OS-level operations.

**Risk:** Untrusted capability code may access host resources or execute commands on the host with the host process's privileges.

**Recommended fix:** Fail validation closed unless Docker is available and verified, or execute pre-approval code in another OS-level isolation mechanism. Do not treat monkeypatched Python file APIs as a security boundary.

### 2. `run_code` bypasses subprocess restrictions

**Severity:** HIGH

**Affected code:**

- `harness.py:643-651`
- `harness.py:1272-1316`

The static checker rejects imports of `subprocess` and `ctypes`, but `import os` is allowed and calls such as `os.system(...)` and `os.popen(...)` are not blocked. In subprocess mode, those calls execute outside the file-API wrapper.

**Risk:** Host command execution and broader host access through `run_code`.

**Recommended fix:** Block dangerous `os` calls and dynamic execution primitives, or require Docker isolation for `run_code` and fail closed when it is unavailable.

### 3. Docker mode does not fall back to subprocess mode

**Severity:** MEDIUM

**Affected code:**

- `sandbox.py:843-884`
- `sandbox.py:319-389`

When `USE_DOCKER=true` but Docker is unavailable, `run_tool` and `run_raw` return `docker_unavailable` rather than using the subprocess implementation. This prevents capability validation and normal tool execution even for benign code.

**Risk:** Core harness features become unusable when Docker is configured but not reachable.

**Recommended fix:** Define the intended behavior explicitly. Prefer fail-closed for untrusted code, or implement a clearly documented and tested fallback for trusted or workspace-confined operations.

### 4. Malformed permission metadata can raise exceptions

**Severity:** MEDIUM

**Affected code:**

- `harness.py:938-1002`
- `harness.py:1507-1528`
- `harness.py:1749-1853`

Manifest linting does not require `permissions` to be a JSON object. `_static_check` and `_check_permission_escalation` call `.get()` or `.items()`, so a list or scalar can raise instead of yielding a structured rejection.

**Risk:** Direct `submit_tool` calls and the agent harness can fail with unhandled errors or inconsistent validation results.

**Recommended fix:** Validate `permissions` as a dict during manifest lint and reject unknown or malformed fields before static and escalation checks.

## Validation

Full test suite result:

- 153 passed
- 18 failed
- 9 skipped

The dominant failure pattern was Docker-unavailable in the current environment, causing submission, execution, and cascading workflow tests to fail. Some failures may therefore be environment-dependent rather than independent product defects. The Docker subprocess issue in finding 3 is reflected directly in these test results.
