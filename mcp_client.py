#!/usr/bin/env python3
"""
MCP Server Tester
Tests tools, resources, and prompts against a running MCP server.
Supports STDIO, SSE, and Streamable HTTP transports.

Usage:
    # STDIO — launch the server as a subprocess
    python mcp_tester.py --transport stdio --cmd "java -jar target/my-server.jar"
    python mcp_tester.py --transport stdio --cmd "java -jar target/my-server.jar" --tool myTool --args '{"param": "value"}'

    # Extra JVM flags or env vars
    python mcp_tester.py --transport stdio --cmd "java" --cmd-args '-Dspring.ai.mcp.server.stdio=true -Dspring.main.web-application-type=none -Dlogging.pattern.console= -jar target/my-server.jar'

    # HTTP transports
    python mcp_tester.py --url http://localhost:8080 --transport streamable
    python mcp_tester.py --url http://localhost:8080 --transport sse
    python mcp_tester.py --url http://localhost:8080 --transport streamable --tool myTool --args '{"param": "value"}'
    python mcp_tester.py --url http://localhost:8080 --transport streamable --resource docs://handbook/onboarding
    python mcp_tester.py --url http://localhost:8080 --transport streamable --prompt summarize-text --args '{"text": "hello"}'
"""

import asyncio
import argparse
import json
import shlex
import sys
from contextlib import asynccontextmanager
from typing import Any

from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamablehttp_client
from mcp.client.stdio import stdio_client, StdioServerParameters


# ── ANSI colours ──────────────────────────────────────────────────────────────

GREEN  = "\033[92m"
RED    = "\033[91m"
YELLOW = "\033[93m"
CYAN   = "\033[96m"
BOLD   = "\033[1m"
DIM    = "\033[2m"
RESET  = "\033[0m"

def ok(msg):    print(f"  {GREEN}✔{RESET}  {msg}")
def fail(msg):  print(f"  {RED}✘{RESET}  {msg}")
def info(msg):  print(f"  {CYAN}→{RESET}  {msg}")
def warn(msg):  print(f"  {YELLOW}⚠{RESET}  {msg}")
def header(msg): print(f"\n{BOLD}{msg}{RESET}\n{'─' * 50}")
def dim(msg):   print(f"     {DIM}{msg}{RESET}")


# ── Transport factory ─────────────────────────────────────────────────────────

