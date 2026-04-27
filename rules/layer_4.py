# validator.py
from dataclasses import dataclass

@dataclass
class ValidationResult:
    valid:    bool
    errors:   list[str]
    warnings: list[str]

def validate_rule(rule: dict) -> ValidationResult:
    errors   = []
    warnings = []

    # Alerting rule checks
    if "alert" in rule:
        name = rule["alert"]

        # Naming: PascalCase
        if not name[0].isupper():
            errors.append(f"Alert name '{name}' must be PascalCase")

        # Mandatory labels
        labels = rule.get("labels", {})
        if "severity" not in labels:
            errors.append("Missing required label: severity")
        elif labels["severity"] not in ("info", "warning", "critical"):
            errors.append(f"Invalid severity: {labels['severity']}")

        # Mandatory annotations
        ann = rule.get("annotations", {})
        if "summary" not in ann:
            errors.append("Missing required annotation: summary")
        if "description" not in ann:
            warnings.append("Missing annotation: description (recommended)")

        # 'for' duration
        if "for" not in rule:
            warnings.append("No 'for' duration set — alert may be too noisy")
        else:
            duration = rule["for"]
            sev      = labels.get("severity", "")
            if sev == "critical" and duration not in ("1m","2m","3m","5m"):
                warnings.append(f"Critical alert 'for' duration '{duration}' seems long")

        # PromQL checks
        expr = rule.get("expr", "")
        if "irate(" in expr:
            warnings.append("Prefer rate() over irate() for alerting stability")
        if "[1m]" in expr:
            warnings.append("1m window is very short — consider 5m minimum for alerting")

    # Recording rule checks
    if "record" in rule:
        name = rule["record"]
        parts = name.split(":")
        if len(parts) != 3:
            errors.append(
                f"Recording rule '{name}' must follow level:metric:operation format"
            )

    return ValidationResult(valid=len(errors) == 0, errors=errors, warnings=warnings)