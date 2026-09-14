"""Consume Backend's cached GET /api/models/preflight contract without model calls."""
import json
import math
import os
from urllib import error, request

MAX_RESPONSE = 1024 * 1024
TIERS = {"frontier", "standard", "fast", "local"}


def valid_price(value):
    if value is None:
        return True
    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(api_url, timeout):
    headers = {"Accept": "application/json"}
    token = os.environ.get("AGENTDESK_DOCTOR_API_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    req = request.Request(api_url.rstrip("/") + "/api/models/preflight",
                          headers=headers, method="GET")
    try:
        with request.build_opener(request.ProxyHandler({}), NoRedirect).open(req, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise ValueError("response size")
        return json.loads(body), None
    except error.HTTPError as exc:
        if exc.code in (401, 403):
            return None, (2, "preflight", "Backend rejected authentication; check AGENTDESK_DOCTOR_API_TOKEN.")
        return None, (5, "preflight", "Backend preflight request failed; check the supplied URL and installed version.")
    except (OSError, ValueError):
        return None, (5, "preflight", "No valid preflight response; check the supplied URL and retry.")


def inspect(data):
    """Return safe findings; route eligibility never implies verified credentials."""
    malformed = [(5, "preflight", "Unexpected preflight response; update the CLI and backend together.")]
    if (not isinstance(data, dict) or type(data.get("ok")) is not bool
            or data.get("offline") is not True or not isinstance(data.get("tiers"), list)
            or not data["tiers"]):
        return malformed
    rows, seen = data["tiers"], set()
    findings = []
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("tier"), str)
                or row["tier"] in seen
                or any(type(row.get(key)) is not bool for key in ("ok", "credential_available", "model_known"))
                or not isinstance(row.get("spec"), str)):
            return malformed
        tier = row["tier"]
        seen.add(tier)
        if tier not in TIERS:
            findings.append((2, "tier mapping", "Backend reported an unknown configured tier; correct Settings > Models."))
            continue
        prices, route = row.get("pricing"), row.get("route")
        if prices is None or route is None:
            if row["ok"] or prices is not None or route is not None or not isinstance(row.get("error"), str):
                return malformed
            findings.append((2, tier, "Invalid configured route; correct this tier in Settings > Models."))
            continue
        if (not isinstance(prices, dict) or not isinstance(route, dict)
                or prices.get("source") not in ("catalog", "unknown")
                or not {"input_per_m", "output_per_m"} <= prices.keys()):
            return malformed
        values = [prices[key] for key in ("input_per_m", "output_per_m")]
        if any(not valid_price(value) for value in values):
            return malformed
        if not row["ok"]:
            findings.append((2, tier, "No eligible cached route; check account configuration and provider recovery in Settings > Models."))
        else:
            findings.append((0, tier, "Configured route is eligible using cached state; credential validity, credit and availability remain unverified."))
        if not row["model_known"]:
            findings.append((3, tier, "Model is absent from the cached catalog; model support is unverified."))
        if any(value is None for value in values) or prices["source"] == "unknown":
            findings.append((3, tier, "Pricing is unknown; null prices are not treated as free."))
        else:
            findings.append((0, tier, f"Catalog USD per million tokens: input {values[0]:g}, output {values[1]:g}."))
    if not TIERS <= seen or data["ok"] != all(row["ok"] for row in rows):
        return malformed
    return findings
