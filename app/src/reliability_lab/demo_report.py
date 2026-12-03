"""Render a self-contained HTML companion to an untouched lab JSON report."""

import argparse
import hashlib
import html
import json
from pathlib import Path


_NOTES = {
    "smoke": {
        "smoke": "This exercise verifies the report pipeline; it does not evaluate reference SLOs."
    },
    "baseline": {
        "inconclusive": "The run does not qualify as reference SLO evidence.",
        "pass": "The supplied lab report records a pass for the reference thresholds.",
        "fail": "The supplied lab report records a failure against the reference thresholds.",
    },
    "stress-envelope": {
        "exploratory": "This run describes a bounded workload, not maximum capacity."
    },
}


def _reject_constant(token):
    raise ValueError(f"non-finite JSON value: {token}")


def render_report(raw: bytes) -> str:
    """Validate semantics and display exactly the source report, never a new verdict."""
    try:
        report = json.loads(raw, parse_constant=_reject_constant)
        profile = report["profile"]["name"]
        status = report["result"]["status"]
        notes = _NOTES[profile][status]
        samples = report["result"]["samples"]
        revision = report["revision"]
        recovery = report["recovery"]
        if (
            type(samples) is not int or samples < 0
            or not isinstance(revision, str) or not revision
            or report["production_sla"] is not False
            or recovery != "not measured by this profile"
        ):
            raise ValueError("invalid provenance or sample count")
        canonical = json.dumps(report, ensure_ascii=True, indent=2, sort_keys=True, allow_nan=False)
    except (KeyError, TypeError, UnicodeError, RecursionError, ValueError) as error:
        raise ValueError("invalid lab performance report") from error

    digest = hashlib.sha256(raw).hexdigest()
    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Distributed Reliability Lab | Run report</title>
<style>
body{{max-width:62rem;margin:3rem auto;padding:0 1.25rem;font:1rem/1.5 system-ui;color:#17233b}}
dd{{margin-bottom:.55rem;overflow-wrap:anywhere}} pre{{white-space:pre-wrap;overflow-wrap:anywhere}}
</style>
<main>
<h1>Distributed Reliability Lab</h1>
<p><strong>{status.upper()}</strong> · {profile} · {samples} measured attempts</p>
<p>{notes} Not a production SLA.</p>
<dl><dt>Source revision</dt><dd>{html.escape(revision)}</dd>
<dt>Recovery</dt><dd>{html.escape(recovery)}</dd><dt>Source JSON SHA-256</dt><dd>{digest}</dd></dl>
<h2>Source report</h2><pre>{html.escape(canonical)}</pre>
</main>
</html>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    try:
        print(render_report(args.source.read_bytes()), end="")
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
