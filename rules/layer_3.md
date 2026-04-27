# rule_library.py
RULE_LIBRARY = {
    "high_error_rate": {
        "description": "HTTP 5xx error rate above threshold",
        "tags": ["http", "error", "slo", "availability"],
        "template": {
            "alert": "HighErrorRate",
            "expr": 'sum(rate(http_requests_total{{job="{service}",status=~"5.."}}[5m])) / sum(rate(http_requests_total{{job="{service}"}}[5m])) > {threshold}',
            "for": "5m",
            "labels": {"severity": "critical"},
            "annotations": {
                "summary": "{service} error rate above {threshold_pct}%",
                "description": "Current: {{ $value | humanizePercentage }}",
            }
        }
    },
    "high_cpu": {
        "description": "Node CPU usage above threshold",
        "tags": ["cpu", "saturation", "node"],
        "template": {
            "alert": "HighCPUUsage",
            "expr": '1 - avg(rate(node_cpu_seconds_total{{mode="idle",instance=~"{instance}"}}[5m])) by (instance) > {threshold}',
            "for": "10m",
            "labels": {"severity": "warning"},
            "annotations": {
                "summary": "High CPU on {{ $labels.instance }}",
                "description": "CPU usage is {{ $value | humanizePercentage }}",
            }
        }
    },
    "memory_pressure": {
        "description": "Available memory below threshold",
        "tags": ["memory", "saturation", "node"],
        "template": {
            "alert": "MemoryPressure",
            "expr": '1 - node_memory_MemAvailable_bytes{{instance=~"{instance}"}} / node_memory_MemTotal_bytes > {threshold}',
            "for": "5m",
            "labels": {"severity": "warning"},
        }
    },
    "disk_filling": {
        "description": "Disk usage growing and will fill within N hours",
        "tags": ["disk", "saturation", "storage"],
        "template": {
            "alert": "DiskFillingUp",
            "expr": 'predict_linear(node_filesystem_avail_bytes[1h], 4*3600) < 0',
            "for": "30m",
            "labels": {"severity": "warning"},
            "annotations": {
                "summary": "Disk on {{ $labels.instance }} filling up",
                "description": "Disk {{ $labels.mountpoint }} predicted full in < 4h",
            }
        }
    },
    "service_down": {
        "description": "Service has no healthy instances",
        "tags": ["availability", "uptime", "blackbox"],
        "template": {
            "alert": "ServiceDown",
            "expr": 'up{{job="{service}"}} == 0',
            "for": "2m",
            "labels": {"severity": "critical"},
            "annotations": {
                "summary": "{service} is down",
                "description": "No healthy instances of {service} detected for 2+ minutes",
            }
        }
    },
}

---
### Then inject matching templates into the agent context:
```
# In agent.py — add to run_agent_query when the query involves rule creation
import difflib
from rule_library import RULE_LIBRARY

def find_relevant_templates(query: str, top_k: int = 2) -> list[dict]:
    """Simple keyword match to find relevant rule templates."""
    query_lower = query.lower()
    scored = []
    for key, rule in RULE_LIBRARY.items():
        tags  = rule["tags"]
        score = sum(1 for tag in tags if tag in query_lower)
        score += 2 if key.replace("_", " ") in query_lower else 0
        if score > 0:
            scored.append((score, key, rule))
    scored.sort(reverse=True)
    return [r for _, _, r in scored[:top_k]]


def enrich_with_templates(query: str) -> str:
    """Prepend relevant rule templates to the query as context."""
    templates = find_relevant_templates(query)
    if not templates:
        return query

    context = "\n\n## Relevant rule templates from our library\n"
    for t in templates:
        context += f"\n### {t['description']}\n"
        context += f"Tags: {', '.join(t['tags'])}\n"
        context += f"Template:\n```yaml\n"
        import yaml
        context += yaml.dump(t['template'], default_flow_style=False)
        context += "```\n"
        context += "Adapt this template to the user's specific parameters.\n"

    return context + f"\n## User request\n{query}"
```

### Use it in the agentic loop:
```aiignore
# In run_agent_query, before appending to messages:
enriched_query = enrich_with_templates(query)
history.append({"role": "user", "content": enriched_query})
```

