#!/usr/bin/env python3
"""Run Draft 2020-12 checks over the committed S1 metadata fixtures."""

from __future__ import annotations

import json
import sys
from importlib.metadata import version
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from manifest_fixtures import build_fixtures
from validate_s1 import apply_mutation


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "skills" / "ios-icon-studio" / "references" / "manifest-v1.schema.json"
MATRIX = ROOT / "evals" / "manifest-contract-cases.json"


def main() -> int:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    matrix = json.loads(MATRIX.read_text(encoding="utf-8"))
    fixtures = build_fixtures(matrix, ROOT)

    for fixture_id, manifest in fixtures.items():
        errors = list(validator.iter_errors(manifest))
        if errors:
            raise ValueError(f"schema rejected {fixture_id}: {errors[0].message}")

    schema_negative_count = 0
    for case in matrix["negative_mutations"]:
        if case["layer"] != "schema-and-cross-field":
            continue
        mutated = apply_mutation(fixtures[case["fixture"]], case["mutation"])
        if not list(validator.iter_errors(mutated)):
            raise ValueError(f"schema accepted required negative case: {case['id']}")
        schema_negative_count += 1

    positive_mutation_count = 0
    for case in matrix.get("positive_mutations", []):
        mutated = apply_mutation(fixtures[case["fixture"]], case["mutation"])
        errors = list(validator.iter_errors(mutated))
        if errors:
            raise ValueError(f"schema rejected positive case {case['id']}: {errors[0].message}")
        positive_mutation_count += 1

    print(f"JSON Schema Draft 2020-12: PASS; jsonschema={version('jsonschema')}")
    print(f"Positive manifest cases: PASS ({len(fixtures)})")
    print(f"Schema negative controls: PASS ({schema_negative_count})")
    print(f"Positive owner-decision mutations: PASS ({positive_mutation_count})")
    print("Validation is metadata-only; no file bytes or package archives were inspected.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        print(f"JSON Schema validation: FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1)
