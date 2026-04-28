#!/usr/bin/env python3
"""
Cortex Rules AI Agent
=====================
An agentic loop that connects to the Cortex Rules MCP server and uses
Claude to reason about and manage Cortex alerting/recording rules.

The agent:
  1. Connects to the MCP server (Streamable HTTP or STDIO)
  2. Discovers all available tools automatically
  3. Runs a multi-turn agentic loop — Claude decides which tools to call
  4. Streams its thinking and actions to the terminal in real time
  5. Supports both interactive (REPL) and single-shot (-q) modes

Usage:
    # Interactive REPL — talk to the agent
    python agent.py

    # Single-shot query
    python agent.py -q "List all namespaces and show me any critical alerts"

    # STDIO transport (agent spawns the MCP server as a subprocess)
    python agent.py --transport stdio --cmd "python /path/to/server.py"

    # Point at a remote MCP server
    python agent.py --mcp-url http://my-cortex-mcp:8000

Environment variables:
    ANTHROPIC_API_KEY   Required. Your Anthropic API key.
    MCP_URL             MCP server base URL (default: http://localhost:8000)
    MCP_TRANSPORT       streamable | sse | stdio  (default: streamable)
    MCP_CMD             Command to run for stdio transport
    AGENT_MODEL         Claude model (default: claude-sonnet-4-20250514)
    MAX_ITERATIONS      Max agentic loop iterations per query (default: 20)
"""

import os
import sys
import json
import asyncio
import argparse
import textwrap
import shlex
import logging
from contextlib import asynccontextmanager
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client, StdioServerParameters
from llm_backend import (
    LLMBackend, make_user_message, make_assistant_message, make_tool_result_message
)

# ── Logging (file only — keep stdout clean) ────────────────────────────────────
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.FileHandler("cortex_agent.log")],
)
logger = logging.getLogger("cortex-agent")

# ── ANSI colours ───────────────────────────────────────────────────────────────
def _c(code: str) -> str:
    return f"\033[{code}m" if sys.stdout.isatty() else ""

RESET  = _c("0")
BOLD   = _c("1")
DIM    = _c("2")
GREEN  = _c("92")
CYAN   = _c("96")
YELLOW = _c("93")
MAGENTA= _c("95")
RED    = _c("91")
BLUE   = _c("94")

# ── Config ─────────────────────────────────────────────────────────────────────
DEFAULT_MODEL         = os.environ.get("AGENT_MODEL", "claude-sonnet-4-20250514")  # used by Anthropic backend only
DEFAULT_MCP_URL       = os.environ.get("MCP_URL", "http://localhost:8000")
DEFAULT_MAX_ITERATIONS= int(os.environ.get("MAX_ITERATIONS", "20"))

SYSTEM_PROMPT = """
You are an expert SRE AI agent that manages Cortex observability rules.

You have access to a set of MCP tools that interact directly with a Cortex Ruler API.
Use them to answer questions, investigate alerts, create and modify rules.

Guidelines:
- Always start by listing namespaces or loaded rules to understand the current state before making changes.
- Validate PromQL expressions with validate_promql before creating any rule.
- When creating alerting rules, ensure severity labels (info/warning/critical) and human-readable annotations are set.
- Recording rule names must follow the Prometheus naming convention: level:metric:operation (e.g. job:http_requests:rate5m).
- Never delete a namespace without first listing its contents and confirming with the user.
- After making changes, verify them by fetching the updated group.
- Be concise but complete in your responses. Format YAML and rule output in code blocks.
- If a tool returns an error, diagnose the likely cause and suggest remediation.
""".strip()


# ── MCP session factory ────────────────────────────────────────────────────────

@asynccontextmanager
async def mcp_session(transport: str, mcp_url: str, cmd: str):
    if transport == "stdio":
        if not cmd:
            raise ValueError("--cmd is required for stdio transport")
        parts = shlex.split(cmd)
        params = StdioServerParameters(command=parts[0], args=parts[1:])
        logger.info("STDIO transport: %s", cmd)
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                yield session

    elif transport == "sse":
        url = mcp_url.rstrip("/") + "/sse"
        logger.info("SSE transport: %s", url)
        async with sse_client(url) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                yield session

    else:  # streamable (default)
        url = mcp_url.rstrip("/") + "/mcp"
        logger.info("Streamable HTTP transport: %s", url)
        async with streamablehttp_client(url) as (r, w, _):
            async with ClientSession(r, w) as session:
                await session.initialize()
                yield session


