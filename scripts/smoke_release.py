"""Inside the candidate container: no Docker socket and no external network."""

import http.client
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

if os.geteuid() == 0:
    raise RuntimeError("the approved runtime must be non-root")
for path in (Path("/app/src/reliability_lab/api.py"), Path("/app/sql/001_initial.sql")):
    details = path.stat()
    if details.st_uid != 0 or details.st_mode & 0o022 or not os.access(path, os.R_OK):
        raise RuntimeError("committed runtime code and SQL must be root-owned and non-root-readable")

env = dict(
    os.environ,
    DATABASE_URL="postgresql://lab@db:5432/lab",
    REDIS_URL="redis://redis:6379/0",
    LAB_CLIENT_A_TOKEN=secrets.token_urlsafe(32),
    LAB_CLIENT_B_TOKEN=secrets.token_urlsafe(32),
)
service = subprocess.Popen(
    [sys.executable, "-m", "uvicorn", "reliability_lab.api:create_app", "--factory", "--host", "127.0.0.1", "--port", "18080"],
    env=env,
)
try:
    until = time.monotonic() + 15
    while time.monotonic() < until:
        if service.poll() is not None:
            raise RuntimeError("candidate runtime process exited")
        connection = http.client.HTTPConnection("127.0.0.1", 18080, timeout=1)
        try:
            connection.request("GET", "/live")
            response = connection.getresponse()
            if response.status != 200 or json.loads(response.read()) != {"status": "live"}:
                raise RuntimeError("candidate did not satisfy the liveness contract")
            print("Exact loaded image: non-root HTTP liveness passed with network disabled.")
            break
        except (ConnectionError, TimeoutError):
            time.sleep(0.2)
        finally:
            connection.close()
    else:
        raise RuntimeError("candidate did not become live")
finally:
    service.terminate()
    try:
        service.wait(timeout=5)
    except subprocess.TimeoutExpired:
        service.kill()
        service.wait(timeout=5)
