"""Evaluate provided lab observations offline; never generate load or faults."""

import json
import sys

from reliability_lab.measurement import Observation, recovery_result

MAX_INPUT_BYTES = 2_000_000


def evaluate_recovery(data):
    if data["source"] not in {"synthetic", "measured_lab"}:
        raise ValueError("state whether observations are synthetic or measured in the lab")
    invariant = data["invariants_intact"]
    if invariant is not None and type(invariant) is not bool:
        raise ValueError("invariants_intact must be true, false, or null")
    return {
        "source_declared_by_caller": data["source"],
        "production_sla": False,
        "sample_count": len(data["observations"]),
        "result": recovery_result(
            [Observation(**item) for item in data["observations"]],
            restored_at=data["restored_at"],
            drained_at=data["drained_at"],
            invariants_intact=invariant,
        ),
    }


def main():
    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("lab recovery report input is too large")
    result = evaluate_recovery(json.loads(raw))
    print(json.dumps(result, indent=2, sort_keys=True))
    if result["result"]["status"] == "fail":
        sys.exit(1)


if __name__ == "__main__":
    main()