# ── Tool discovery ─────────────────────────────────────────────────────────────

async def discover_tools(session: ClientSession) -> list[dict]:
    """Fetch all tools from MCP server and convert to Anthropic tool schema."""
    result = await session.list_tools()
    tools  = []
    for t in result.tools:
        schema = t.inputSchema or {}
        tools.append({
            "name":        t.name,
            "description": t.description or "",
            "input_schema": {
                "type":       schema.get("type", "object"),
                "properties": schema.get("properties", {}),
                "required":   schema.get("required", []),
            },
        })
    logger.info("Discovered %d tools: %s", len(tools), [t["name"] for t in tools])
    return tools


# ── Tool execution ─────────────────────────────────────────────────────────────

async def call_tool(session: ClientSession, name: str, args: dict) -> str:
    logger.info("Calling tool %s with args %s", name, args)
    result = await session.call_tool(name, args)
    parts  = []
    for content in result.content or []:
        text = getattr(content, "text", None)
        if text:
            parts.append(text)
        else:
            parts.append(str(content))
    output = "\n".join(parts) if parts else "(no output)"
    logger.info("Tool %s returned: %s", name, output[:200])
    return output


# ── Natural language rule parser ───────────────────────────────────────────────

RULE_INTENTS = {
    "create_alert":    "Create a new alerting rule",
    "create_recording":"Create a new recording rule",
    "delete_rule":     "Delete an existing rule",
    "delete_group":    "Delete an entire rule group",
    "update_rule":     "Update/replace an existing rule",
    "query":           "Read-only query — list, show, export, validate",
    "unknown":         "Could not determine intent",
}

NL_PARSE_SYSTEM = """
You are an assistant that extracts structured rule management intents from
natural language descriptions. You always respond with valid JSON only —
no prose, no markdown fences, no explanation.

Output schema (all fields optional unless marked required):
{
  "intent": "<one of: create_alert | create_recording | delete_rule | delete_group | update_rule | query | unknown>",
  "confidence": 0.9,
  "namespace": "<string>",
  "group_name": "<string>",
  "rule_name": "<string>",
  "expr": "<PromQL expression>",
  "severity": "<info | warning | critical>",
  "for_duration": "<e.g. 5m, 1h>",
  "summary": "<one-line human annotation>",
  "description": "<longer annotation>",
  "record_name": "<recording metric name, level:metric:operation format>",
  "labels": {},
  "interval": "<e.g. 1m, 30s>",
  "threshold": "<numeric threshold from text>",
  "missing_fields": ["<fields needed but not provided>"],
  "ambiguities": ["<things that are unclear>"],
  "plain_summary": "<one sentence describing what the user wants>"
}
"""

NL_PARSE_PROMPT_TEMPLATE = """
Parse the following natural language request into a structured rule management intent.

Request: {request}

Current context (may be empty):
  Namespace: {namespace}
  Group:     {group}

Rules for PromQL generation:
- Use node_cpu_seconds_total for CPU metrics
- Use node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes for memory ratio
- Use rate() for counters, histogram_quantile(0.99,...) for p99 latency
- For percentages, compare as ratio (0.9 = 90%)
- Always include a sensible for duration (5m for warnings, 2m for critical)
"""


async def parse_rule_intent(
    client:    LLMBackend,
    request:   str,
    namespace: str = "",
    group:     str = "",
) -> dict:
    prompt = NL_PARSE_PROMPT_TEMPLATE.format(
        request=request, namespace=namespace, group=group
    )
    loop = asyncio.get_event_loop()
    response_obj = loop.run_until_complete(
        asyncio.get_event_loop().run_in_executor(
            None,
            lambda: client.chat(
                messages=[{"role": "user", "content": prompt}],
                tools=[],
                system_prompt=NL_PARSE_SYSTEM,
                max_tokens=1024,
            )
        )
    ) if not asyncio.get_event_loop().is_running() else None
    # Fallback for when already inside async context
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor() as pool:
        fut = pool.submit(client.chat,
            messages=[{"role": "user", "content": prompt}],
            tools=[],
            system_prompt=NL_PARSE_SYSTEM,
            max_tokens=1024,
        )
        response_obj = fut.result()
    raw = response_obj.text.strip()
    if raw.startswith("```"):
        raw = "\n".join(raw.splitlines()[1:])
    if raw.endswith("```"):
        raw = raw[: raw.rfind("```")]
    try:
        return json.loads(raw.strip())
    except json.JSONDecodeError as e:
        logger.error("Failed to parse NL intent JSON: %s\nRaw: %s", e, raw)
        return {"intent": "unknown", "confidence": 0.0, "plain_summary": request}


