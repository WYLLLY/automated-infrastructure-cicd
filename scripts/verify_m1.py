"""Live proof: run from a fresh clone using only its disposable infrastructure."""

import argparse
import http.client
import ipaddress
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path
from uuid import UUID, uuid4

from lab import CHECK_PORTS, Deployment, LocalLab, PORTS, local_socket


def response(target, method, path, body=None, headers=None, *, decode=True):
    connection = http.client.HTTPConnection(target.bind, target.port, timeout=2)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        result = connection.getresponse()
        payload = result.read()
        return result.status, json.loads(payload) if decode else payload
    finally:
        connection.close()


def wait_for(check, expected, description):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            if check() == expected:
                return
        except (OSError, ValueError, http.client.HTTPException):
            # Nginx can return a transitional non-JSON response while starting.
            pass
        time.sleep(0.25)
    raise RuntimeError(f"timed out waiting for {description}")


def inspect(lab, resource, name):
    return json.loads(lab.docker(resource, "inspect", name, capture_output=True).stdout)[0]


def verify_stack(lab):
    target = lab.target
    for name, internal in ((target.back, True), (target.edge, False)):
        network = inspect(lab, "network", name)
        assert network["Internal"] is internal and network["Driver"] == "bridge"
    state_path = target.state_dir / "infra.tfstate"
    state = json.loads(state_path.read_bytes())
    # New OpenTofu encrypted-state envelope, not resource/secret JSON.
    assert "encrypted_data" in state and "resources" not in state
    stdout = lab.compose("ps", "--all", "--quiet", capture_output=True).stdout.decode()
    containers = [inspect(lab, "container", cid) for cid in stdout.split()]
    services = {c["Config"]["Labels"]["com.docker.compose.service"]: c for c in containers}
    assert set(services) == {"api", "db", "redis", "relay", "worker", "migrate", "gateway"}
    for service, container in services.items():
        settings = container["HostConfig"]
        expected = [target.back, target.edge] if service == "api" else [target.edge] if service == "gateway" else [target.back]
        assert set(container["NetworkSettings"]["Networks"]) == set(expected)
        expected_ports = {"8080/tcp": [{"HostIp": target.bind, "HostPort": str(target.port)}]} if service == "gateway" else {}
        assert (settings["PortBindings"] or {}) == expected_ports
        assert not settings["Privileged"] and settings["NetworkMode"] != "host"
    assert any(m.get("Name") == target.database_volume for m in services["db"]["Mounts"])
    wait_for(lambda: response(target, "GET", "/ready"), (200, {"status": "ready"}), target.name)
    assert response(target, "GET", "/metrics", decode=False)[0] == 404
    assert response(target, "GET", "/metrics/", decode=False)[0] == 404
    assert response(target, "GET", "/%6detrics", decode=False)[0] == 404
    plan = lab.tofu("plan", "-detailed-exitcode", "-input=false", "-no-color",
                    capture_output=True, text=True)
    assert "No changes." in plan.stdout
    recap = lab.configure(capture_output=True, text=True)
    assert re.search(r"changed=0\s+unreachable=0\s+failed=0", recap.stdout)
    print(f"{target.name}: topology, encrypted state, gateway, zero-drift plan and idempotent config verified")
    return services["api"], services["worker"]


def verify_private_networks(labs, inventory):
    """Probe only exact API addresses of these three just-verified lab stacks."""
    addresses = []
    workers = []
    for lab, (api, worker) in zip(labs, inventory, strict=True):
        addr = api["NetworkSettings"]["Networks"][lab.target.back]["IPAddress"]
        ipv4 = ipaddress.IPv4Address(addr)
        assert any(ipv4 in block for block in RFC1918)
        addresses.append(str(ipv4))
        workers.append(worker["Id"])
    assert len(set(addresses)) == len(labs)
    code = (
        "import socket, sys\n"
        "try:\n"
        "    with socket.create_connection((sys.argv[1], 8000), timeout=1): pass\n"
        "except OSError:\n"
        "    print('blocked')\n"
        "else:\n"
        "    print('open')\n"
    )
    for source, lab in enumerate(labs):
        for destination in (source, *(i for i in range(len(labs)) if i != source)):
            reply = lab.docker("exec", workers[source], "python", "-c", code,
                               addresses[destination], capture_output=True, text=True)
            assert reply.stdout.strip() == ("open" if source == destination else "blocked"), (
                lab.target.name, labs[destination].target.name
            )
    print("Three positive own-backend connections and six blocked cross-environment connections")


RFC1918 = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def clean_existing(lab):
    # The fresh checkout's own verified project name is the only resource prefix.
    lab.down()
    if (lab.target.state_dir / "infra.tfstate").is_file():
        lab.tofu("destroy", "-input=false", "-auto-approve")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docker-socket", required=True)
    parser.add_argument("--provider-mirror", type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error("verification requires assertions; do not use optimized mode")
    for port in CHECK_PORTS.values():
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", port))
    os.umask(0o077)
    root = Path(__file__).resolve().parents[1]
    if (root / ".lab").exists():
        parser.error("use a fresh checkout with no .lab; this test removes its own volumes")
    host = local_socket(args.docker_socket)
    labs = [LocalLab(Deployment(root, name, namespace="m1-check"), host, args.provider_mirror) for name in PORTS]
    active = []
    inventory = []
    try:
        for lab in labs:
            active.append(lab)
            lab.up()
            inventory.append(verify_stack(lab))
        verify_private_networks(labs, inventory)
        dev, staging, prod_sim = labs
        code, order = response(dev.target, "POST", "/orders",
                               body=json.dumps({"sku": "demo-widget", "quantity": 1}),
                               headers={
                                   "Content-Type": "application/json",
                                   "Idempotency-Key": f"p11-{uuid4().hex}",
                                   "Authorization": f"Bearer {dev.env['LAB_CLIENT_A_TOKEN']}",
                               })
        assert code == 202
        assert str(UUID(order["id"])) == order["id"]
        path = f"/orders/{order['id']}"
        wait_for(lambda: response(dev.target, "GET", path)[1].get("state"), "RESERVED", "worker reservation")
        assert response(staging.target, "GET", path)[0] == 404
        assert response(prod_sim.target, "GET", path)[0] == 404
        dev.down()
        for kind, name in (("network", dev.target.back), ("network", dev.target.edge), ("volume", dev.target.database_volume)):
            inspect(dev, kind, name)  # Compose down must not delete Tofu-owned resources.
        dev.up()
        wait_for(lambda: response(dev.target, "GET", path)[1].get("state"), "RESERVED", "retained state")
        print("HTTP order completed, remained private to dev, and survived Compose down/up")
    finally:
        failed = []
        for lab in reversed(active):
            try:
                clean_existing(lab)
            except (OSError, subprocess.SubprocessError, ValueError):
                failed.append(lab.target.project)
        if failed:
            raise RuntimeError(f"cleanup incomplete in these lab projects: {', '.join(failed)}")


if __name__ == "__main__":
    main()
