#!/usr/bin/env python3
"""
Cortex Rules MCP Server
=======================
Manages Cortex/Prometheus alerting and recording rules via the Cortex Ruler API.

Supports all Cortex ruler endpoints:
  - List / get rule groups (by namespace and group name)
  - Create / update rule groups
  - Delete rule groups or entire namespaces
  - List active alerts
  - Validate PromQL expressions

Transport: Streamable HTTP (default) or STDIO
"""

import os
import sys
import json
import logging
import httpx
import yaml

from mcp.server.fastmcp import FastMCP

# ── Logging ────────────────────────────────────────────────────────────────────
# When running over STDIO the console must be silent — logs go to a file.
log_file = os.environ.get("LOG_FILE", "cortex_mcp.log")
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.FileHandler(log_file)],
)
logger = logging.getLogger("cortex-rules-mcp")

# ── Config from env ────────────────────────────────────────────────────────────
CORTEX_URL   = os.environ.get("CORTEX_URL", "http://localhost:9090")
CORTEX_TENANT = os.environ.get("CORTEX_TENANT", "anonymous")   # X-Scope-OrgID
CORTEX_TOKEN  = os.environ.get("CORTEX_TOKEN", "")             # Bearer token (optional)
RULER_PREFIX  = os.environ.get("CORTEX_RULER_PREFIX", "/api/v1/rules")  # or /api/prom/rules

# ── MCP server ─────────────────────────────────────────────────────────────────
mcp = FastMCP(
    name="cortex-rules-mcp",
    instructions="""
    Manages Cortex observability rules (alerting and recording).

    Key concepts:
    - namespace: logical grouping, equivalent to a Prometheus rules file name
    - rule group: named group within a namespace with an evaluation interval
    - rule: individual alerting (alert:) or recording (record:) rule

    Use list_namespaces first to discover what exists, then drill down
    into namespaces and groups. Use validate_promql before creating rules
    to catch expression errors early.
    """,
)


# ── HTTP client helper ──────────────────────────────────────────────────────────

def _headers() -> dict:
    h = {"X-Scope-OrgID": CORTEX_TENANT, "Content-Type": "application/yaml"}
    if CORTEX_TOKEN:
        h["Authorization"] = f"Bearer {CORTEX_TOKEN}"
    return h


def _client() -> httpx.Client:
    return httpx.Client(base_url=CORTEX_URL, headers=_headers(), timeout=30)


def _ruler_url(path: str = "") -> str:
    return f"{RULER_PREFIX}{path}"


def _yaml_or_error(resp: httpx.Response) -> str:
    """Return pretty YAML for 2xx, else a descriptive error string."""
    if resp.is_success:
        try:
            data = resp.json()
            return yaml.dump(data, default_flow_style=False, sort_keys=False)
        except Exception:
            return resp.text or "(empty response)"
    return f"ERROR {resp.status_code}: {resp.text.strip()}"


# ═══════════════════════════════════════════════════════════════════════════════
# TOOLS — Discovery
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(description="List all namespaces that have rule groups configured in Cortex.")
def list_namespaces() -> str:
    logger.info("list_namespaces")
    with _client() as c:
        resp = c.get(_ruler_url())
    if not resp.is_success:
        return f"ERROR {resp.status_code}: {resp.text.strip()}"
    try:
        data = resp.json()
        namespaces = list(data.keys())
        if not namespaces:
            return "No namespaces found. The ruler has no rules configured."
        lines = [f"Found {len(namespaces)} namespace(s):"]
        for ns in namespaces:
            group_count = len(data[ns])
            lines.append(f"  • {ns}  ({group_count} group(s))")
        return "\n".join(lines)
    except Exception as e:
        return f"Could not parse response: {e}\n\nRaw:\n{resp.text}"


