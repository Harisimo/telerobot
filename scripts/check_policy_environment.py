#!/usr/bin/env python3
"""Check a policy's installed runtime prerequisites without loading weights."""

import argparse
import json
from pathlib import Path
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from launcher.training_configuration import policy_environment_status


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy", required=True)
    args = parser.parse_args()
    try:
        result = policy_environment_status(args.policy)
    except Exception as exc:
        result = {
            "available": False,
            "missing_dependencies": [],
            "message": f"Policy environment check failed: {type(exc).__name__}: {exc}",
        }
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0 if result.get("available") else 2


if __name__ == "__main__":
    raise SystemExit(main())
