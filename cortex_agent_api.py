#!/usr/bin/env python3
"""
Cortex Rules Agent — REST API + SSE streaming server
=====================================================
Exposes the agent over HTTP so a web page can chat with it.

Endpoints:
  POST /api/chat/stream          Stream an agent response (SSE)
  POST /api/chat                 Single-shot (non-streaming) response
  GET  /api/sessions             List active sessions
  DELETE /api/sessions/{id}      Clear a session's history
  GET  /api/tools                List available MCP tools
  GET  /api/status               Health / config status
  GET  /                         Serve the web UI (index.html)

Run:
  python api.py
  python api.py --port 9000 --mcp-url http://my-cortex-mcp:8000
"""

import os
import sys
import json
import uuid
import asyncio
import logging
import argparse
from typing import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime

import anthropic
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse, HTMLResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# Import agent core — same directory
sys.path.insert(0, os.path.dirname(__file__))
from cortext_agent_with_parser import (
    mcp_session, discover_tools, call_tool,
    parse_rule_intent, run_agent_query,
    SYSTEM_PROMPT, DEFAULT_MODEL, DEFAULT_MAX_ITERATIONS,
    NL_PARSE_SYSTEM, NL_PARSE_PROMPT_TEMPLATE,
)

# ── Logging ────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler("cortex_api.log"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("cortex-api")

# ── Config ─────────────────────────────────────────────────────────────────────
MCP_URL       = os.environ.get("MCP_URL",       "http://localhost:8000")
MCP_TRANSPORT = os.environ.get("MCP_TRANSPORT", "streamable")
MCP_CMD       = os.environ.get("MCP_CMD",       "")
API_PORT      = int(os.environ.get("API_PORT",  "9000"))

RULE_KEYWORDS = (
    "add ", "create ", "make ", "define ", "set up ",
    "delete ", "remove ", "drop ",
    "update ", "change ", "modify ", "edit ",
    "alert ", "alerting ", "recording ", "record ",
)

# ── Global shared state ────────────────────────────────────────────────────────
# MCP session and tools are initialised once at startup and shared across requests.
_mcp_session_ctx = None   # the async context manager
_mcp_session     = None   # the live ClientSession
_tools: list[dict] = []
_anthropic_client: anthropic.Anthropic | None = None

# Per-session conversation history: {session_id: [messages]}
_conversations: dict[str, list[dict]] = {}


# ── App lifecycle ──────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _mcp_session, _tools, _anthropic_client, _mcp_session_ctx

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        logger.error("ANTHROPIC_API_KEY not set — agent will not work.")
    _anthropic_client = anthropic.Anthropic(api_key=api_key)

    logger.info("Connecting to MCP server (%s) at %s …", MCP_TRANSPORT, MCP_URL)
    try:
        _mcp_session_ctx = mcp_session(MCP_TRANSPORT, MCP_URL, MCP_CMD)
        _mcp_session = await _mcp_session_ctx.__aenter__()
        _tools = await discover_tools(_mcp_session)
        logger.info("Connected — %d tools discovered", len(_tools))
    except Exception as e:
        logger.error("Failed to connect to MCP server: %s", e)

    yield  # app runs here

    if _mcp_session_ctx:
        try:
            await _mcp_session_ctx.__aexit__(None, None, None)
        except Exception:
            pass