@asynccontextmanager
async def make_session(transport: str, url: str = "", cmd: str = "", cmd_args: str = ""):
    """Create an MCP ClientSession for the given transport type."""

    if transport == "stdio":
        if not cmd:
            raise ValueError("--cmd is required for stdio transport.")

        # Split the command into executable + arguments
        parts    = shlex.split(cmd)
        extra    = shlex.split(cmd_args) if cmd_args else []
        command  = parts[0]
        all_args = parts[1:] + extra

        info(f"Launching subprocess: {command} {' '.join(all_args)}")
        info("(server stdout/stderr will be captured; only MCP JSON goes over stdio)")

        params = StdioServerParameters(command=command, args=all_args)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session

    elif transport == "sse":
        sse_url = url.rstrip("/") + "/sse"
        info(f"Connecting via SSE → {sse_url}")
        async with sse_client(sse_url) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session

    elif transport == "streamable":
        mcp_url = url.rstrip("/") + "/mcp"
        info(f"Connecting via Streamable HTTP → {mcp_url}")
        async with streamablehttp_client(mcp_url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session

    else:
        raise ValueError(f"Unknown transport: {transport!r}. Use 'stdio', 'sse', or 'streamable'.")


# ── Individual test sections ───────────────────────────────────────────────────

async def test_server_info(session: ClientSession):
    header("SERVER INFO")
    info_obj = session.server_info if hasattr(session, "server_info") else None
    caps      = session.server_capabilities if hasattr(session, "server_capabilities") else None

    if info_obj:
        ok(f"Name:    {info_obj.name}")
        ok(f"Version: {info_obj.version}")
    else:
        warn("server_info not available on this session")

    if caps:
        ok(f"Capabilities:")
        dim(f"tools:      {bool(caps.tools)}")
        dim(f"resources:  {bool(caps.resources)}")
        dim(f"prompts:    {bool(caps.prompts)}")
        dim(f"logging:    {bool(caps.logging)}")
    else:
        warn("server_capabilities not available")


async def test_tools(session: ClientSession) -> list[str]:
    header("TOOLS")
    try:
        result = await session.list_tools()
        tools  = result.tools or []

        if not tools:
            warn("No tools registered on this server.")
            return []

        ok(f"Found {len(tools)} tool(s):")
        for t in tools:
            dim(f"• {t.name}")
            if t.description:
                dim(f"  {t.description}")
            if t.inputSchema and t.inputSchema.get("properties"):
                props = t.inputSchema["properties"]
                required = t.inputSchema.get("required", [])
                for p, meta in props.items():
                    req_marker = "*" if p in required else " "
                    dim(f"  [{req_marker}] {p}: {meta.get('type', '?')} — {meta.get('description', '')}")

        return [t.name for t in tools]

    except Exception as e:
        fail(f"list_tools failed: {e}")
        return []


async def call_tool(session: ClientSession, name: str, args: dict[str, Any]):
    header(f"CALL TOOL  →  {name}")
    info(f"Arguments: {json.dumps(args, indent=2) if args else '{}'}")
    try:
        result = await session.call_tool(name, args)
        if result.isError:
            fail("Tool returned an error:")
            for c in result.content or []:
                dim(getattr(c, "text", str(c)))
        else:
            ok("Tool call succeeded:")
            for c in result.content or []:
                text = getattr(c, "text", None)
                if text:
                    # pretty-print JSON responses
                    try:
                        parsed = json.loads(text)
                        dim(json.dumps(parsed, indent=4))
                    except Exception:
                        dim(text)
                else:
                    dim(str(c))
    except Exception as e:
        fail(f"call_tool failed: {e}")


async def test_resources(session: ClientSession) -> list[str]:
    header("RESOURCES")
    try:
        result = await session.list_resources()
        resources = result.resources or []

        if not resources:
            warn("No resources registered on this server.")
        else:
            ok(f"Found {len(resources)} resource(s):")
            for r in resources:
                dim(f"• [{r.mimeType or 'unknown'}] {r.uri}  —  {r.name}")

        # also list resource templates if any
        try:
            tmpl_result = await session.list_resource_templates()
            templates   = tmpl_result.resourceTemplates or []
            if templates:
                ok(f"Found {len(templates)} resource template(s):")
                for t in templates:
                    dim(f"• {t.uriTemplate}  —  {t.name}")
        except Exception:
            pass  # templates not supported

        return [r.uri for r in resources]

    except Exception as e:
        fail(f"list_resources failed: {e}")
        return []


async def read_resource(session: ClientSession, uri: str):
    header(f"READ RESOURCE  →  {uri}")
    try:
        result = await session.read_resource(uri)
        for content in result.contents or []:
            mime = getattr(content, "mimeType", "text/plain")
            text = getattr(content, "text", None)
            blob = getattr(content, "blob", None)

            ok(f"mimeType: {mime}")
            if text:
                try:
                    parsed = json.loads(text)
                    dim(json.dumps(parsed, indent=4))
                except Exception:
                    dim(text[:500] + ("..." if len(text) > 500 else ""))
            elif blob:
                dim(f"<binary blob, {len(blob)} bytes>")
            else:
                dim("<empty content>")
    except Exception as e:
        fail(f"read_resource failed: {e}")


async def test_prompts(session: ClientSession) -> list[str]:
    header("PROMPTS")
    try:
        result  = await session.list_prompts()
        prompts = result.prompts or []

        if not prompts:
            warn("No prompts registered on this server.")
            return []

        ok(f"Found {len(prompts)} prompt(s):")
        for p in prompts:
            dim(f"• {p.name}  —  {p.description or ''}")
            for arg in p.arguments or []:
                req = "*" if arg.required else " "
                dim(f"  [{req}] {arg.name}: {arg.description or ''}")

        return [p.name for p in prompts]

    except Exception as e:
        fail(f"list_prompts failed: {e}")
        return []


async def get_prompt(session: ClientSession, name: str, args: dict[str, Any]):
    header(f"GET PROMPT  →  {name}")
    info(f"Arguments: {json.dumps(args, indent=2) if args else '{}'}")
    try:
        result = await session.get_prompt(name, args)
        ok(f"Description: {result.description or '(none)'}")
        ok(f"Messages ({len(result.messages or [])}):")
        for i, msg in enumerate(result.messages or [], 1):
            role    = msg.role
            content = msg.content
            text    = getattr(content, "text", None)
            dim(f"  [{i}] role={role}")
            if text:
                dim(f"      {text[:300]}{'...' if len(text) > 300 else ''}")
    except Exception as e:
        fail(f"get_prompt failed: {e}")


# ── Full suite ────────────────────────────────────────────────────────────────

async def run_full_suite(session: ClientSession):
    """Run discovery across all capabilities."""
    await test_server_info(session)

    tool_names     = await test_tools(session)
    resource_uris  = await test_resources(session)
    prompt_names   = await test_prompts(session)

    print(f"\n{BOLD}{'═' * 50}{RESET}")
    print(f"{BOLD}SUMMARY{RESET}")
    print(f"{'═' * 50}")
    ok(f"Tools:     {len(tool_names)}")
    ok(f"Resources: {len(resource_uris)}")
    ok(f"Prompts:   {len(prompt_names)}")

    if tool_names:
        info(f"Run a tool:     --tool {tool_names[0]} --args '{{...}}'")
    if resource_uris:
        info(f"Read resource:  --resource {resource_uris[0]}")
    if prompt_names:
        info(f"Get prompt:     --prompt {prompt_names[0]} --args '{{...}}'")


# ── Entry point ───────────────────────────────────────────────────────────────

async def main():
    parser = argparse.ArgumentParser(
        description="Test a Spring AI MCP server",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--transport",  default="streamable", choices=["stdio", "sse", "streamable"], help="Transport type")

    # HTTP options
    parser.add_argument("--url",        default="http://localhost:8080", help="Base URL (for sse / streamable)")

    # STDIO options
    parser.add_argument("--cmd",        default="", help="Command to launch the server (for stdio). E.g. 'java -jar server.jar'")
    parser.add_argument("--cmd-args",   default="", help="Extra arguments appended to --cmd (stdio only)")

    # What to test
    parser.add_argument("--tool",       help="Call a specific tool by name")
    parser.add_argument("--resource",   help="Read a specific resource by URI")
    parser.add_argument("--prompt",     help="Fetch a specific prompt by name")
    parser.add_argument("--args",       default="{}", help="JSON arguments for tool/prompt call")

    args = parser.parse_args()

    try:
        call_args = json.loads(args.args)
    except json.JSONDecodeError as e:
        print(f"{RED}Invalid --args JSON: {e}{RESET}")
        sys.exit(1)

    print(f"\n{BOLD}MCP Server Tester{RESET}")
    print(f"{'═' * 50}")
    info(f"Transport: {args.transport}")
    if args.transport == "stdio":
        info(f"Command:   {args.cmd} {args.cmd_args}".strip())
    else:
        info(f"URL:       {args.url}")

    try:
        async with make_session(
            transport=args.transport,
            url=args.url,
            cmd=args.cmd,
            cmd_args=args.cmd_args,
        ) as session:

            # Targeted actions
            if args.tool:
                await call_tool(session, args.tool, call_args)

            elif args.resource:
                await read_resource(session, args.resource)

            elif args.prompt:
                await get_prompt(session, args.prompt, call_args)

            else:
                # No specific target — run full discovery suite
                await run_full_suite(session)

    except KeyboardInterrupt:
        print(f"\n{YELLOW}Interrupted.{RESET}")

    except Exception as e:
        print(f"\n{RED}Connection failed: {e}{RESET}")
        if args.transport == "stdio":
            print(f"{DIM}Is --cmd pointing to a valid executable jar/script?{RESET}")
            print(f"{DIM}Make sure the server has spring.main.banner-mode=off and logging.pattern.console= set.{RESET}")
        else:
            print(f"{DIM}Is the server running at {args.url}?{RESET}")
        sys.exit(1)

    print()


if __name__ == "__main__":
    asyncio.run(main())