def _ask_missing(field: str, hint: str = "") -> str:
    prompt = f"  {YELLOW}?{RESET} {BOLD}{field}{RESET}"
    if hint:
        prompt += f" {DIM}({hint}){RESET}"
    prompt += ": "
    return input(prompt).strip()


def _confirm(prompt: str) -> bool:
    answer = input(f"  {YELLOW}?{RESET} {prompt} {DIM}[y/N]{RESET}: ").strip().lower()
    return answer in ("y", "yes")


def _show_parsed(parsed: dict):
    intent   = parsed.get("intent", "unknown")
    conf     = parsed.get("confidence", 0)
    summary  = parsed.get("plain_summary", "")
    conf_col = GREEN if conf >= 0.8 else YELLOW if conf >= 0.5 else RED

    print(f"\n  {BOLD}Understood:{RESET} {summary}")
    print(f"  {BOLD}Intent:{RESET}     {CYAN}{intent}{RESET}  "
          f"({conf_col}confidence: {int(conf * 100)}%{RESET})")

    fields = {
        "namespace": parsed.get("namespace"),
        "group":     parsed.get("group_name"),
        "rule name": parsed.get("rule_name") or parsed.get("record_name"),
        "expr":      parsed.get("expr"),
        "severity":  parsed.get("severity"),
        "for":       parsed.get("for_duration"),
        "summary":   parsed.get("summary"),
        "interval":  parsed.get("interval"),
    }
    print()
    for k, v in fields.items():
        if v:
            print(f"  {DIM}{k:<12}{RESET} {v}")

    missing = parsed.get("missing_fields", [])
    ambigu  = parsed.get("ambiguities", [])
    if missing:
        print(f"\n  {YELLOW}Missing:{RESET} {', '.join(missing)}")
    if ambigu:
        print(f"  {YELLOW}Unclear:{RESET}")
        for a in ambigu:
            print(f"    • {DIM}{a}{RESET}")
    print()


