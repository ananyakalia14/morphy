"""Regenerate the raw OpenAPI v1 snapshot for an explicitly reviewed change.

Run from the repository root: python backend/scripts/export_openapi.py
Install backend/requirements.txt first. No database or model configuration needed.
"""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from app.main import app

if __name__ == "__main__":
    target = ROOT / "docs" / "contracts" / "openapi.v1.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(target)