@mcp.tool(description="List all rule groups within a specific namespace.")
def list_rule_groups(namespace: str) -> str:
    """
    Args:
        namespace: The namespace to list rule groups from.
    """
    logger.info("list_rule_groups namespace=%s", namespace)
    with _client() as c:
        resp = c.get(_ruler_url(f"/{namespace}"))
    if not resp.is_success:
        return f"ERROR {resp.status_code}: {resp.text.strip()}"
    try:
        data = resp.json()
        groups = data.get(namespace, [])
        if not groups:
            return f"No rule groups found in namespace '{namespace}'."
        lines = [f"Namespace '{namespace}' — {len(groups)} group(s):\n"]
        for g in groups:
            name     = g.get("name", "?")
            interval = g.get("interval", "1m")
            rules    = g.get("rules", [])
            alert_count  = sum(1 for r in rules if "alert" in r)
            record_count = sum(1 for r in rules if "record" in r)
            lines.append(f"  ┌ {name}  (interval: {interval})")
            lines.append(f"  │ alerting rules:  {alert_count}")
            lines.append(f"  └ recording rules: {record_count}")
        return "\n".join(lines)
    except Exception as e:
        return f"Could not parse response: {e}\n\nRaw:\n{resp.text}"


@mcp.tool(description="Get the full definition of a specific rule group.")
def get_rule_group(namespace: str, group_name: str) -> str:
    """
    Args:
        namespace:  The namespace that contains the group.
        group_name: The name of the rule group.
    """
    logger.info("get_rule_group namespace=%s group=%s", namespace, group_name)
    with _client() as c:
        resp = c.get(_ruler_url(f"/{namespace}/{group_name}"))
    return _yaml_or_error(resp)


# ═══════════════════════════════════════════════════════════════════════════════
# TOOLS — Create / Update
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(description="Create or replace a rule group in a namespace. Provide the group as YAML.")
def create_or_update_rule_group(namespace: str, rule_group_yaml: str) -> str:
    """
    Create or fully replace a rule group. If a group with the same name already
    exists in the namespace it will be overwritten.

    Args:
        namespace:       Target namespace (created automatically if it doesn't exist).
        rule_group_yaml: Full rule group definition in YAML. Must include 'name',
                         'interval', and 'rules'. Example:

                         name: my-alerts
                         interval: 1m
                         rules:
                           - alert: HighCPU
                             expr: avg(rate(node_cpu_seconds_total{mode!="idle"}[5m])) > 0.9
                             for: 5m
                             labels:
                               severity: warning
                             annotations:
                               summary: "CPU usage above 90%"
    """
    logger.info("create_or_update_rule_group namespace=%s", namespace)
    try:
        parsed = yaml.safe_load(rule_group_yaml)
    except yaml.YAMLError as e:
        return f"Invalid YAML: {e}"

    # Cortex expects the body wrapped in {"name": ..., "rules": [...]}
    # but accepts raw YAML for the rule group directly too.
    # We send it wrapped inside a groups list for compatibility.
    payload = yaml.dump({"groups": [parsed]}, default_flow_style=False)

    with _client() as c:
        resp = c.post(
            _ruler_url(f"/{namespace}"),
            content=payload.encode(),
        )

    if resp.status_code in (200, 202):
        group_name = parsed.get("name", "unknown")
        return (
            f"✔ Rule group '{group_name}' successfully written to namespace '{namespace}'.\n"
            f"Status: {resp.status_code} (changes are queued and will be applied shortly)"
        )
    return f"ERROR {resp.status_code}: {resp.text.strip()}"


