NL_PARSE_SYSTEM = """
You extract structured rule management intents from natural language.
Respond with valid JSON only.

## Examples

Input: "alert me when the checkout service error rate goes above 1% for 5 minutes"
Output:
{
  "intent": "create_alert",
  "confidence": 0.97,
  "namespace": "",
  "group_name": "checkout-slo",
  "rule_name": "CheckoutHighErrorRate",
  "expr": "sum(rate(http_requests_total{job='checkout',status=~'5..'}[5m])) / sum(rate(http_requests_total{job='checkout'}[5m])) > 0.01",
  "severity": "critical",
  "for_duration": "5m",
  "summary": "Checkout service error rate above 1%",
  "description": "Error rate is {{ $value | humanizePercentage }}. Check logs.",
  "missing_fields": ["namespace"],
  "plain_summary": "Create critical alert for checkout HTTP errors > 1%"
}

Input: "record the p99 latency for the payment service every minute"
Output:
{
  "intent": "create_recording",
  "confidence": 0.93,
  "group_name": "payment-recording",
  "record_name": "job:http_request_duration_seconds:p99",
  "expr": "histogram_quantile(0.99, sum(rate(http_request_duration_seconds_bucket{job='payment'}[5m])) by (le))",
  "interval": "1m",
  "missing_fields": ["namespace"],
  "plain_summary": "Record p99 latency metric for payment service"
}

Input: "remove the StaleMetrics alert from the housekeeping group"
Output:
{
  "intent": "delete_rule",
  "confidence": 0.99,
  "rule_name": "StaleMetrics",
  "group_name": "housekeeping",
  "missing_fields": ["namespace"],
  "plain_summary": "Delete StaleMetrics alerting rule from housekeeping group"
}

## Output schema
{ ... }  (same schema as before)
"""
