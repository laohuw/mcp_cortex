"""
llm_backend.py — pluggable LLM backend for the Cortex Rules Agent
==================================================================
Abstracts over:
  - Anthropic Claude  (default)
  - Ollama            (local, OpenAI-compatible endpoint)
  - LM Studio         (local, OpenAI-compatible endpoint)
  - Any OpenAI-compatible server (vLLM, llama.cpp server, etc.)

Set the backend via the LLM_BACKEND environment variable:
  LLM_BACKEND=anthropic   (default)
  LLM_BACKEND=ollama
  LLM_BACKEND=openai_compat   (LM Studio, vLLM, llama.cpp, etc.)

The rest of the agent code calls LLMBackend.chat() with the same
message/tool format regardless of which backend is active.
"""

from __future__ import annotations
import os
import json
import logging
from abc import ABC, abstractmethod
from typing import Any

logger = logging.getLogger("cortex-agent.llm")

# ── Shared response model ──────────────────────────────────────────────────────

class LLMMessage:
    """Normalised response from any backend."""
    def __init__(
        self,
        text:        str        = "",
        tool_calls:  list[dict] = None,   # [{"id","name","input"}]
        stop_reason: str        = "end_turn",
    ):
        self.text        = text
        self.tool_calls  = tool_calls or []
        self.stop_reason = stop_reason   # "end_turn" | "tool_use"

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


# ── Tool schema converters ─────────────────────────────────────────────────────

def anthropic_to_openai_tools(tools: list[dict]) -> list[dict]:
    """Convert Anthropic tool schema → OpenAI function-call schema."""
    return [
        {
            "type": "function",
            "function": {
                "name":        t["name"],
                "description": t.get("description", ""),
                "parameters":  t.get("input_schema", {"type": "object", "properties": {}}),
            },
        }
        for t in tools
    ]


def openai_to_anthropic_history(messages: list[dict]) -> list[dict]:
    """
    Convert an OpenAI-style history (with tool roles) back to Anthropic format.
    Used when the history was built for Anthropic but needs to be replayed
    against an OpenAI-compat backend.
    """
    converted = []
    for msg in messages:
        role    = msg.get("role")
        content = msg.get("content")

        if role == "user":
            if isinstance(content, list):
                # Anthropic tool_result blocks → OpenAI tool messages
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        converted.append({
                            "role":         "tool",
                            "tool_call_id": block["tool_use_id"],
                            "content":      block["content"],
                        })
            else:
                converted.append({"role": "user", "content": content})

        elif role == "assistant":
            if isinstance(content, list):
                text_parts  = []
                tool_calls  = []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "text":
                            text_parts.append(block["text"])
                        elif block.get("type") == "tool_use":
                            tool_calls.append({
                                "id":   block["id"],
                                "type": "function",
                                "function": {
                                    "name":      block["name"],
                                    "arguments": json.dumps(block["input"]),
                                },
                            })
                oai_msg: dict = {"role": "assistant", "content": " ".join(text_parts) or None}
                if tool_calls:
                    oai_msg["tool_calls"] = tool_calls
                converted.append(oai_msg)
            else:
                converted.append({"role": "assistant", "content": content})
        else:
            converted.append(msg)

    return converted


# ── Abstract base ──────────────────────────────────────────────────────────────

class LLMBackend(ABC):
    """All backends implement this single method."""

    @abstractmethod
    def chat(
        self,
        messages:      list[dict],
        tools:         list[dict],   # Anthropic tool schema
        system_prompt: str = "",
        max_tokens:    int = 4096,
    ) -> LLMMessage:
        ...

    @classmethod
    def from_env(cls) -> "LLMBackend":
        backend = os.environ.get("LLM_BACKEND", "anthropic").lower()
        if backend == "anthropic":
            return AnthropicBackend()
        elif backend == "ollama":
            return OllamaBackend()
        elif backend in ("openai_compat", "lmstudio", "vllm", "llamacpp"):
            return OpenAICompatBackend()
        else:
            raise ValueError(f"Unknown LLM_BACKEND: {backend!r}. "
                             "Use: anthropic | ollama | openai_compat")


# ── Anthropic backend ──────────────────────────────────────────────────────────

class AnthropicBackend(LLMBackend):
    """
    Uses the official Anthropic SDK.
    Env vars: ANTHROPIC_API_KEY
    """

    def __init__(self):
        import anthropic
        self.client = anthropic.Anthropic(
            api_key=os.environ.get("ANTHROPIC_API_KEY", "")
        )
        self.model = os.environ.get(
            "ANTHROPIC_MODEL", "claude-sonnet-4-20250514"
        )
        logger.info("AnthropicBackend: model=%s", self.model)

    def chat(self, messages, tools, system_prompt="", max_tokens=4096) -> LLMMessage:
        response = self.client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=system_prompt,
            tools=tools,
            messages=messages,
        )

        text       = ""
        tool_calls = []
        for block in response.content:
            if block.type == "text":
                text = block.text
            elif block.type == "tool_use":
                tool_calls.append({
                    "id":    block.id,
                    "name":  block.name,
                    "input": block.input,
                })

        stop = "tool_use" if tool_calls else "end_turn"
        return LLMMessage(text=text, tool_calls=tool_calls, stop_reason=stop)