@mcp.tool(description="Add a single alerting rule to an existing rule group, or create the group if it doesn't exist.")
def add_alerting_rule(
    namespace: str,
    group_name: str,
    alert_name: str,
    expr: str,
    severity: str = "warning",
    for_duration: str = "5m",
    summary: str = "",
    description: str = "",
    interval: str = "1m",
) -> str:
    """
    Convenience tool: fetch the existing group, append the new rule, and push it back.

    Args:
        namespace:    Target namespace.
        group_name:   Rule group to add the alert to (created if missing).
        alert_name:   Name of the alert (no spaces).
        expr:         PromQL expression that triggers the alert when true.
        severity:     Label value for 'severity' (warning, critical, info).
        for_duration: How long the condition must be true before firing (e.g. 5m).
        summary:      Short one-line annotation summary.
        description:  Longer annotation description. Supports template variables.
        interval:     Group evaluation interval (used only when creating a new group).
    """
    logger.info("add_alerting_rule namespace=%s group=%s alert=%s", namespace, group_name, alert_name)

    # Fetch existing group if any
    existing_rules = []
    with _client() as c:
        resp = c.get(_ruler_url(f"/{namespace}/{group_name}"))
    if resp.is_success:
        try:
            existing_rules = resp.json().get("rules", [])
        except Exception:
            pass
    elif resp.status_code not in (404, 400):
        return f"ERROR fetching existing group: {resp.status_code} {resp.text.strip()}"

    # Remove any existing rule with the same name
    existing_rules = [r for r in existing_rules if r.get("alert") != alert_name]

    new_rule: dict = {
        "alert": alert_name,
        "expr": expr,
        "for": for_duration,
        "labels": {"severity": severity},
        "annotations": {},
    }
    if summary:
        new_rule["annotations"]["summary"] = summary
    if description:
        new_rule["annotations"]["description"] = description
    if not new_rule["annotations"]:
        del new_rule["annotations"]

    existing_rules.append(new_rule)

    group = {"name": group_name, "interval": interval, "rules": existing_rules}
    payload = yaml.dump({"groups": [group]}, default_flow_style=False)

    with _client() as c:
        resp = c.post(_ruler_url(f"/{namespace}"), content=payload.encode())

    if resp.status_code in (200, 202):
        return (
            f"✔ Alert '{alert_name}' added to group '{group_name}' in namespace '{namespace}'.\n"
            f"  expr:     {expr}\n"
            f"  for:      {for_duration}\n"
            f"  severity: {severity}"
        )
    return f"ERROR {resp.status_code}: {resp.text.strip()}"


@mcp.tool(description="Add a single recording rule to an existing rule group, or create the group if it doesn't exist.")
def add_recording_rule(
    namespace: str,
    group_name: str,
    record_name: str,
    expr: str,
    labels: str = "{}",
    interval: str = "1m",
) -> str:
    """
    Args:
        namespace:   Target namespace.
        group_name:  Rule group to add the recording rule to.
        record_name: Metric name to write results into (e.g. job:http_requests:rate5m).
        expr:        PromQL aggregation expression.
        labels:      Extra labels as JSON string (e.g. '{"env": "prod"}').
        interval:    Group evaluation interval (used only when creating a new group).
    """
    logger.info("add_recording_rule namespace=%s group=%s record=%s", namespace, group_name, record_name)
    try:
        extra_labels = json.loads(labels) if labels.strip() != "{}" else {}
    except json.JSONDecodeError as e:
        return f"Invalid labels JSON: {e}"

    # Fetch existing group
    existing_rules = []
    with _client() as c:
        resp = c.get(_ruler_url(f"/{namespace}/{group_name}"))
    if resp.is_success:
        try:
            existing_rules = resp.json().get("rules", [])
        except Exception:
            pass
    elif resp.status_code not in (404, 400):
        return f"ERROR fetching existing group: {resp.status_code} {resp.text.strip()}"

    existing_rules = [r for r in existing_rules if r.get("record") != record_name]

    new_rule: dict = {"record": record_name, "expr": expr}
    if extra_labels:
        new_rule["labels"] = extra_labels
    existing_rules.append(new_rule)

    group = {"name": group_name, "interval": interval, "rules": existing_rules}
    payload = yaml.dump({"groups": [group]}, default_flow_style=False)

    with _client() as c:
        resp = c.post(_ruler_url(f"/{namespace}"), content=payload.encode())

    if resp.status_code in (200, 202):
        return (
            f"✔ Recording rule '{record_name}' added to group '{group_name}' in namespace '{namespace}'.\n"
            f"  expr: {expr}"
        )
    return f"ERROR {resp.status_code}: {resp.text.strip()}"


# ═══════════════════════════════════════════════════════════════════════════════
# TOOLS — Delete
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(description="Delete a specific rule group from a namespace.")
def delete_rule_group(namespace: str, group_name: str) -> str:
    """
    Args:
        namespace:  The namespace containing the group.
        group_name: The name of the rule group to delete.
    """
    logger.info("delete_rule_group namespace=%s group=%s", namespace, group_name)
    with _client() as c:
        resp = c.delete(_ruler_url(f"/{namespace}/{group_name}"))
    if resp.status_code in (200, 202, 204):
        return f"✔ Rule group '{group_name}' deleted from namespace '{namespace}'."
    return f"ERROR {resp.status_code}: {resp.text.strip()}"


