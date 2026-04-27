
---
### Handle it into handle_nl_rule in agent.py before executing

```aiignore
import yaml
from validator import validate_rule

# After building the agent_query, parse the rule and validate it first
if intent in ("create_alert", "create_recording"):
    rule_dict = {
        "alert" if intent == "create_alert" else "record": rule_name,
        "expr":   expr,
        "for":    for_dur,
        "labels": {"severity": severity},
        "annotations": {"summary": summary, "description": description},
    }
    result = validate_rule(rule_dict)

    if result.warnings:
        for w in result.warnings:
            print(f"  {YELLOW}⚠{RESET}  {w}")

    if not result.valid:
        print(f"\n  {RED}✘ Rule failed validation:{RESET}")
        for e in result.errors:
            print(f"    • {e}")
        if not _confirm("Proceed anyway?"):
            return "Cancelled — rule did not pass validation."
```


### Summary — which layers to use
|Layer|Best for|Effort|
|---|---|---|
|System prompt enrichment|Org conventions, naming, standards|Minutes|
|Few-shot examples|Better NL → intent parsing accuracy|30 min|
|Rule template library|Consistent canonical patterns|Hours|
|Post-generation validation|Enforce standards programmatically|Hours|