async def handle_nl_rule(
    client:  LLMBackend,
    session: ClientSession,
    tools:   list[dict],
    request: str,
    verbose: bool = False,
) -> str:
    print(f"\n{DIM}Parsing intent…{RESET}", flush=True)
    parsed = await parse_rule_intent(client, request)
    intent = parsed.get("intent", "unknown")

    if intent in ("query", "unknown"):
        return await run_agent_query(client, session, tools, request, verbose=verbose)

    _show_parsed(parsed)

    def get(field: str, hint: str = "") -> str:
        val = parsed.get(field, "")
        return (val.strip() if isinstance(val, str) and val.strip() else "") or _ask_missing(field, hint)

    namespace  = get("namespace",  "e.g. platform")
    group_name = get("group_name", "e.g. cpu-alerts")
    rule_name  = ""

    if intent in ("delete_rule", "update_rule", "create_alert", "create_recording"):
        rule_name = (
            parsed.get("rule_name") or
            parsed.get("record_name") or
            _ask_missing("rule name", "alert name or recording metric name")
        )

    expr = severity = for_dur = summary = description = record_name = interval = ""

    if intent in ("create_alert", "update_rule"):
        expr        = get("expr",     "PromQL expression")
        severity    = parsed.get("severity")     or _ask_missing("severity",    "info/warning/critical")
        for_dur     = parsed.get("for_duration") or _ask_missing("for",         "e.g. 5m")
        summary     = parsed.get("summary")      or _ask_missing("summary",     "one-line description")
        description = parsed.get("description",  "")

    if intent == "create_recording":
        expr        = get("expr", "PromQL aggregation expression")
        record_name = parsed.get("record_name") or _ask_missing("record_name", "level:metric:operation")
        interval    = parsed.get("interval", "1m")

    print_divider()
    action_map = {
        "create_alert":     f"create alerting rule  '{rule_name}'  in {namespace}/{group_name}",
        "create_recording": f"create recording rule '{record_name}' in {namespace}/{group_name}",
        "delete_rule":      f"DELETE rule '{rule_name}' from {namespace}/{group_name}",
        "delete_group":     f"DELETE entire group '{group_name}' from namespace '{namespace}'",
        "update_rule":      f"update rule '{rule_name}' in {namespace}/{group_name}",
    }
    action_label = action_map.get(intent, intent)
    is_destructive = intent in ("delete_rule", "delete_group")
    colour = RED if is_destructive else CYAN
    print(f"  {BOLD}Action:{RESET} {colour}{action_label}{RESET}\n")

    if not _confirm("Proceed?"):
        return "Cancelled — no changes made."

    if intent == "create_alert":
        agent_query = (
            f"Create an alerting rule with these exact parameters:\n"
            f"  namespace:    {namespace}\n"
            f"  group_name:   {group_name}\n"
            f"  alert_name:   {rule_name}\n"
            f"  expr:         {expr}\n"
            f"  severity:     {severity}\n"
            f"  for_duration: {for_dur}\n"
            f"  summary:      {summary}\n"
            f"  description:  {description or '(none)'}\n\n"
            f"Validate the PromQL first, then add the rule, then confirm by fetching the group."
        )
    elif intent == "create_recording":
        agent_query = (
            f"Create a recording rule with these exact parameters:\n"
            f"  namespace:   {namespace}\n"
            f"  group_name:  {group_name}\n"
            f"  record_name: {record_name}\n"
            f"  expr:        {expr}\n"
            f"  interval:    {interval}\n\n"
            f"Validate the PromQL first, then add the rule, then confirm by fetching the group."
        )
    elif intent == "delete_rule":
        agent_query = (
            f"Delete the rule named '{rule_name}' from group '{group_name}' "
            f"in namespace '{namespace}'. Then confirm by fetching the group."
        )
    elif intent == "delete_group":
        agent_query = (
            f"Delete the entire rule group '{group_name}' from namespace '{namespace}'."
        )
    elif intent == "update_rule":
        agent_query = (
            f"Update the alerting rule '{rule_name}' in group '{group_name}' "
            f"namespace '{namespace}' with these new values:\n"
            f"  expr:         {expr}\n"
            f"  severity:     {severity}\n"
            f"  for_duration: {for_dur}\n"
            f"  summary:      {summary}\n\n"
            f"Validate PromQL first, then update, then confirm by fetching the group."
        )
    else:
        agent_query = request

    logger.info("NL rule intent=%s agent_query=%s", intent, agent_query[:200])
    return await run_agent_query(client, session, tools, agent_query, verbose=verbose)


# ── UI helpers ─────────────────────────────────────────────────────────────────

def print_banner():
    print(f"""
{BOLD}{CYAN}╔══════════════════════════════════════════════════════╗
║         Cortex Rules AI Agent                        ║
║         Powered by Claude + MCP                      ║
╚══════════════════════════════════════════════════════╝{RESET}
{DIM}Type your request, or 'help' / 'quit' to exit.{RESET}
""")


def print_divider(char="─", width=56):
    print(f"{DIM}{char * width}{RESET}")


def print_thinking(text: str):
    wrapped = textwrap.fill(text.strip(), width=72, initial_indent="  ", subsequent_indent="  ")
    print(f"{DIM}{YELLOW}💭 thinking…{RESET}\n{DIM}{wrapped}{RESET}")


def print_tool_call(name: str, args: dict):
    args_str = json.dumps(args, indent=2) if args else "{}"
    print(f"\n{MAGENTA}{BOLD}⚙  {name}{RESET}")
    if args:
        for line in args_str.splitlines():
            print(f"   {DIM}{line}{RESET}")


def print_tool_result(result: str, name: str):
    lines = result.strip().splitlines()
    preview = lines[:8]
    overflow = len(lines) - 8
    for line in preview:
        print(f"   {GREEN}{line}{RESET}")
    if overflow > 0:
        print(f"   {DIM}… (+{overflow} more lines){RESET}")