@mcp.tool(description="Delete an entire namespace and all rule groups within it.")
def delete_namespace(namespace: str) -> str:
    """
    ⚠️  This deletes ALL rule groups in the namespace. Irreversible.

    Args:
        namespace: The namespace to delete.
    """
    logger.info("delete_namespace namespace=%s", namespace)
    with _client() as c:
        resp = c.delete(_ruler_url(f"/{namespace}"))
    if resp.status_code in (200, 202, 204):
        return f"✔ Namespace '{namespace}' and all its rule groups have been deleted."
    return f"ERROR {resp.status_code}: {resp.text.strip()}"


@mcp.tool(description="Remove a single rule (by name) from a rule group, leaving the rest intact.")
def delete_rule(namespace: str, group_name: str, rule_name: str) -> str:
    """
    Fetches the group, removes the named rule, and pushes it back.
    Works for both alerting rules (matched by 'alert') and recording rules (matched by 'record').

    Args:
        namespace:  The namespace containing the group.
        group_name: The rule group containing the rule.
        rule_name:  Name of the alert or recording rule to remove.
    """
    logger.info("delete_rule namespace=%s group=%s rule=%s", namespace, group_name, rule_name)
    with _client() as c:
        resp = c.get(_ruler_url(f"/{namespace}/{group_name}"))
    if not resp.is_success:
        return f"ERROR fetching group: {resp.status_code} {resp.text.strip()}"

    try:
        group = resp.json()
    except Exception as e:
        return f"Could not parse group: {e}"

    rules_before = group.get("rules", [])
    rules_after  = [r for r in rules_before if r.get("alert") != rule_name and r.get("record") != rule_name]

    if len(rules_before) == len(rules_after):
        return f"Rule '{rule_name}' not found in group '{group_name}' / namespace '{namespace}'."

    group["rules"] = rules_after
    payload = yaml.dump({"groups": [group]}, default_flow_style=False)

    with _client() as c:
        resp = c.post(_ruler_url(f"/{namespace}"), content=payload.encode())

    if resp.status_code in (200, 202):
        return f"✔ Rule '{rule_name}' removed from group '{group_name}'. {len(rules_after)} rule(s) remaining."
    return f"ERROR {resp.status_code}: {resp.text.strip()}"


# ═══════════════════════════════════════════════════════════════════════════════
# TOOLS — Active alerts & health
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(description="List all currently firing alerts in Cortex.")
def list_active_alerts(namespace: str = "", severity: str = "") -> str:
    """
    Args:
        namespace: Optional. Filter alerts by namespace label if set.
        severity:  Optional. Filter by severity label value (warning, critical, info).
    """
    logger.info("list_active_alerts namespace=%s severity=%s", namespace, severity)
    with _client() as c:
        resp = c.get("/prometheus/api/v1/alerts")
    if not resp.is_success:
        return f"ERROR {resp.status_code}: {resp.text.strip()}"
    try:
        data   = resp.json()
        alerts = data.get("data", {}).get("alerts", [])

        if namespace:
            alerts = [a for a in alerts if a.get("labels", {}).get("namespace") == namespace]
        if severity:
            alerts = [a for a in alerts if a.get("labels", {}).get("severity") == severity]

        if not alerts:
            return "No active alerts" + (f" matching filters (namespace={namespace}, severity={severity})" if namespace or severity else "") + "."

        lines = [f"{len(alerts)} active alert(s):\n"]
        for a in alerts:
            labels = a.get("labels", {})
            state  = a.get("state", "?")
            name   = labels.get("alertname", "?")
            sev    = labels.get("severity", "-")
            started = a.get("activeAt", "?")
            lines.append(f"  [{state.upper()}] {name}  severity={sev}  since={started}")
            ann = a.get("annotations", {})
            if ann.get("summary"):
                lines.append(f"     {ann['summary']}")
        return "\n".join(lines)
    except Exception as e:
        return f"Could not parse alerts: {e}\n\nRaw:\n{resp.text}"


