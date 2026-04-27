#!/usr/bin/env python3
"""
Cortex Rules MCP Server
Manages Prometheus alerting and recording rules in Cortex/Mimir
Compatible with Python 3.12+
"""

import os
import json
import yaml
import logging
from typing import Optional, List, Dict, Any
from datetime import datetime
from pathlib import Path
from dataclasses import asdict
from enum import Enum

import httpx
from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager, AsyncExitStack
from pydantic import BaseModel, Field, field_validator
from mcp.server.fastmcp import FastMCP
from starlette.middleware.cors import CORSMiddleware

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ============================================
# Data Models
# ============================================

class RuleType(str, Enum):
    ALERTING = "alerting"
    RECORDING = "recording"


class Severity(str, Enum):
    CRITICAL = "critical"
    WARNING = "warning"
    INFO = "info"


class RecordingRule(BaseModel):
    """Recording rule definition"""
    record: str = Field(..., description="Metric name to record to")
    expr: str = Field(..., description="PromQL expression")
    labels: Dict[str, str] = Field(default_factory=dict, description="Additional labels to add")


class AlertingRule(BaseModel):
    """Alerting rule definition"""
    alert: str = Field(..., description="Alert name")
    expr: str = Field(..., description="PromQL expression")
    for_duration: str = Field(default="0m", description="Duration to wait before firing")
    severity: Severity = Field(..., description="Alert severity")
    labels: Dict[str, str] = Field(default_factory=dict, description="Additional labels")
    annotations: Dict[str, str] = Field(default_factory=dict, description="Annotations")

    @field_validator('for_duration')
    @classmethod
    def validate_duration(cls, v: str) -> str:
        """Validate duration format"""
        import re
        if not re.match(r'^\d+(ms|[smh])$', v):
            raise ValueError(f'Invalid duration format: {v}. Use format like "30s", "5m", "1h"')
        return v


class RuleGroup(BaseModel):
    """Rule group containing multiple rules"""
    name: str = Field(..., description="Group name")
    interval: str = Field(default="30s", description="Evaluation interval")
    limit: Optional[int] = Field(None, description="Maximum number of alerts in this group")
    rules: List[Any] = Field(default_factory=list, description="Rules in this group (AlertingRule or RecordingRule)")


class NamespaceConfig(BaseModel):
    """Cortex namespace containing rule groups"""
    name: str = Field(..., description="Namespace name (similar to tenant namespace)")
    groups: List[RuleGroup] = Field(default_factory=list, description="Rule groups in this namespace")


class RuleListResponse(BaseModel):
    """Response from listing rules"""
    status: str = "success"
    data: Dict[str, List[Dict]] = Field(default_factory=dict)


class CreateRuleGroupRequest(BaseModel):
    """Request to create/update a rule group"""
    interval: str = "30s"
    rules: List[Dict] = Field(..., description="List of rules")


# ============================================
# Cortex API Client
# ============================================

