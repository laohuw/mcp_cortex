# Cortex Rules MCP Server

A Python MCP server for managing Cortex observability rules (alerting and recording)
via the [Cortex Ruler API](https://cortexmetrics.io/docs/api/).

## Requirements

```bash
pip install -r requirements.txt
```

## Configuration

```bash
cp .env.example .env
# Edit .env with your Cortex URL, tenant, and token
source .env
```

| Variable              | Default               | Description                               |
|-----------------------|-----------------------|-------------------------------------------|
| `CORTEX_URL`          | `http://localhost:9009` | Cortex base URL                         |
| `CORTEX_TENANT`       | `anonymous`           | Tenant ID (`X-Scope-OrgID` header)        |
| `CORTEX_TOKEN`        | _(empty)_             | Bearer token for authenticated clusters   |
| `CORTEX_RULER_PREFIX` | `/api/v1/rules`       | Ruler API prefix (`/api/prom/rules` legacy) |
| `MCP_TRANSPORT`       | `streamable`          | `streamable` (HTTP) or `stdio`            |
| `MCP_HOST`            | `0.0.0.0`             | Bind host (streamable only)               |
| `MCP_PORT`            | `8000`                | Bind port (streamable only)               |
| `LOG_FILE`            | `cortex_mcp.log`      | Log output path                           |

## Running

### Streamable HTTP (default)
```bash
source .env
python server.py
# Server starts at http://localhost:8000/mcp
```

### STDIO (for Claude Desktop / local tools)
```bash
MCP_TRANSPORT=stdio python server.py
```

Claude Desktop `claude_desktop_config.json`:
```json
{
  "mcpServers": {
    "cortex-rules": {
      "command": "python",
      "args": ["/path/to/server.py"],
      "env": {
        "CORTEX_URL": "http://your-cortex:9009",
        "CORTEX_TENANT": "your-tenant",
        "MCP_TRANSPORT": "stdio",
        "LOG_FILE": "/tmp/cortex_mcp.log"
      }
    }
  }
}
```

## Tools

| Tool | Description |
|---|---|
| `list_namespaces` | List all namespaces with rule groups |
| `list_rule_groups` | List rule groups within a namespace |
| `get_rule_group` | Get full YAML of a specific group |
| `create_or_update_rule_group` | Create or replace a rule group (YAML input) |
| `add_alerting_rule` | Add/update a single alerting rule in a group |
| `add_recording_rule` | Add/update a single recording rule in a group |
| `delete_rule_group` | Delete an entire rule group |
| `delete_namespace` | Delete a namespace and all its groups |
| `delete_rule` | Remove one rule from a group |
| `list_active_alerts` | List currently firing alerts |
| `list_loaded_rules` | List all loaded rules with health/state |
| `validate_promql` | Validate a PromQL expression |
| `export_all_rules` | Export all rules as YAML |
| `show_config` | Show current server configuration |

## Resources

| URI | Description |
|---|---|
| `cortex://rules/all` | Full YAML dump of all rules |
| `cortex://alerts/active` | All currently firing alerts |

## Prompts

| Name | Description |
|---|---|
| `review-rules` | SRE review of all rules in a namespace |
| `create-slo-rules` | Generate SLO alerting + recording rules for a service |
| `explain-alert` | Explain a firing alert and provide a runbook |

## Testing

```bash
# Test against this server using the mcp_tester:
python mcp_tester.py --url http://localhost:8000 --transport streamable

# Call a specific tool:
python mcp_tester.py --url http://localhost:8000 --transport streamable \
  --tool list_namespaces

python mcp_tester.py --url http://localhost:8000 --transport streamable \
  --tool add_alerting_rule \
  --args '{"namespace":"platform","group_name":"cpu-alerts","alert_name":"HighCPU","expr":"avg(rate(node_cpu_seconds_total{mode!=\"idle\"}[5m])) > 0.9","severity":"critical"}'
```




# Cortex Rule Agent

pip install -r requirements.txt

export ANTHROPIC_API_KEY=sk-ant-...
export MCP_URL=http://localhost:8000   # your cortex-rules MCP server

### Interactive REPL
python agent.py

### Single-shot query
python agent.py -q "List all namespaces and show firing alerts"

### STDIO (agent spawns the MCP server itself — no HTTP server needed)
python agent.py --transport stdio --cmd "python /path/to/server.py"

### Verbose mode (see every tool call + thinking step)
python agent.py --verbose

## You: Add a high memory alert to namespace 'platform'

### ⚙  validate_promql
   {"expr": "node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes < 0.1"}
   ✔ Valid PromQL expression.  result type: vector

### ⚙  add_alerting_rule
   {"namespace": "platform", "group_name": "memory-alerts",
    "alert_name": "HighMemoryUsage", "expr": "...", "severity": "critical",
    "for_duration": "5m", "summary": "Memory usage above 90%"}
   ✔ Alert 'HighMemoryUsage' added to group 'memory-alerts'

Agent: Done. I validated the PromQL first, then added `HighMemoryUsage`
       to group `memory-alerts` in namespace `platform` with severity=critical.
       It will fire after memory stays above 90% for 5 minutes.

# Add API and Web UI

## API endpoints

|Method|Path|Description|
|---|---|---|
|POST|/api/chat/stream|SSE stream — real-time token + tool events|
|POST|/api/chat|Single-shot response (waits for full answer)|
|GET|/api/sessions|List active sessions|
|DELETE|/api/sessions/{id}|Clear a session's history|
|GET|/api/tools|List all MCP tools|
|GET|/api/status|Health check|
|GET|/Serves| the web UI|

## SSE event types streamed to the browser
{"type": "intent",      "parsed": {...}}         ← NL parse result card

{"type": "token",       "text": "word "}         ← text token (streams word-by-word)

{"type": "tool_call",   "name": "...", "args": {}}

{"type": "tool_result", "name": "...", "result": "..."}

{"type": "done",        "session_id": "..."}

{"type": "error",       "message": "..."}



#### Switch backends with one env var
# ── Anthropic Claude (default, unchanged) ─────────────────────
LLM_BACKEND=anthropic
ANTHROPIC_API_KEY=sk-ant-...

# ── Ollama (local) ────────────────────────────────────────────
LLM_BACKEND=ollama
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=qwen2.5:14b          # best tool calling

# ── LM Studio / vLLM / llama.cpp ─────────────────────────────
LLM_BACKEND=openai_compat
OPENAI_COMPAT_BASE_URL=http://precision:1234   # LM Studio default
OPENAI_COMPAT_MODEL=qwen2.5:14b
OPENAI_COMPAT_MODEL=meta-llama-3.1-8b-instruct