@mcp.tool(description="List all Prometheus-compatible rules currently loaded (alerting + recording, with state).")
def list_loaded_rules(namespace: str = "", rule_type: str = "") -> str:
    """
    Args:
        namespace: Optional. Filter by namespace name.
        rule_type: Optional. 'alerting' or 'recording'.
    """
    logger.info("list_loaded_rules namespace=%s type=%s", namespace, rule_type)
    with _client() as c:
        resp = c.get("/prometheus/api/v1/rules")
    if not resp.is_success:
        return f"ERROR {resp.status_code}: {resp.text.strip()}"
    try:
        groups = resp.json().get("data", {}).get("groups", [])
        lines  = []
        total  = 0

        for g in groups:
            g_name = g.get("name", "?")
            g_file = g.get("file", "?")   # file == namespace in Cortex
            if namespace and g_file != namespace:
                continue

            rules = g.get("rules", [])
            if rule_type:
                rules = [r for r in rules if r.get("type") == rule_type]
            if not rules:
                continue

            lines.append(f"\n[{g_file}] {g_name}")
            for r in rules:
                rtype  = r.get("type", "?")
                rname  = r.get("name", "?")
                health = r.get("health", "?")
                last   = r.get("lastEvaluation", "?")
                total += 1
                if rtype == "alerting":
                    state       = r.get("state", "?")
                    active      = len(r.get("alerts", []))
                    lines.append(f"  ⚡ [alerting] {rname}  state={state}  active={active}  health={health}")
                else:
                    lines.append(f"  📊 [recording] {rname}  health={health}  lastEval={last}")

        if not lines:
            return "No rules loaded matching the given filters."
        return f"{total} rule(s) loaded:\n" + "\n".join(lines)
    except Exception as e:
        return f"Could not parse rules: {e}\n\nRaw:\n{resp.text}"


# ═══════════════════════════════════════════════════════════════════════════════
# TOOLS — Validation & utilities
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.tool(description="Validate a PromQL expression by running it against the Cortex query API.")
def validate_promql(expr: str) -> str:
    """
    Executes an instant query with the expression. A successful parse returns
    the result type; a parse error returns the Cortex error message.

    Args:
        expr: The PromQL expression to validate.
    """
    logger.info("validate_promql expr=%s", expr[:120])
    with _client() as c:
        resp = c.get("/prometheus/api/v1/query", params={"query": expr, "time": "now"})
    try:
        data = resp.json()
        if data.get("status") == "success":
            result_type = data.get("data", {}).get("resultType", "?")
            result_len  = len(data.get("data", {}).get("result", []))
            return (
                f"✔ Valid PromQL expression.\n"
                f"  result type:   {result_type}\n"
                f"  result series: {result_len}"
            )
        else:
            return f"✘ Invalid PromQL:\n  {data.get('error', resp.text)}"
    except Exception:
        return f"ERROR {resp.status_code}: {resp.text.strip()}"


@mcp.tool(description="Export all rule groups across all namespaces as a single YAML document.")
def export_all_rules() -> str:
    """
    Returns the complete rule configuration as YAML, suitable for backup
    or importing into another Cortex tenant / Prometheus instance.
    """
    logger.info("export_all_rules")
    with _client() as c:
        resp = c.get(_ruler_url())
    if not resp.is_success:
        return f"ERROR {resp.status_code}: {resp.text.strip()}"
    try:
        data = resp.json()
        if not data:
            return "No rules configured."
        # Build a multi-namespace Prometheus-style rules file
        output = []
        for ns, groups in data.items():
            output.append(f"# Namespace: {ns}")
            output.append(yaml.dump({"groups": groups}, default_flow_style=False, sort_keys=False))
        return "\n".join(output)
    except Exception as e:
        return f"Could not parse response: {e}\n\nRaw:\n{resp.text}"