def print_assistant(text: str):
    print(f"\n{BOLD}Agent:{RESET} ", end="")
    # Print with word-wrap preserving blank lines
    paragraphs = text.strip().split("\n\n")
    for i, para in enumerate(paragraphs):
        if i > 0:
            print()
        # Preserve code blocks as-is
        if para.strip().startswith("```"):
            print(f"\n{CYAN}{para}{RESET}")
        else:
            wrapped = textwrap.fill(para, width=76, subsequent_indent="       ")
            print(wrapped)
    print()


def print_error(msg: str):
    print(f"\n{RED}✘ {msg}{RESET}\n")


def print_iteration(i: int, max_i: int):
    print(f"\n{DIM}── step {i}/{max_i} ──────────────────────────────{RESET}")


# ── Agentic loop ───────────────────────────────────────────────────────────────

async def run_agent_query(
    client:    LLMBackend,
    session:   ClientSession,
    tools:     list[dict],
    query:     str,
    max_iter:  int = DEFAULT_MAX_ITERATIONS,
    verbose:   bool = False,
) -> str:
    """
    Run a single query through the agentic loop using any LLMBackend.
    Returns the final text response.
    """
    messages: list[dict] = [make_user_message(query)]
    final_response = ""
    iteration = 0

    while iteration < max_iter:
        iteration += 1
        if verbose:
            print_iteration(iteration, max_iter)

        logger.info("Agent iteration %d, messages=%d", iteration, len(messages))

        # run in executor so async loop is not blocked by sync LLM call
        loop = asyncio.get_event_loop()
        response = await loop.run_in_executor(
            None,
            lambda: client.chat(
                messages=messages,
                tools=tools,
                system_prompt=SYSTEM_PROMPT,
                max_tokens=4096,
            )
        )

        logger.info("stop_reason=%s tool_calls=%d", response.stop_reason, len(response.tool_calls))

        if response.text.strip():
            if verbose:
                print_thinking(response.text)
            final_response = response.text

        # Append assistant turn using normalised helper
        messages.append(make_assistant_message(response.text, response.tool_calls))

        if not response.has_tool_calls:
            break

        # Execute tool calls and collect results
        results = []
        for tc in response.tool_calls:
            print_tool_call(tc["name"], tc["input"])
            try:
                result = await call_tool(session, tc["name"], tc["input"])
            except Exception as e:
                result = f"ERROR: {e}"
                logger.exception("Tool call failed: %s", tc["name"])
            print_tool_result(result, tc["name"])
            results.append(result)

        messages.append(make_tool_result_message(response.tool_calls, results))

    if iteration >= max_iter:
        final_response += f"\n\n_(reached max iterations: {max_iter})_"

    return final_response


# ── Interactive REPL ───────────────────────────────────────────────────────────

HELP_TEXT = f"""
{BOLD}Available commands:{RESET}
  {CYAN}help{RESET}           Show this help
  {CYAN}tools{RESET}          List all available MCP tools
  {CYAN}quit / exit{RESET}    Exit the agent
  {CYAN}verbose{RESET}        Toggle verbose mode (show thinking steps)
  {CYAN}<any text>{RESET}     Send a query to the agent

{BOLD}Example queries:{RESET}
  • List all namespaces and their rule groups
  • Show all currently firing alerts
  • Add a high CPU alert to namespace 'platform'
  • Validate this PromQL: rate(http_requests_total[5m]) > 0.1
  • Export all rules as YAML
  • Review the rules in namespace 'platform' for gaps
  • Create SLO rules for the 'checkout' service with 99.9% availability target
  • Delete the rule 'StaleMetrics' from group 'housekeeping' in namespace 'ops'
"""


