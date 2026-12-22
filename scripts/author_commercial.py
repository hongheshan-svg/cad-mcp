"""Generate a commercial CAD work-order submission from the public brief and JSON Schema."""
from __future__ import annotations

import argparse
import os
from pathlib import Path

import httpx

from cadmcp.acceptance_case import WORK_ORDER_PAD_COUNTS
from cadmcp.authoring import author_submission


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cad", choices=WORK_ORDER_PAD_COUNTS, required=True)
    parser.add_argument("--base-url", required=True, help="OpenAI-compatible base URL, including /v1")
    parser.add_argument("--model", required=True)
    parser.add_argument("--output", required=True, type=Path, help="new evidence directory")
    parser.add_argument("--api-key-env", help="environment variable holding the endpoint's API key")
    parser.add_argument("--json-schema", action="store_true", help="request schema-constrained output from a compatible endpoint")
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=180, help="timeout in seconds for each model request")
    args = parser.parse_args()
    api_key = os.environ.get(args.api_key_env, "") if args.api_key_env else None
    if args.api_key_env and not api_key:
        parser.error(f"environment variable {args.api_key_env!r} is empty or unset")
    if args.timeout <= 0 or args.attempts < 1:
        parser.error("--timeout must be positive and --attempts must be at least 1")
    brief = (Path(__file__).resolve().parents[1] / "docs" / "COMMERCIAL_BRIEF.md").read_text(encoding="utf-8")
    try:
        with httpx.Client(timeout=args.timeout) as client:
            report = author_submission(brief, cad=args.cad, model=args.model, base_url=args.base_url,
                                       output=args.output, client=client, api_key=api_key, attempts=args.attempts,
                                       json_schema=args.json_schema)
    except (FileExistsError, ValueError) as exc:
        parser.error(str(exc))
    print(args.output / "authoring.json")
    return {"accepted": 0, "interrupted": 130}.get(report["status"], 1)


if __name__ == "__main__":
    raise SystemExit(main())