class CortexClient:
    """Client for Cortex/Mimir Ruler API"""

    def __init__(self, base_url: str, tenant_id: Optional[str] = None,
                 api_key: Optional[str] = None, username: Optional[str] = None,
                 password: Optional[str] = None):
        self.base_url = base_url.rstrip('/')
        self.tenant_id = tenant_id
        self.api_key = api_key
        self.auth = None
        if username and password:
            self.auth = (username, password)

        # Setup headers
        self.headers = {}
        if api_key:
            self.headers["X-Scope-OrgID"] = tenant_id if tenant_id else "anonymous"
            self.headers["Authorization"] = f"Bearer {api_key}"
        elif tenant_id:
            self.headers["X-Scope-OrgID"] = tenant_id

        self.client = httpx.AsyncClient(
            headers=self.headers,
            auth=self.auth,
            timeout=30.0
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.client.aclose()

    def _get_ruler_url(self, namespace: Optional[str] = None, group_name: Optional[str] = None) -> str:
        """Build Cortex ruler API URL"""
        base = f"{self.base_url}/prometheus/config/v1/rules"
        if namespace:
            base = f"{base}/{namespace}"
            if group_name:
                base = f"{base}/{group_name}"
        return base

    async def list_namespaces(self) -> List[str]:
        """List all rule namespaces"""
        url = self._get_ruler_url()
        response = await self.client.get(url)

        if response.status_code == 404:
            return []
        response.raise_for_status()

        data = response.json()
        return list(data.keys())

    async def get_namespace(self, namespace: str) -> Optional[NamespaceConfig]:
        """Get all rule groups in a namespace"""
        url = self._get_ruler_url(namespace)
        response = await self.client.get(url)

        if response.status_code == 404:
            return None
        response.raise_for_status()

        data = response.json()
        groups = []

        for group_name, group_data in data.items():
            rules = []
            for rule in group_data.get("rules", []):
                if "alert" in rule:
                    # Alerting rule
                    labels = rule.get("labels", {})
                    severity = labels.pop("severity", "warning")
                    rules.append(AlertingRule(
                        alert=rule["alert"],
                        expr=rule["expr"],
                        for_duration=rule.get("for", "0m"),
                        severity=Severity(severity),
                        labels=labels,
                        annotations=rule.get("annotations", {})
                    ))
                elif "record" in rule:
                    # Recording rule
                    rules.append(RecordingRule(
                        record=rule["record"],
                        expr=rule["expr"],
                        labels=rule.get("labels", {})
                    ))

            groups.append(RuleGroup(
                name=group_name,
                interval=group_data.get("interval", "30s"),
                limit=group_data.get("limit"),
                rules=rules
            ))

        return NamespaceConfig(name=namespace, groups=groups)

    async def create_or_update_group(self, namespace: str, group: RuleGroup) -> Dict:
        """Create or update a rule group"""
        url = self._get_ruler_url(namespace, group.name)

        # Convert to Cortex format
        rules_payload = []
        for rule in group.rules:
            if isinstance(rule, AlertingRule):
                # Add severity to labels
                labels = {**rule.labels, "severity": rule.severity.value}
                rules_payload.append({
                    "alert": rule.alert,
                    "expr": rule.expr,
                    "for": rule.for_duration,
                    "labels": labels,
                    "annotations": rule.annotations
                })
            elif isinstance(rule, RecordingRule):
                rules_payload.append({
                    "record": rule.record,
                    "expr": rule.expr,
                    "labels": rule.labels
                })

        payload = {
            "interval": group.interval,
            "rules": rules_payload
        }

        if group.limit:
            payload["limit"] = group.limit

        response = await self.client.post(url, json=payload)
        response.raise_for_status()

        return {"status": "success", "namespace": namespace, "group": group.name}

    async def delete_group(self, namespace: str, group_name: str) -> bool:
        """Delete a rule group"""
        url = self._get_ruler_url(namespace, group_name)
        response = await self.client.delete(url)

        if response.status_code == 404:
            return False
        response.raise_for_status()
        return True

    async def delete_namespace(self, namespace: str) -> bool:
        """Delete an entire namespace with all its groups"""
        url = self._get_ruler_url(namespace)
        response = await self.client.delete(url)

        if response.status_code == 404:
            return False
        response.raise_for_status()
        return True

    async def get_rule_groups(self, namespace: Optional[str] = None) -> Dict:
        """Get all rule groups across namespaces"""
        if namespace:
            ns_config = await self.get_namespace(namespace)
            if not ns_config:
                return {}
            return {namespace: [group.model_dump() for group in ns_config.groups]}

        # Get all namespaces
        namespaces = await self.list_namespaces()
        result = {}
        for ns in namespaces:
            ns_config = await self.get_namespace(ns)
            if ns_config:
                result[ns] = [group.model_dump() for group in ns_config.groups]
        return result

    async def get_alerts(self) -> List[Dict]:
        """Get currently firing alerts from Cortex"""
        url = f"{self.base_url}/prometheus/api/v1/alerts"
        response = await self.client.get(url)
        response.raise_for_status()
        data = response.json()
        return data.get("data", {}).get("alerts", [])

    async def get_alert_rules(self, namespace: Optional[str] = None) -> List[Dict]:
        """Get alerting rules status"""
        url = f"{self.base_url}/prometheus/api/v1/rules"
        params = {"type": "alert"}
        if namespace:
            params["rule_namespace"] = namespace

        response = await self.client.get(url, params=params)
        response.raise_for_status()
        data = response.json()
        return data.get("data", {}).get("groups", [])

    async def check_health(self) -> Dict:
        """Check Cortex health"""
        response = await self.client.get(f"{self.base_url}/-/ready")
        is_ready = response.status_code == 200

        return {
            "status": "healthy" if is_ready else "unhealthy",
            "ready": is_ready,
            "url": self.base_url,
            "tenant": self.tenant_id or "anonymous"
        }


# ============================================
# Local Storage Backup (Optional)
# ============================================

class LocalRuleBackup:
    """Optional local backup for rule configurations"""

    def __init__(self, backup_path: str = "/var/tmp/cortex/rules_backup"):
        self.backup_path = Path(backup_path)
        self.backup_path.mkdir(parents=True, exist_ok=True)

    def backup_namespace(self, namespace: str, config: Dict):
        """Backup namespace configuration locally"""
        backup_file = self.backup_path / f"{namespace}.yaml"
        with open(backup_file, 'w') as f:
            yaml.dump(config, f, default_flow_style=False)
        logger.info(f"Backed up namespace '{namespace}' to {backup_file}")

    def restore_namespace(self, namespace: str) -> Optional[Dict]:
        """Restore namespace configuration from backup"""
        backup_file = self.backup_path / f"{namespace}.yaml"
        if not backup_file.exists():
            return None

        with open(backup_file, 'r') as f:
            return yaml.safe_load(f)

    def list_backups(self) -> List[str]:
        """List all available backups"""
        return [f.stem for f in self.backup_path.glob("*.yaml")]


# ============================================
# MCP Server Implementation
# ============================================

# Initialize components
cortex_url = os.getenv("CORTEX_URL", "http://localhost:9090")
cortex_tenant = os.getenv("CORTEX_TENANT_ID")
cortex_api_key = os.getenv("CORTEX_API_KEY")
cortex_username = os.getenv("CORTEX_USERNAME")
cortex_password = os.getenv("CORTEX_PASSWORD")

backup_enabled = os.getenv("ENABLE_BACKUP", "true").lower() == "true"
backup_storage = LocalRuleBackup() if backup_enabled else None

# Create MCP server
mcp = FastMCP("CortexRulesMCP", stateless_http=True)


# ============================================
# MCP Tools - Rule Management
# ============================================

@mcp.tool()
async def list_namespaces() -> List[str]:
    """
    List all rule namespaces in Cortex.

    Returns:
        List of namespace names
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        return await client.list_namespaces()


@mcp.tool()
async def get_namespace(namespace: str) -> Optional[Dict]:
    """
    Get all rule groups within a namespace.

    Args:
        namespace: Name of the namespace
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        config = await client.get_namespace(namespace)
        if config:
            return config.model_dump()
        return None


@mcp.tool()
async def create_namespace(namespace: str) -> Dict:
    """
    Create an empty namespace (just creates a placeholder).

    Args:
        namespace: Name of the namespace to create
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        # Check if namespace exists
        existing = await client.get_namespace(namespace)
        if existing:
            return {"status": "exists", "namespace": namespace, "message": "Namespace already exists"}

        # Create an empty namespace by adding a dummy group (will be deleted if empty)
        # Some Cortex versions require at least one group
        dummy_group = RuleGroup(
            name="__placeholder__",
            interval="60s",
            rules=[]
        )

        try:
            await client.create_or_update_group(namespace, dummy_group)
            # Clean up dummy group
            await client.delete_group(namespace, dummy_group.name)
            return {"status": "created", "namespace": namespace}
        except Exception as e:
            # Some Cortex versions allow empty namespaces
            return {"status": "created", "namespace": namespace, "note": "Empty namespace created"}


@mcp.tool()
async def delete_namespace(namespace: str, force: bool = False) -> str:
    """
    Delete an entire namespace and all its rule groups.

    Args:
        namespace: Name of the namespace to delete
        force: Force deletion even if backup fails
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        # Backup before deletion if enabled
        if backup_enabled and backup_storage:
            config = await client.get_namespace(namespace)
            if config:
                backup_storage.backup_namespace(namespace, config.model_dump())

        success = await client.delete_namespace(namespace)
        if success:
            return f"Namespace '{namespace}' deleted successfully"
        return f"Namespace '{namespace}' not found"


@mcp.tool()
async def create_rule_group(
        namespace: str,
        group_name: str,
        interval: str = "30s",
        limit: Optional[int] = None
) -> Dict:
    """
    Create an empty rule group in a namespace.

    Args:
        namespace: Namespace name
        group_name: Rule group name
        interval: Evaluation interval
        limit: Maximum alerts limit
    """
    group = RuleGroup(name=group_name, interval=interval, limit=limit, rules=[])

    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        result = await client.create_or_update_group(namespace, group)
        return result


@mcp.tool()
async def get_rule_group(namespace: str, group_name: str) -> Optional[Dict]:
    """
    Get a specific rule group.

    Args:
        namespace: Namespace name
        group_name: Rule group name
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        ns_config = await client.get_namespace(namespace)
        if ns_config:
            for group in ns_config.groups:
                if group.name == group_name:
                    return group.model_dump()
        return None


@mcp.tool()
async def update_rule_group(
        namespace: str,
        group_name: str,
        interval: Optional[str] = None,
        limit: Optional[int] = None
) -> Dict:
    """
    Update a rule group's metadata.

    Args:
        namespace: Namespace name
        group_name: Rule group name
        interval: New evaluation interval
        limit: New limit value
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        ns_config = await client.get_namespace(namespace)
        if not ns_config:
            raise HTTPException(status_code=404, detail=f"Namespace '{namespace}' not found")

        target_group = None
        for group in ns_config.groups:
            if group.name == group_name:
                target_group = group
                break

        if not target_group:
            raise HTTPException(status_code=404, detail=f"Group '{group_name}' not found")

        if interval:
            target_group.interval = interval
        if limit is not None:
            target_group.limit = limit

        await client.create_or_update_group(namespace, target_group)
        return {"status": "updated", "namespace": namespace, "group": group_name}


@mcp.tool()
async def delete_rule_group(namespace: str, group_name: str) -> str:
    """
    Delete a rule group.

    Args:
        namespace: Namespace name
        group_name: Rule group name
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        success = await client.delete_group(namespace, group_name)
        if success:
            return f"Rule group '{group_name}' deleted from namespace '{namespace}'"
        return f"Rule group '{group_name}' not found"


# ============================================
# MCP Tools - Alerting Rules
# ============================================

@mcp.tool()
async def add_alerting_rule(
        namespace: str,
        group_name: str,
        alert_name: str,
        expr: str,
        severity: str,
        for_duration: str = "0m",
        labels: Optional[Dict[str, str]] = None,
        annotations: Optional[Dict[str, str]] = None
) -> Dict:
    """
    Add an alerting rule to a rule group.

    Args:
        namespace: Namespace name
        group_name: Rule group name
        alert_name: Alert name
        expr: PromQL expression
        severity: Severity (critical, warning, info)
        for_duration: Duration to wait before firing
        labels: Additional labels
        annotations: Annotations (summary, description, etc.)
    """
    rule = AlertingRule(
        alert=alert_name,
        expr=expr,
        for_duration=for_duration,
        severity=Severity(severity),
        labels=labels or {},
        annotations=annotations or {}
    )

    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        ns_config = await client.get_namespace(namespace)
        if not ns_config:
            raise HTTPException(status_code=404, detail=f"Namespace '{namespace}' not found")

        target_group = None
        for group in ns_config.groups:
            if group.name == group_name:
                target_group = group
                break

        if not target_group:
            raise HTTPException(status_code=404, detail=f"Group '{group_name}' not found")

        # Check if rule already exists
        for existing_rule in target_group.rules:
            if isinstance(existing_rule, AlertingRule) and existing_rule.alert == alert_name:
                raise HTTPException(status_code=409, detail=f"Alert rule '{alert_name}' already exists")

        target_group.rules.append(rule)
        await client.create_or_update_group(namespace, target_group)

        return {"status": "added", "namespace": namespace, "group": group_name, "alert": alert_name}


@mcp.tool()
async def add_recording_rule(
        namespace: str,
        group_name: str,
        record_name: str,
        expr: str,
        labels: Optional[Dict[str, str]] = None
) -> Dict:
    """
    Add a recording rule to a rule group.

    Args:
        namespace: Namespace name
        group_name: Rule group name
        record_name: Metric name to record to
        expr: PromQL expression
        labels: Additional labels
    """
    rule = RecordingRule(
        record=record_name,
        expr=expr,
        labels=labels or {}
    )

    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        ns_config = await client.get_namespace(namespace)
        if not ns_config:
            raise HTTPException(status_code=404, detail=f"Namespace '{namespace}' not found")

        target_group = None
        for group in ns_config.groups:
            if group.name == group_name:
                target_group = group
                break

        if not target_group:
            raise HTTPException(status_code=404, detail=f"Group '{group_name}' not found")

        # Check if rule already exists
        for existing_rule in target_group.rules:
            if isinstance(existing_rule, RecordingRule) and existing_rule.record == record_name:
                raise HTTPException(status_code=409, detail=f"Recording rule '{record_name}' already exists")

        target_group.rules.append(rule)
        await client.create_or_update_group(namespace, target_group)

        return {"status": "added", "namespace": namespace, "group": group_name, "record": record_name}


@mcp.tool()
async def update_alerting_rule(
        namespace: str,
        group_name: str,
        alert_name: str,
        expr: Optional[str] = None,
        severity: Optional[str] = None,
        for_duration: Optional[str] = None,
        labels: Optional[Dict[str, str]] = None,
        annotations: Optional[Dict[str, str]] = None
) -> Dict:
    """
    Update an existing alerting rule.

    Args:
        namespace: Namespace name
        group_name: Rule group name
        alert_name: Alert name to update
        expr: New PromQL expression
        severity: New severity
        for_duration: New duration
        labels: New labels (replaces existing)
        annotations: New annotations (replaces existing)
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        ns_config = await client.get_namespace(namespace)
        if not ns_config:
            raise HTTPException(status_code=404, detail=f"Namespace '{namespace}' not found")

        target_group = None
        for group in ns_config.groups:
            if group.name == group_name:
                target_group = group
                break

        if not target_group:
            raise HTTPException(status_code=404, detail=f"Group '{group_name}' not found")

        # Find and update the rule
        rule_found = False
        for i, rule in enumerate(target_group.rules):
            if isinstance(rule, AlertingRule) and rule.alert == alert_name:
                if expr:
                    rule.expr = expr
                if severity:
                    rule.severity = Severity(severity)
                if for_duration:
                    rule.for_duration = for_duration
                if labels is not None:
                    rule.labels = labels
                if annotations is not None:
                    rule.annotations = annotations
                target_group.rules[i] = rule
                rule_found = True
                break

        if not rule_found:
            raise HTTPException(status_code=404, detail=f"Alert rule '{alert_name}' not found")

        await client.create_or_update_group(namespace, target_group)
        return {"status": "updated", "namespace": namespace, "group": group_name, "alert": alert_name}


@mcp.tool()
async def update_recording_rule(
        namespace: str,
        group_name: str,
        record_name: str,
        expr: Optional[str] = None,
        labels: Optional[Dict[str, str]] = None
) -> Dict:
    """
    Update an existing recording rule.

    Args:
        namespace: Namespace name
        group_name: Rule group name
        record_name: Recording rule name to update
        expr: New PromQL expression
        labels: New labels (replaces existing)
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        ns_config = await client.get_namespace(namespace)
        if not ns_config:
            raise HTTPException(status_code=404, detail=f"Namespace '{namespace}' not found")

        target_group = None
        for group in ns_config.groups:
            if group.name == group_name:
                target_group = group
                break

        if not target_group:
            raise HTTPException(status_code=404, detail=f"Group '{group_name}' not found")

        # Find and update the rule
        rule_found = False
        for i, rule in enumerate(target_group.rules):
            if isinstance(rule, RecordingRule) and rule.record == record_name:
                if expr:
                    rule.expr = expr
                if labels is not None:
                    rule.labels = labels
                target_group.rules[i] = rule
                rule_found = True
                break

        if not rule_found:
            raise HTTPException(status_code=404, detail=f"Recording rule '{record_name}' not found")

        await client.create_or_update_group(namespace, target_group)
        return {"status": "updated", "namespace": namespace, "group": group_name, "record": record_name}


@mcp.tool()
async def delete_rule(
        namespace: str,
        group_name: str,
        rule_name: str,
        rule_type: str = "alerting"
) -> str:
    """
    Delete a rule from a rule group.

    Args:
        namespace: Namespace name
        group_name: Rule group name
        rule_name: Name of the rule to delete (alert name or record name)
        rule_type: Type of rule ('alerting' or 'recording')
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        ns_config = await client.get_namespace(namespace)
        if not ns_config:
            return f"Namespace '{namespace}' not found"

        target_group = None
        for group in ns_config.groups:
            if group.name == group_name:
                target_group = group
                break

        if not target_group:
            return f"Group '{group_name}' not found"

        original_count = len(target_group.rules)

        if rule_type == "alerting":
            target_group.rules = [
                r for r in target_group.rules
                if not (isinstance(r, AlertingRule) and r.alert == rule_name)
            ]
        else:
            target_group.rules = [
                r for r in target_group.rules
                if not (isinstance(r, RecordingRule) and r.record == rule_name)
            ]

        if len(target_group.rules) == original_count:
            return f"Rule '{rule_name}' not found in group '{group_name}'"

        await client.create_or_update_group(namespace, target_group)
        return f"Rule '{rule_name}' deleted from group '{group_name}'"


# ============================================
# MCP Tools - Query and Monitoring
# ============================================

@mcp.tool()
async def get_firing_alerts() -> List[Dict]:
    """
    Get currently firing alerts from Cortex.

    Returns:
        List of currently firing alerts
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        return await client.get_alerts()


@mcp.tool()
async def get_alert_rules_status(namespace: Optional[str] = None) -> List[Dict]:
    """
    Get status of all alerting rules.

    Args:
        namespace: Optional namespace filter
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        return await client.get_alert_rules(namespace)


@mcp.tool()
async def list_all_rule_groups() -> Dict:
    """
    List all rule groups across all namespaces.

    Returns:
        Dictionary mapping namespaces to their rule groups
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        return await client.get_rule_groups()


@mcp.tool()
async def check_cortex_health() -> Dict:
    """
    Check Cortex instance health and connectivity.

    Returns:
        Health status information
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        return await client.check_health()


@mcp.tool()
async def validate_promql_expr(expr: str) -> Dict:
    """
    Validate a PromQL expression syntax.

    Args:
        expr: PromQL expression to validate

    Returns:
        Validation result with any issues found
    """
    issues = []

    if not expr or not expr.strip():
        issues.append("Expression cannot be empty")

    # Check for balanced parentheses
    if expr.count('(') != expr.count(')'):
        issues.append("Unbalanced parentheses")

    # Check for balanced braces
    if expr.count('{') != expr.count('}'):
        issues.append("Unbalanced braces in label matchers")

    # Check for common missing aggregation clauses
    if 'sum(' in expr and 'by' not in expr and 'without' not in expr:
        issues.append("Consider adding 'by' or 'without' clause to sum() aggregation")

    # Check for rate() without vector matching
    if 'rate(' in expr and '[' not in expr:
        issues.append("rate() requires a range vector (e.g., rate(metric[5m]))")

    return {
        "valid": len(issues) == 0,
        "expression": expr,
        "issues": issues,
        "suggestion": "Expression appears valid" if len(issues) == 0 else "Please fix the issues above"
    }


# ============================================
# MCP Tools - Templates
# ============================================

@mcp.tool()
async def get_rule_template(template_type: str = "kubernetes") -> Dict:
    """
    Get pre-built rule templates for common scenarios.

    Args:
        template_type: Type of template ('kubernetes', 'node', 'application', 'recording')

    Returns:
        Template configuration
    """
    templates = {
        "kubernetes": {
            "namespace": "kubernetes_alerts",
            "group": "kubernetes_health",
            "interval": "30s",
            "rules": [
                {
                    "type": "alerting",
                    "alert": "PodCrashLooping",
                    "expr": 'rate(kube_pod_container_status_restarts_total[15m]) > 0',
                    "for": "5m",
                    "severity": "warning",
                    "annotations": {
                        "summary": "Pod is crash looping",
                        "description": "Pod {{ $labels.pod }} has restarted multiple times"
                    }
                },
                {
                    "type": "alerting",
                    "alert": "NodeNotReady",
                    "expr": 'kube_node_status_condition{condition="Ready",status="true"} == 0',
                    "for": "5m",
                    "severity": "critical",
                    "annotations": {
                        "summary": "Node is not ready",
                        "description": "Node {{ $labels.node }} is not ready"
                    }
                }
            ]
        },
        "node": {
            "namespace": "node_alerts",
            "group": "node_metrics",
            "interval": "30s",
            "rules": [
                {
                    "type": "alerting",
                    "alert": "HighCPUUsage",
                    "expr": '100 - (avg(rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100) > 80',
                    "for": "10m",
                    "severity": "warning",
                    "annotations": {
                        "summary": "High CPU usage",
                        "description": "CPU usage is {{ $value }}%"
                    }
                },
                {
                    "type": "recording",
                    "record": "node:cpu_usage:percentage",
                    "expr": '100 - (avg(rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100)'
                }
            ]
        },
        "recording": {
            "namespace": "recorded_metrics",
            "group": "precomputed",
            "interval": "60s",
            "rules": [
                {
                    "type": "recording",
                    "record": "namespace:pod_cpu:rate5m",
                    "expr": 'sum(rate(container_cpu_usage_seconds_total[5m])) by (namespace, pod)'
                },
                {
                    "type": "recording",
                    "record": "cluster:memory:usage",
                    "expr": 'sum(container_memory_working_set_bytes) by (cluster)'
                }
            ]
        }
    }

    return templates.get(template_type, templates["kubernetes"])


@mcp.tool()
async def export_config(namespace: Optional[str] = None, format: str = "yaml") -> str:
    """
    Export rule configurations in YAML or JSON format.

    Args:
        namespace: Specific namespace to export (None for all)
        format: Export format ('yaml' or 'json')
    """
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        config = await client.get_rule_groups(namespace)

        if format.lower() == "yaml":
            return yaml.dump(config, default_flow_style=False)
        else:
            return json.dumps(config, indent=2)


# ============================================
# FastAPI Application
# ============================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager"""
    async with AsyncExitStack() as stack:
        # await stack.enter_async_context(mcp.session_manager.run())
        logger.info("Cortex Rules MCP Server started")
        logger.info(f"Cortex URL: {cortex_url}")
        logger.info(f"Tenant: {cortex_tenant or 'anonymous'}")
        logger.info(f"Backup enabled: {backup_enabled}")
        yield
        logger.info("Cortex Rules MCP Server shutting down")


app = FastAPI(
    title="Cortex Rules MCP Server",
    description="MCP server for managing Prometheus alerting and recording rules in Cortex/Mimir",
    version="2.0.0",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # For development, you can use ["*"]. For production, list specific origins.
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/mcp", mcp.streamable_http_app())
# app.mount("/", mcp.streamable_http_app())
app.mount("/mcp/sse", mcp.sse_app())



@app.get("/health")
async def health_check():
    """Health check endpoint"""
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        health = await client.check_health()
    return JSONResponse(health)


@app.get("/metrics")
async def metrics():
    """Metrics endpoint"""
    async with CortexClient(cortex_url, cortex_tenant, cortex_api_key,
                            cortex_username, cortex_password) as client:
        namespaces = await client.list_namespaces()

    return JSONResponse({
        "total_namespaces": len(namespaces),
        "namespaces": namespaces,
        "backup_enabled": backup_enabled,
        "cortex_url": cortex_url,
        "tenant": cortex_tenant or "anonymous"
    })

# ============================================
# Main Entry Point


def main() -> None:
    """Run the FastAPI app with uvicorn. Environment variables:
    - HOST (default: 0.0.0.0)
    - PORT (default: 8000)
    - WORKERS (default: 1)
    """
    import asyncio
    import subprocess
    import sys
    import uvicorn

    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8001"))
    workers = int(os.getenv("WORKERS", "1"))

    # If there's already a running event loop (e.g. inside tests or an interactive
    # environment), starting uvicorn via its synchronous helper can lead to
    # "coroutine 'Server.serve' was never awaited" warnings. In that case we
    # spawn a subprocess to run uvicorn to avoid nested event loop issues.
    try:
        loop = asyncio.get_running_loop()
        loop_running = loop.is_running()
    except RuntimeError:
        loop_running = False

    if not loop_running:
        # Use module path so uvicorn can reload correctly when used with --reload
        uvicorn.run("mcp_cortex:app", host=host, port=port, log_level="info")
    else:
        cmd = [sys.executable, "-m", "uvicorn", "mcp_cortex:app", "--host", host, "--port", str(port)]
        if workers and workers > 1:
            cmd += ["--workers", str(workers)]
        # Start in background so caller keeps running; this avoids nested asyncio
        # event loop problems when the module is started from an existing loop.
        subprocess.Popen(cmd)
        print("Started uvicorn in subprocess to avoid nested event loop (use logs to confirm)")


if __name__ == "__main__":
    main()