async def repl(
    client:   LLMBackend,
    session:  ClientSession,
    tools:    list[dict],
    max_iter: int,
):
    print_banner()
    verbose = False

    print(f"{DIM}Connected to MCP server — {len(tools)} tool(s) available.{RESET}")
    print(f"{DIM}Type 'tools' to see them or 'help' for usage examples.{RESET}\n")

    while True:
        try:
            query = input(f"{BOLD}{BLUE}You:{RESET} ").strip()
        except (EOFError, KeyboardInterrupt):
            print(f"\n{DIM}Goodbye.{RESET}")
            break

        if not query:
            continue

        if query.lower() in ("quit", "exit", "q"):
            print(f"{DIM}Goodbye.{RESET}")
            break

        if query.lower() == "help":
            print(HELP_TEXT)
            continue

        if query.lower() == "verbose":
            verbose = not verbose
            print(f"{DIM}Verbose mode: {'ON' if verbose else 'OFF'}{RESET}\n")
            continue

        if query.lower() == "tools":
            print(f"\n{BOLD}Available tools ({len(tools)}):{RESET}")
            for t in tools:
                desc = t["description"].split(".")[0]  # first sentence
                print(f"  {CYAN}•{RESET} {BOLD}{t['name']}{RESET}  {DIM}{desc}{RESET}")
            print()

        RULE_KEYWORDS = (
            "add ", "create ", "make ", "define ", "set up ",
            "delete ", "remove ", "drop ",
            "update ", "change ", "modify ", "edit ",
            "alert ", "alerting ", "recording ", "record ",
        )
        use_nl = any(query.lower().startswith(kw) or f" {kw}" in query.lower()
                     for kw in RULE_KEYWORDS)

        print_divider()
        try:
            if use_nl:
                answer = await handle_nl_rule(
                    client, session, tools, query, verbose=verbose
                )
            else:
                answer = await run_agent_query(
                    client, session, tools, query,
                    max_iter=max_iter,
                    verbose=verbose,
                )
            print_assistant(answer)
            print_assistant(answer)
        except anthropic.APIError as e:
            print_error(f"Anthropic API error: {e}")
        except Exception as e:
            logger.exception("Unexpected error during query")
            print_error(f"Unexpected error: {e}")
        print_divider()


# ── Entry point ────────────────────────────────────────────────────────────────

async def main():
    parser = argparse.ArgumentParser(
        description="Cortex Rules AI Agent — Claude + MCP",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--mcp-url",   default=DEFAULT_MCP_URL,  help="MCP server base URL")
    parser.add_argument("--transport", default=os.environ.get("MCP_TRANSPORT", "streamable"),
                        choices=["streamable", "sse", "stdio"])
    parser.add_argument("--cmd",       default=os.environ.get("MCP_CMD", ""),
                        help="Command to spawn MCP server (stdio transport)")
    parser.add_argument("--model",     default=DEFAULT_MODEL,    help="Model override (backend-specific)")
    parser.add_argument("--backend",   default=os.environ.get("LLM_BACKEND", "anthropic"),
                        choices=["anthropic", "ollama", "openai_compat"],
                        help="LLM backend to use")
    parser.add_argument("--max-iter",  default=DEFAULT_MAX_ITERATIONS, type=int,
                        help="Max agentic loop iterations per query")
    parser.add_argument("-q", "--query", default="",
                        help="Run a single query and exit (non-interactive mode)")
    parser.add_argument("--verbose",   action="store_true",
                        help="Show thinking steps and all iterations")
    args = parser.parse_args()

    os.environ["LLM_BACKEND"] = args.backend

    # Instantiate the LLM backend — validates config early
    try:
        client = LLMBackend.from_env()
        backend_name = type(client).__name__
        print(f"{DIM}LLM backend: {backend_name}{RESET}", flush=True)
    except Exception as e:
        print_error(f"Failed to initialise LLM backend: {e}")
        sys.exit(1)

    print(f"{DIM}Connecting to MCP server ({args.transport}) …{RESET}", flush=True)
    try:
        async with mcp_session(args.transport, args.mcp_url, args.cmd) as session:
            tools = await discover_tools(session)

            if args.query:
                # ── Single-shot mode ──────────────────────────────────────────
                print_divider()
                print(f"{BOLD}{BLUE}Query:{RESET} {args.query}")
                print_divider()
                answer = await run_agent_query(
                    client, session, tools, args.query,
                    max_iter=args.max_iter,
                    verbose=args.verbose,
                )
                print_assistant(answer)
                print_divider()
            else:
                # ── Interactive REPL ──────────────────────────────────────────
                await repl(client, session, tools, max_iter=args.max_iter)

    except KeyboardInterrupt:
        print(f"\n{DIM}Interrupted.{RESET}")
    except Exception as e:
        print_error(f"Failed to connect to MCP server: {e}")
        print(f"{DIM}Is the server running at {args.mcp_url}?{RESET}")
        if args.verbose:
            import traceback
            traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())