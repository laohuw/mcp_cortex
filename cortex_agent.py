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

import anthropic
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client, StdioServerParameters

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
DEFAULT_MODEL         = os.environ.get("AGENT_MODEL", "claude-sonnet-4-20250514")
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
    client:    anthropic.Anthropic,
    session:   ClientSession,
    tools:     list[dict],
    query:     str,
    max_iter:  int = DEFAULT_MAX_ITERATIONS,
    verbose:   bool = False,
) -> str:
    """
    Run a single query through the agentic loop.
    Returns the final text response from Claude.
    """
    messages: list[dict] = [{"role": "user", "content": query}]
    final_response = ""
    iteration = 0

    while iteration < max_iter:
        iteration += 1
        if verbose:
            print_iteration(iteration, max_iter)

        logger.info("Agent iteration %d, messages=%d", iteration, len(messages))

        response = client.messages.create(
            model=DEFAULT_MODEL,
            max_tokens=4096,
            system=SYSTEM_PROMPT,
            tools=tools,
            messages=messages,
        )

        logger.info("stop_reason=%s content_blocks=%d", response.stop_reason, len(response.content))

        # Collect assistant message content
        assistant_parts = []
        tool_uses       = []

        for block in response.content:
            if block.type == "text":
                if block.text.strip():
                    if verbose:
                        print_thinking(block.text)
                    assistant_parts.append({"type": "text", "text": block.text})
                    final_response = block.text  # keep latest text

            elif block.type == "tool_use":
                tool_uses.append(block)
                assistant_parts.append({
                    "type":  "tool_use",
                    "id":    block.id,
                    "name":  block.name,
                    "input": block.input,
                })

        # Append assistant turn
        messages.append({"role": "assistant", "content": assistant_parts})

        # If no tool calls — we're done
        if response.stop_reason == "end_turn" or not tool_uses:
            break

        # Execute all tool calls and build tool_result turn
        tool_results = []
        for tu in tool_uses:
            print_tool_call(tu.name, tu.input)
            try:
                result = await call_tool(session, tu.name, tu.input)
            except Exception as e:
                result = f"ERROR: {e}"
                logger.exception("Tool call failed: %s", tu.name)
            print_tool_result(result, tu.name)
            tool_results.append({
                "type":        "tool_result",
                "tool_use_id": tu.id,
                "content":     result,
            })

        messages.append({"role": "user", "content": tool_results})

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
    client:   anthropic.Anthropic,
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
            continue

        print_divider()
        try:
            answer = await run_agent_query(
                client, session, tools, query,
                max_iter=max_iter,
                verbose=verbose,
            )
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
    parser.add_argument("--model",     default=DEFAULT_MODEL,    help="Claude model to use")
    parser.add_argument("--max-iter",  default=DEFAULT_MAX_ITERATIONS, type=int,
                        help="Max agentic loop iterations per query")
    parser.add_argument("-q", "--query", default="",
                        help="Run a single query and exit (non-interactive mode)")
    parser.add_argument("--verbose",   action="store_true",
                        help="Show thinking steps and all iterations")
    args = parser.parse_args()

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        print_error("ANTHROPIC_API_KEY environment variable is not set.")
        sys.exit(1)

    client = anthropic.Anthropic(api_key=api_key)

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