"""Allowlist and outcome rules shared by measurements and their tests."""

TARGETS = frozenset({"http://api:8000", "http://127.0.0.1:28072"})


def verify_target(target: str | None, mode: str | None) -> str:
    if mode != "isolated" or target not in TARGETS:
        raise ValueError("the performance profile requires the fixed disposable lab API")
    return target


def unexpected_http_outcome(
    status: int, expected_status: int, *, timed_out: bool = False
) -> str | None:
    if timed_out:
        return "timeout"
    if not status:
        return "transport_error"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "server_error"
    if status != expected_status:
        return "unexpected"
    return None


def evaluate_order(body, expected_id, expected_quantity, *, expected_rejection=False):
    """Classify a recognized response body against the synthetic request."""
    from uuid import UUID

    try:
        identity = str(UUID(body["id"]))
        valid = (
            body["sku"] == "demo-widget"
            and body["state"] in {"WAITING", "RESERVED", "REJECTED"}
            and type(body["quantity"]) is int
            and body["quantity"] == expected_quantity
            and (expected_id is None or expected_id == identity)
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return "unexpected", None
    if not valid:
        return "unexpected", None
    if body["state"] == "REJECTED":
        return ("expected_business", identity) if expected_rejection else ("unexpected", None)
    if expected_rejection:
        return "unexpected", None
    return "success", identity
