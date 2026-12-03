#!/usr/bin/env python3
"""Validate a Valtoryn parameter registry file against its JSON Schema.

Usage:
  python tools/check_params.py config/parameters/ref-amr-diff-v1.yaml
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "schemas" / "parameter-registry.schema.json"


def check(path: Path) -> list[str]:
    errors: list[str] = []
    try:
        import jsonschema
    except ImportError:
        # fall back to a minimal structural check when jsonschema is absent
        doc = yaml.safe_load(path.read_text())
        params = doc.get("parameters", []) if isinstance(doc, dict) else doc
        if not isinstance(params, list):
            return ["top level must be a mapping with 'parameters' list"]
        required = {"name", "value", "unit", "source"}
        allowed = required | {"source_ref", "calibration_id", "applies_to", "notes"}
        for i, p in enumerate(params):
            missing = required - set(p)
            extra = set(p) - allowed
            if missing:
                errors.append(f"parameters[{i}]: missing {sorted(missing)}")
            if extra:
                errors.append(f"parameters[{i}]: unexpected keys {sorted(extra)}")
        return errors

    schema = yaml.safe_load(SCHEMA_PATH.read_text())
    doc = yaml.safe_load(path.read_text())
    params = doc.get("parameters") if isinstance(doc, dict) else doc
    if params is None:
        return ["top level must be a mapping with 'parameters' list"]
    for i, p in enumerate(params):
        for err in jsonschema.Draft202012Validator(schema).iter_errors(p):
            errors.append(f"parameters[{i}] ({p.get('name','?')}): {err.message}")
    return errors


def main(argv: list[str]) -> int:
    path = Path(argv[1]) if len(argv) > 1 else ROOT / "config" / "parameters" / "ref-amr-diff-v1.yaml"
    errors = check(path)
    if errors:
        for e in errors:
            print(f"ERROR: {e}")
        return 1
    print(f"OK: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
