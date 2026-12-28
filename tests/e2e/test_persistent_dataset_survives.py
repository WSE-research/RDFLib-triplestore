"""End-to-end test: a confirmed update survives the sudden end of the service."""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

pytestmark = pytest.mark.e2e

REPOSITORY = Path(__file__).resolve().parents[2]


def start(folder, port):
    environment = {**os.environ, "PORT": str(port), "PERSISTENT_DATASETS": "notes", "PERSISTENT_DIR": str(folder)}
    service = subprocess.Popen([sys.executable, "app.py"], cwd=REPOSITORY, env=environment)
    for _ in range(150):
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health/", trust_env=False, timeout=10).status_code == 200:
                return service
        except httpx.TransportError:
            time.sleep(0.2)
    service.kill()
    raise AssertionError("the service did not start")


def test_confirmed_updates_survive_a_kill(tmp_path):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    address = f"http://127.0.0.1:{port}/notes"
    service = start(tmp_path, port)
    try:
        for n in range(20):
            text = f"INSERT DATA {{ GRAPH <urn:graph:{n % 3}> {{ <urn:s:{n}> <urn:p> {n} }} }}"
            assert httpx.post(f"{address}/update", data={"update": text}, trust_env=False).status_code == 204
        service.kill()                                          # SIGKILL: no chance to tidy up
        service.wait()
        service = start(tmp_path, port)
        answer = httpx.post(f"{address}/query", data={"query": "SELECT ?o WHERE { GRAPH ?g { ?s <urn:p> ?o } }"},
                            headers={"accept": "application/sparql-results+json"}, trust_env=False)
        assert sorted(int(row["o"]["value"]) for row in answer.json()["results"]["bindings"]) == list(range(20))
        assert httpx.get(f"http://127.0.0.1:{port}/health/", trust_env=False).json()["notes"]["endpoint"]["extern_accessibility"] == "OK"
    finally:
        service.kill()
        service.wait()
