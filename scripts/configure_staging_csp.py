"""Fail-closed staging CSP configurator.

Generates a staging-only Vercel manifest from `vercel.json` without modifying
production `vercel.json` or `frontend/vercel.json`. Refuses wildcards, HTTP,
localhost, and the production backend origin so staging can never accidentally
connect to production.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from pathlib import Path

PROD_API_ORIGIN = "https://marine-pollution-intelligence-api.onrender.com"


def validate_staging_origin(origin: str) -> str:
    clean = (origin or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("STAGING_API_ORIGIN must be an explicit https:// origin (no path or trailing wildcard).")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("STAGING_API_ORIGIN must not include a path, query string, or fragment.")
    if "*" in clean:
        raise ValueError("STAGING_API_ORIGIN must not contain wildcards.")
    host = parsed.hostname.lower() if parsed.hostname else ""
    if host in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("STAGING_API_ORIGIN must not point to loopback/localhost.")
    if clean.lower() == PROD_API_ORIGIN.lower():
        raise ValueError("STAGING_API_ORIGIN must not equal the production API origin.")
    return clean


def build_staging_vercel_config(base_config: dict, staging_api_origin: str) -> dict:
    clean_origin = validate_staging_origin(staging_api_origin)
    out = json.loads(json.dumps(base_config))
    replaced = False
    for rule in out.get("headers", []):
        for header in rule.get("headers", []):
            if header.get("key", "").lower() == "content-security-policy":
                val = str(header["value"])
                if PROD_API_ORIGIN not in val:
                    raise ValueError("Base vercel.json CSP does not contain expected production origin marker.")
                header["value"] = val.replace(PROD_API_ORIGIN, clean_origin)
                replaced = True
    if not replaced:
        raise ValueError("No Content-Security-Policy header found in base vercel.json.")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate isolated staging Vercel CSP config.")
    parser.add_argument("--staging-api-origin", required=True, help="Explicit HTTPS origin of staging API.")
    parser.add_argument("--base", default="vercel.json", help="Production vercel.json template path.")
    parser.add_argument("--out", default="vercel.staging.json", help="Output staging manifest path.")
    args = parser.parse_args(argv)

    base_path = Path(args.base)
    out_path = Path(args.out)
    base_cfg = json.loads(base_path.read_text(encoding="utf-8"))
    staging_cfg = build_staging_vercel_config(base_cfg, args.staging_api_origin)
    out_path.write_text(json.dumps(staging_cfg, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote staging CSP manifest to {out_path} (connect-src scoped to {args.staging_api_origin.rstrip('/')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
