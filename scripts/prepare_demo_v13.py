"""Prepare a small repeatable functional demo through the public Core API.

This is not the frozen benchmark dataset loader. It never deletes existing data.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

from fulfillflow.access.client import session_headers

REFERENCE = "V13-FUNCTIONAL-DEMO-0001"
RECIPIENT = {
    "name": "Functional Demo Recipient",
    "email": "v13-demo@example.test",
    "postal_code": "09700-000",
    "city": "São Bernardo do Campo",
    "state": "SP",
}


class PreparationError(Exception):
    """Safe diagnostic for the CLI, independent of response bodies."""


async def prepare(client: httpx.AsyncClient) -> dict[str, Any]:
    """Resume creation using fixed public keys; reject conflicting existing records."""

    async def request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        uncertain = (
            "POST outcome uncertain. Check existing records before running preparation again."
        )
        try:
            response = await client.request(method, path, **kwargs)
        except httpx.RequestError as exc:
            if method == "POST":
                raise PreparationError(uncertain) from exc
            raise
        if method == "POST" and (response.is_server_error or response.status_code == 408):
            raise PreparationError(uncertain)
        response.raise_for_status()
        return dict(response.json())

    orders = await request("GET", "/api/v1/orders", params={"external_reference": REFERENCE})
    matches = [item for item in orders["items"] if item["external_reference"] == REFERENCE]
    order = (
        matches[0]
        if matches
        else await request(
            "POST", "/api/v1/orders", json={"external_reference": REFERENCE, "recipient": RECIPIENT}
        )
    )
    if order["recipient"] != RECIPIENT or order["status"] == "CANCELLED":
        raise ValueError("The demo Order conflicts with the expected public data.")
    if order["status"] == "CREATED":
        order = await request("POST", f"/api/v1/orders/{order['id']}/confirm")
    shipments = []
    for carrier, code in (("carrier-alpha", "V13ALPHA0001"), ("carrier-beta", "V13BETA0001")):
        expected = {
            "order_id": order["id"],
            "carrier_code": carrier,
            "tracking_code": code,
            "estimated_delivery_date": "2026-09-15",
        }
        found = await request(
            "GET", "/api/v1/shipments", params={"carrier_code": carrier, "tracking_code": code}
        )
        matches = [item for item in found["items"] if item["tracking_code"] == code]
        shipment = (
            matches[0] if matches else await request("POST", "/api/v1/shipments", json=expected)
        )
        if any(shipment[key] != value for key, value in expected.items()):
            raise ValueError("A demo Shipment conflicts with the expected public data.")
        shipments.append({key: shipment[key] for key in ("id", "carrier_code", "tracking_code")})
    return {"order_id": order["id"], "external_reference": REFERENCE, "shipments": shipments}


async def _run(base_url: str) -> dict[str, Any]:
    cookie_file = os.environ.get("FULFILLFLOW_SESSION_FILE")
    login = "Run scripts/login_operator.py as operator and set FULFILLFLOW_SESSION_FILE."
    if not cookie_file:
        raise PreparationError(login)
    try:
        headers = session_headers(Path(cookie_file), base_url)
    except (OSError, ValueError) as exc:
        raise PreparationError(f"Session file unavailable or invalid. {login}") from exc
    async with httpx.AsyncClient(base_url=base_url, timeout=30, headers=headers) as client:
        return await prepare(client)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:8000")
    arguments = parser.parse_args()
    try:
        result = asyncio.run(_run(arguments.base_url))
    except PreparationError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        hint = {
            401: "Run scripts/login_operator.py again as operator.",
            403: "Check the operator role and CSRF token.",
        }.get(status, "Check the application and existing demo records.")
        print(f"Functional preparation failed (HTTP {status}). {hint}", file=sys.stderr)
        return 1
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        # Neither credentials nor the peer's unsanitized response are printed.
        print(f"Functional preparation failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