@mcp.tool(description="Show current MCP server configuration (Cortex URL, tenant, ruler prefix).")
def show_config() -> str:
    return (
        f"Cortex URL:     {CORTEX_URL}\n"
        f"Tenant (OrgID): {CORTEX_TENANT}\n"
        f"Ruler prefix:   {RULER_PREFIX}\n"
        f"Auth token:     {'set' if CORTEX_TOKEN else 'not set'}\n"
        f"Log file:       {log_file}"
    )


# ═══════════════════════════════════════════════════════════════════════════════
# RESOURCES
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.resource(
    uri="cortex://rules/all",
    name="All Cortex Rules",
    description="Complete YAML dump of all namespaces and rule groups",
    mime_type="application/yaml",
)
def resource_all_rules() -> str:
    return export_all_rules()


@mcp.resource(
    uri="cortex://alerts/active",
    name="Active Alerts",
    description="All currently firing alerts",
    mime_type="text/plain",
)
def resource_active_alerts() -> str:
    return list_active_alerts()


# ═══════════════════════════════════════════════════════════════════════════════
# PROMPTS
# ═══════════════════════════════════════════════════════════════════════════════

@mcp.prompt(
    name="review-rules",
    description="Review all rules in a namespace for correctness, coverage gaps, and best practices.",
)
def prompt_review_rules(namespace: str) -> str:
    return f"""
You are an SRE expert specializing in Prometheus/Cortex alerting.

Review all rules in namespace '{namespace}'. For each rule check:
1. Expression correctness and efficiency (avoid high-cardinality selectors)
2. 'for' duration appropriateness (too short = noise, too long = delayed alerts)
3. Label completeness (severity, team, service)
4. Annotation quality (summary should be human-readable, description should guide on-call)
5. Recording rule naming conventions (level:metric:operation format)
6. Gaps — common SLO alerts that are missing (error rate, latency p99, saturation)

Produce:
- A brief health summary
- A table of issues found (rule name | issue | recommendation)
- Suggested fixes as YAML snippets
"""


@mcp.prompt(
    name="create-slo-rules",
    description="Generate SLO alerting and recording rules for a service.",
)
def prompt_create_slo_rules(
    service: str,
    namespace: str,
    error_rate_threshold: str = "0.01",
    latency_p99_threshold_ms: str = "500",
) -> str:
    return f"""
Generate production-ready SLO rules for service '{service}' to be placed in namespace '{namespace}'.

Requirements:
- Error rate SLO: < {error_rate_threshold} (i.e. 99% success rate)
- Latency p99 SLO: < {latency_p99_threshold_ms}ms
- Follow multi-window multi-burn-rate alerting (from Google SRE workbook)
- Use standard labels: service="{service}", severity=critical|warning
- Include recording rules for dashboard performance

Produce:
1. Recording rules group (job:error_rate:ratio5m, job:latency_p99:5m etc.)
2. Alerting rules group with:
   - Fast burn (2% budget in 1h → page immediately) — critical
   - Slow burn (5% budget in 6h → ticket) — warning
3. Ready-to-use YAML that can be passed directly to create_or_update_rule_group
"""


@mcp.prompt(
    name="explain-alert",
    description="Explain what a firing alert means and suggest remediation steps.",
)
def prompt_explain_alert(alert_name: str, expr: str = "") -> str:
    return f"""
You are an on-call SRE. An alert is firing:

Alert name: {alert_name}
{"PromQL expression: " + expr if expr else ""}

Please:
1. Explain in plain English what this alert means
2. List the most likely root causes (ordered by probability)
3. Provide a step-by-step investigation runbook
4. Suggest immediate mitigation actions
5. Recommend long-term fixes to prevent recurrence
"""


# ═══════════════════════════════════════════════════════════════════════════════
# Entry point
# ═══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    transport = os.environ.get("MCP_TRANSPORT", "streamable").lower()

    if transport == "stdio":
        logger.info("Starting Cortex Rules MCP server — STDIO transport")
        mcp.run(transport="stdio")
    else:
        host = os.environ.get("MCP_HOST", "0.0.0.0")
        port = int(os.environ.get("MCP_PORT", "8000"))
        logger.info("Starting Cortex Rules MCP server — Streamable HTTP on %s:%d", host, port)
        # mcp.run(transport="streamable-http", host=host, port=port)
        mcp.run(transport="streamable-http")