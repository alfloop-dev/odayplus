#!/usr/bin/env python3
"""Classify a proposed change as development tooling or product/mixed.

The result is intentionally fail-closed: only paths explicitly listed in the
checked-in manifest are development tooling.  Product and unknown paths must
retain the product reviewer gate.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MANIFEST = ROOT / "config/change-review-scopes.json"


def load_manifest(path: Path = DEFAULT_MANIFEST) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: manifest must be a JSON object")
    tooling = payload.get("development_tooling")
    if not isinstance(tooling, dict):
        raise ValueError(f"{path}: development_tooling must be an object")
    return payload


def _matches_scope_rules(path: str, rules: dict[str, Any]) -> bool:
    exact_paths = {str(value) for value in rules.get("include_paths", [])}
    prefixes = tuple(
        str(value)
        for key in ("include_prefixes", "include_path_prefixes")
        for value in rules.get(key, [])
    )
    return path in exact_paths or path.startswith(prefixes)


def is_development_tooling_path(path: str, manifest: dict[str, Any]) -> bool:
    return _matches_scope_rules(path, manifest["development_tooling"])


def is_high_risk_product_path(path: str, manifest: dict[str, Any]) -> bool:
    rules = manifest.get("high_risk_product_review")
    if not isinstance(rules, dict):
        return True
    return _matches_scope_rules(path, rules)


def classify_paths(paths: list[str], manifest: dict[str, Any]) -> dict[str, Any]:
    normalized = sorted({path.strip() for path in paths if path.strip()})
    non_tooling = [
        path for path in normalized if not is_development_tooling_path(path, manifest)
    ]
    return {
        "scope": "development_tooling" if normalized and not non_tooling else "product_or_mixed",
        "paths": normalized,
        "non_tooling_paths": non_tooling,
    }


def classify_review_gate(paths: list[str], manifest: dict[str, Any]) -> dict[str, Any]:
    base = classify_paths(paths, manifest)
    if base["scope"] == "development_tooling":
        return {
            **base,
            "review_gate_mode": "development_tooling",
            "high_risk_paths": [],
        }
    high_risk_rules = manifest.get("high_risk_product_review")
    if not base["paths"] or not isinstance(high_risk_rules, dict):
        return {
            **base,
            "review_gate_mode": "high_risk_product",
            "high_risk_paths": list(base["non_tooling_paths"]),
        }
    high_risk_paths = [
        path for path in base["non_tooling_paths"] if is_high_risk_product_path(path, manifest)
    ]
    return {
        **base,
        "review_gate_mode": "high_risk_product" if high_risk_paths else "ci_verified_dev",
        "high_risk_paths": high_risk_paths,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paths-file", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument(
        "--mode",
        choices=("scope", "review-gate"),
        default="scope",
        help="Output contract: 'scope' (legacy CI scheduling) or 'review-gate' (includes Tier 0 ci_verified_dev).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    manifest = load_manifest(args.manifest)
    paths = args.paths_file.read_text(encoding="utf-8").splitlines()
    result = (
        classify_review_gate(paths, manifest)
        if args.mode == "review-gate"
        else classify_paths(paths, manifest)
    )
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
