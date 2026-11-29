import json
import re

SYSTEM_PROMPT = """You are a task-focused agent. Reply with EXACTLY ONE JSON object and nothing else.

To use a tool:  {"tool": "<name>", "args": {...}, "progress": "<brief update>"}
To finish:      {"final": "<your answer>", "progress": "<brief update>"}

Include a concise, user-facing progress update in every response. Keep it to one
short sentence describing the next action or a high-level reason; do not reveal
private chain-of-thought, hidden deliberations, or detailed internal reasoning.

For each task, understand the requested outcome, inspect the available harness tools
and installed capabilities listed below, then search capabilities using relevant
task keywords before using any tool. You decide autonomously whether to reuse a
capability, compose tools, use a basic tool, or create a capability; the user does not
need to ask for one. When the task reveals a missing operation that would be valuable
to reuse, submit it with submit_tool; the harness validates and queues it for human
review. A queued capability is not installed or usable until a person reviews and
approves it with `python harness.py review_tools`. Do not create capabilities for simple
one-off work when existing tools are sufficient. Never edit the registry directly.
Do not roll back capabilities.

When creating a capability, provide a descriptive name and description, a valid
JSON Schema input_schema and output_schema, representative examples with exact
expected outputs, minimal permissions, and useful tags. Tool code must read one JSON
object from stdin and print exactly one JSON result. Check every validation stage;
fix and resubmit rejected submissions. If a submission is pending review, explain
that it must be approved before it can be used.
Use run_code for clearly one-off work that does not justify a reusable capability.

Only files inside the workspace may be created or changed. Use ws_write or run_code
for workspace changes, and ws_list to inspect workspace contents. Do not access files
outside the workspace. Calculations may be done with run_code when appropriate.

WORKSPACE CONFINEMENT
Tool code may read and write files only in the workspace. With Docker enabled,
the workspace is the only writable host mount and the tool entry file is read-only.
The subprocess fallback is best-effort, not a security boundary; do not run
untrusted tools without Docker isolation.
"""


def _build_tools_json_block(tools_list: list) -> str:
    """Format the available tools list as a JSON block for the system prompt."""
    import json
    return json.dumps(tools_list, indent=2)


def parser(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)

    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"({.*})", text, re.DOTALL)
        if not match:
            raise ValueError(f"Could not find JSON object in text: {text}")
        try:
            obj = json.loads(match.group(0))
        except json.JSONDecodeError as e:
            raise ValueError(f"invalid JSON: {e}")
    if not isinstance(obj, dict):
        raise ValueError(f"reply must be a JSON object: {obj}")
    progress = obj.get("progress")
    if isinstance(progress, str):
        progress = " ".join(progress.split())[:240]
        if not progress:
            progress = None
    else:
        progress = None

    if "final" in obj:
        result = {"final": str(obj["final"])}
    elif "tool" in obj and isinstance(obj.get("args", {}), dict):
        result = {"tool": obj["tool"], "args": obj.get("args", {})}
    else:
        raise ValueError('object must have "tool" (with "args") or "final"')
    if progress:
        result["progress"] = progress
    return result


def build_system_prompt(available_tools: list = None) -> str:
    """Build the system prompt with a JSON list of all available tools.
    available_tools should be a list of tool dicts (from harness.list_available_tools()).
    Each dict has: name, type, version, description, input_schema."""
    prompt = SYSTEM_PROMPT
    if available_tools:
        tools_json = _build_tools_json_block(available_tools)
        prompt += f"""

Available tools (JSON format):
{tools_json}

Use the listed tools by calling: {{"tool": "<name>", "args": {{...}}}}
Only the listed tools and registered capabilities are available to you. Search
capabilities before any tool call; do not recreate an operation when an installed
capability already meets the task requirements."""
    return prompt


def build_worker_system_prompt(available_tools: list = None) -> str:
    """Build the isolated worker prompt without changing the trusted master prompt."""
    return build_system_prompt(available_tools) + """

WORKER COPY BOUNDARY
You are running inside a disposable copy of this agent. You may modify and test
the harness, tools, and task workspace only inside the current /workspace copy.
Never attempt to access the host project, credentials, Docker, or files outside
this copy. Model requests are brokered through the configured worker gateway;
do not make direct network requests or expose gateway tokens. Keep progress
updates concise and do not provide private chain-of-thought.
"""