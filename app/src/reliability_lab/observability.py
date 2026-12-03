"""Bounded lab HTTP and process metrics; never label raw paths or identifiers."""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

ROUTES = {"/orders": "orders", "/orders/{order_id}": "order", "/ready": "ready", "/live": "live"}
METHODS = frozenset({"GET", "POST"})
DURATION_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 2.0)
STATE_VALUES = {"CLOSED": 0, "OPEN": 1, "HALF_OPEN": 2}


def status_outcome(status: int) -> str:
    if 200 <= status < 300:
        return "served"
    if status == 409:
        return "conflict"
    if status == 429:
        return "rate_limited"
    if 500 <= status:
        return "server_error"
    if 400 <= status:
        return "client_error"
    return "other_status"


def route_label(route: str | None) -> str:
    return ROUTES.get(route, "other")


class HttpMetrics:
    def __init__(self):
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "lab_http_requests", "HTTP requests by fixed route, method and outcome",
            ("route", "method", "outcome"), registry=self.registry,
        )
        self.duration = Histogram(
            "lab_http_request_duration_seconds", "HTTP handler latency over all outcomes",
            ("route", "method"), buckets=DURATION_BUCKETS, registry=self.registry,
        )
        self.backlog = Gauge(
            "lab_waiting_orders", "Count of WAITING orders sampled from PostgreSQL",
            registry=self.registry,
        )
        self.age = Gauge(
            "lab_oldest_waiting_seconds", "Age of oldest WAITING order",
            registry=self.registry,
        )
        self.sample_success = Gauge(
            "lab_backlog_sample_success", "Whether the last PostgreSQL backlog sample succeeded",
            registry=self.registry,
        )

    def observe(self, route, method, status, seconds):
        label = route_label(route)
        method = method if method in METHODS else "other"
        self.requests.labels(label, method, status_outcome(status)).inc()
        self.duration.labels(label, method).observe(seconds)

    def update_backlog(self, snapshot):
        if snapshot is None:
            self.sample_success.set(0)
            return
        count, age = snapshot
        self.backlog.set(count)
        self.age.set(age)
        self.sample_success.set(1)

    def render(self):
        return generate_latest(self.registry)


class ProcessMetrics:
    def __init__(self, component):
        if component not in {"relay", "worker"}:
            raise ValueError("unknown observability component")
        self.registry = CollectorRegistry()
        self._circuit = Gauge(
            "lab_circuit_state", "Circuit state: 0 closed, 1 open, 2 half-open",
            ("component",), registry=self.registry,
        ).labels(component)
        self._retries = Counter(
            "lab_dependency_retries", "Retry attempts scheduled for transient dependencies",
            ("component",), registry=self.registry,
        ).labels(component)
        self._transitions = Counter(
            "lab_circuit_transitions", "Circuit state transitions",
            ("component", "state"), registry=self.registry,
        )
        self.component = component
        self._circuit.set(0)

    def retry_scheduled(self):
        self._retries.inc()

    def state_changed(self, current):
        self._circuit.set(STATE_VALUES[current])
        self._transitions.labels(self.component, current).inc()