app = FastAPI(title="Cortex Rules Agent API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Request / Response models ──────────────────────────────────────────────────

class ChatRequest(BaseModel):
    message:    str
    session_id: str = ""        # empty = auto-generate
    max_iter:   int = DEFAULT_MAX_ITERATIONS


class ChatResponse(BaseModel):
    session_id: str
    answer:     str
    tool_calls: list[dict] = []


# ── Agent streaming loop ───────────────────────────────────────────────────────

async def agent_stream(
    message:    str,
    session_id: str,
    max_iter:   int,
) -> AsyncGenerator[str, None]:
    """
    Run the agentic loop and yield SSE-formatted events:

      data: {"type": "intent", "parsed": {...}}          — NL parse result
      data: {"type": "token", "text": "..."}             — text token
      data: {"type": "tool_call", "name": "...", "args": {...}}
      data: {"type": "tool_result", "name": "...", "result": "..."}
      data: {"type": "done", "session_id": "..."}
      data: {"type": "error", "message": "..."}
    """

    def sse(payload: dict) -> str:
        return f"data: {json.dumps(payload)}\n\n"

    if not _anthropic_client or not _mcp_session:
        yield sse({"type": "error", "message": "Agent not ready — check server logs."})
        return

    # Initialise or resume conversation
    if session_id not in _conversations:
        _conversations[session_id] = []
    history = _conversations[session_id]

    # NL intent parsing for rule manipulation
    is_rule_op = any(message.lower().startswith(kw) or f" {kw}" in message.lower()
                     for kw in RULE_KEYWORDS)

    if is_rule_op:
        try:
            parsed = await parse_rule_intent(_anthropic_client, message)
            yield sse({"type": "intent", "parsed": parsed})
        except Exception as e:
            logger.warning("Intent parse failed: %s", e)

    # Build agent query — if it's a confirmed rule op, enrich the prompt
    agent_query = message

    # Add user message to history
    history.append({"role": "user", "content": agent_query})

    tool_calls_log: list[dict] = []
    final_text = ""
    iteration  = 0

    try:
        while iteration < max_iter:
            iteration += 1
            logger.info("Session %s iter %d", session_id, iteration)

            response = _anthropic_client.messages.create(
                model=DEFAULT_MODEL,
                max_tokens=4096,
                system=SYSTEM_PROMPT,
                tools=_tools,
                messages=history,
            )

            assistant_parts = []
            tool_uses       = []

            for block in response.content:
                if block.type == "text" and block.text.strip():
                    final_text = block.text
                    # Stream text token by token (word-level for SSE)
                    for word in block.text.split(" "):
                        yield sse({"type": "token", "text": word + " "})
                        await asyncio.sleep(0)  # yield control to event loop

                    assistant_parts.append({"type": "text", "text": block.text})

                elif block.type == "tool_use":
                    tool_uses.append(block)
                    assistant_parts.append({
                        "type": "tool_use",
                        "id":   block.id,
                        "name": block.name,
                        "input": block.input,
                    })

            history.append({"role": "assistant", "content": assistant_parts})

            if response.stop_reason == "end_turn" or not tool_uses:
                break

            # Execute tool calls
            tool_results = []
            for tu in tool_uses:
                yield sse({"type": "tool_call", "name": tu.name, "args": tu.input})
                try:
                    result = await call_tool(_mcp_session, tu.name, tu.input)
                except Exception as e:
                    result = f"ERROR: {e}"
                    logger.exception("Tool call failed: %s", tu.name)

                yield sse({"type": "tool_result", "name": tu.name, "result": result})
                tool_calls_log.append({"name": tu.name, "args": tu.input, "result": result})
                tool_results.append({
                    "type":        "tool_result",
                    "tool_use_id": tu.id,
                    "content":     result,
                })

            history.append({"role": "user", "content": tool_results})

        # Persist updated history (cap at 40 messages to avoid context bloat)
        _conversations[session_id] = history[-40:]

        yield sse({"type": "done", "session_id": session_id, "tool_count": len(tool_calls_log)})

    except anthropic.APIError as e:
        logger.error("Anthropic API error: %s", e)
        yield sse({"type": "error", "message": f"API error: {e}"})
    except Exception as e:
        logger.exception("Unexpected error in agent loop")
        yield sse({"type": "error", "message": str(e)})


# ── API routes ─────────────────────────────────────────────────────────────────

@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest):
    """Stream agent response as Server-Sent Events."""
    session_id = req.session_id or str(uuid.uuid4())
    return StreamingResponse(
        agent_stream(req.message, session_id, req.max_iter),
        media_type="text/event-stream",
        headers={
            "Cache-Control":    "no-cache",
            "X-Accel-Buffering": "no",   # disable nginx buffering
            "X-Session-Id":     session_id,
        },
    )


@app.post("/api/chat", response_model=ChatResponse)
async def chat(req: ChatRequest):
    """Non-streaming chat — accumulates the full response before returning."""
    session_id  = req.session_id or str(uuid.uuid4())
    full_text   = []
    tool_calls  = []

    async for event in agent_stream(req.message, session_id, req.max_iter):
        if not event.startswith("data: "):
            continue
        try:
            payload = json.loads(event[6:])
        except Exception:
            continue

        if payload["type"] == "token":
            full_text.append(payload["text"])
        elif payload["type"] == "tool_call":
            tool_calls.append({"name": payload["name"], "args": payload.get("args", {})})
        elif payload["type"] == "error":
            raise HTTPException(status_code=500, detail=payload["message"])

    return ChatResponse(
        session_id=session_id,
        answer="".join(full_text).strip(),
        tool_calls=tool_calls,
    )


@app.get("/api/sessions")
async def list_sessions():
    return {
        "sessions": [
            {
                "id":       sid,
                "messages": len(msgs),
                "preview":  msgs[-1]["content"][:80] if msgs else "",
            }
            for sid, msgs in _conversations.items()
        ]
    }


@app.delete("/api/sessions/{session_id}")
async def clear_session(session_id: str):
    if session_id in _conversations:
        del _conversations[session_id]
    return {"cleared": session_id}


@app.get("/api/tools")
async def list_tools():
    return {"tools": _tools, "count": len(_tools)}


@app.get("/api/status")
async def status():
    return {
        "status":    "ok" if _mcp_session else "degraded",
        "mcp_url":   MCP_URL,
        "transport": MCP_TRANSPORT,
        "tools":     len(_tools),
        "sessions":  len(_conversations),
        "model":     DEFAULT_MODEL,
        "time":      datetime.utcnow().isoformat() + "Z",
    }


@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    ui_path = os.path.join(os.path.dirname(__file__), "index.html")
    if os.path.exists(ui_path):
        with open(ui_path) as f:
            return HTMLResponse(f.read())
    return HTMLResponse("<h1>UI not found — place index.html next to api.py</h1>", status_code=404)


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser(description="Cortex Rules Agent — API server")
    parser.add_argument("--host",      default="0.0.0.0")
    parser.add_argument("--port",      default=API_PORT, type=int)
    parser.add_argument("--mcp-url",   default=MCP_URL)
    parser.add_argument("--transport", default=MCP_TRANSPORT, choices=["streamable", "sse", "stdio"])
    parser.add_argument("--cmd",       default=MCP_CMD)
    parser.add_argument("--reload",    action="store_true")
    args = parser.parse_args()

    # Propagate CLI args to env so lifespan picks them up
    os.environ["MCP_URL"]       = args.mcp_url
    os.environ["MCP_TRANSPORT"] = args.transport
    os.environ["MCP_CMD"]       = args.cmd

    logger.info("Starting Cortex Agent API on http://%s:%d", args.host, args.port)
    uvicorn.run("cortex_agent_api:app", host=args.host, port=args.port, reload=args.reload)