# ── Ollama backend ─────────────────────────────────────────────────────────────

class OllamaBackend(LLMBackend):
    """
    Uses Ollama's OpenAI-compatible endpoint.
    Env vars:
      OLLAMA_BASE_URL  (default: http://localhost:11434)
      OLLAMA_MODEL     (default: qwen2.5:14b)

    Recommended tool-capable models:
      ollama pull qwen2.5:14b      ← best tool calling, 14B
      ollama pull llama3.1:8b      ← good, lighter
      ollama pull mistral:7b       ← decent, very fast
      ollama pull qwen2.5:7b       ← fast, reasonable quality
    """

    def __init__(self):
        from openai import OpenAI
        base_url  = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")
        self.model = os.environ.get("OLLAMA_MODEL", "qwen2.5:14b")
        self.client = OpenAI(
            base_url=f"{base_url.rstrip('/')}/v1",
            api_key="ollama",   # required by the client but ignored by Ollama
        )
        logger.info("OllamaBackend: base_url=%s model=%s", base_url, self.model)

    def chat(self, messages, tools, system_prompt="", max_tokens=4096) -> LLMMessage:
        oai_messages = []
        if system_prompt:
            oai_messages.append({"role": "system", "content": system_prompt})
        oai_messages += openai_to_anthropic_history(messages)

        oai_tools = anthropic_to_openai_tools(tools) if tools else None

        kwargs: dict[str, Any] = {
            "model":      self.model,
            "messages":   oai_messages,
            "max_tokens": max_tokens,
        }
        if oai_tools:
            kwargs["tools"] = oai_tools

        response = self.client.chat.completions.create(**kwargs)
        return _parse_openai_response(response)


# ── Generic OpenAI-compatible backend ─────────────────────────────────────────

class OpenAICompatBackend(LLMBackend):
    """
    Any server exposing an OpenAI-compatible /v1/chat/completions endpoint.
    Tested with: LM Studio, vLLM, llama.cpp server, Jan, GPT4All server.

    Env vars:
      OPENAI_COMPAT_BASE_URL   e.g. http://localhost:1234   (LM Studio default)
                               e.g. http://localhost:8080   (llama.cpp)
                               e.g. http://localhost:8000   (vLLM)
      OPENAI_COMPAT_API_KEY    API key if required (default: "local")
      OPENAI_COMPAT_MODEL      Model name (required for vLLM, optional for others)
    """

    def __init__(self):
        from openai import OpenAI
        base_url  = os.environ.get("OPENAI_COMPAT_BASE_URL", "http://localhost:1234")
        api_key   = os.environ.get("OPENAI_COMPAT_API_KEY",  "local")
        self.model = os.environ.get("OPENAI_COMPAT_MODEL",   "local-model")
        self.client = OpenAI(
            base_url=f"{base_url.rstrip('/')}/v1",
            api_key=api_key,
        )
        logger.info("OpenAICompatBackend: base_url=%s model=%s", base_url, self.model)

    def chat(self, messages, tools, system_prompt="", max_tokens=4096) -> LLMMessage:
        oai_messages = []
        if system_prompt:
            oai_messages.append({"role": "system", "content": system_prompt})
        oai_messages += openai_to_anthropic_history(messages)

        oai_tools = anthropic_to_openai_tools(tools) if tools else None

        kwargs: dict[str, Any] = {
            "model":      self.model,
            "messages":   oai_messages,
            "max_tokens": max_tokens,
        }
        if oai_tools:
            kwargs["tools"]       = oai_tools
            kwargs["tool_choice"] = "auto"

        response = self.client.chat.completions.create(**kwargs)
        return _parse_openai_response(response)


# ── OpenAI response parser (shared by Ollama + OpenAICompat) ──────────────────

def _parse_openai_response(response) -> LLMMessage:
    """Parse an openai.ChatCompletion into a normalised LLMMessage."""
    choice  = response.choices[0]
    message = choice.message
    text    = message.content or ""

    tool_calls = []
    for tc in getattr(message, "tool_calls", None) or []:
        try:
            args = json.loads(tc.function.arguments)
        except (json.JSONDecodeError, AttributeError):
            args = {}
        tool_calls.append({
            "id":    tc.id,
            "name":  tc.function.name,
            "input": args,
        })

    stop = "tool_use" if tool_calls else "end_turn"
    return LLMMessage(text=text, tool_calls=tool_calls, stop_reason=stop)


# ── History builders ───────────────────────────────────────────────────────────
# These produce the Anthropic-style message list used throughout the agent.
# The backends convert internally as needed.

def make_user_message(content: str) -> dict:
    return {"role": "user", "content": content}

def make_assistant_message(text: str, tool_uses: list[dict]) -> dict:
    parts = []
    if text:
        parts.append({"type": "text", "text": text})
    for tu in tool_uses:
        parts.append({
            "type":  "tool_use",
            "id":    tu["id"],
            "name":  tu["name"],
            "input": tu["input"],
        })
    return {"role": "assistant", "content": parts}

def make_tool_result_message(tool_calls: list[dict], results: list[str]) -> dict:
    return {
        "role": "user",
        "content": [
            {
                "type":        "tool_result",
                "tool_use_id": tc["id"],
                "content":     result,
            }
            for tc, result in zip(tool_calls, results)
        ],
    }