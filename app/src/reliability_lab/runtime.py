import os
import re
from dataclasses import dataclass

# Only this Compose topology and disposable loopback listeners are supported.
# Do not pass client libraries raw URLs with DSN options, query strings, escapes,
# redirects or alternate hosts that could reinterpret a validated destination.
LOOPBACK = r"(?:127\.0\.0\.1|localhost)"
DB_TARGET = re.compile(rf"postgresql://(?:lab|agent)@(?:db:5432|{LOOPBACK}:2[0-9]{{4}})/lab")
REDIS_TARGET = re.compile(rf"redis://(?:redis:6379|redis-proxy:16379|{LOOPBACK}:2[0-9]{{4}})/0")
API_TARGET = re.compile(rf"http://(?:api:8000|{LOOPBACK}:(?:8080|2[0-9]{{4}}))")


def _lab_url(value: str, pattern: re.Pattern[str], component: str) -> str:
    if pattern.fullmatch(value) is None:
        raise ValueError(f"{component} requires an isolated lab destination")
    return value


def validate_database_url(value: str) -> str:
    return _lab_url(value, DB_TARGET, "Database")


def assert_no_ambient_pg_routing() -> None:
    if any(os.getenv(name) for name in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE")):
        raise ValueError("Database requires isolated lab routing without ambient libpq overrides")


def validate_redis_url(value: str) -> str:
    return _lab_url(value, REDIS_TARGET, "Redis")


def validate_api_url(value: str) -> str:
    return _lab_url(value, API_TARGET, "API")


@dataclass(frozen=True)
class Settings:
    database_url: str
    redis_url: str

    @classmethod
    def from_env(cls):
        return cls(
            validate_database_url(os.environ["DATABASE_URL"]),
            validate_redis_url(os.environ["REDIS_URL"]),
        )
