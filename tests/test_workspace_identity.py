import os
import subprocess
import sys


def test_workspace_identity_does_not_open_store_and_mutations_are_bound(tmp_path):
    code = """
from pathlib import Path
from fastapi.testclient import TestClient
from akousmata_app.server import app
with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
    identity = client.get('/owner/identity').json()
    assert identity['owner'] == 'akousmata' and len(identity['binding']) == 64
    assert not Path(__import__('os').environ['AKOUSMATA_PATH']).exists()
    assert client.post('/api/settings', json={}).status_code == 409
"""
    env = dict(os.environ)
    env.update(
        LISTENINGSTACK_WORKSPACE_ID="ws_0123456789abcdef01234567",
        LISTENINGSTACK_WORKSPACE_GENERATION="generation-one",
        AKOUSMATA_PATH=str(tmp_path / "memory"),
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_canonical_khipu_workspace_env_and_headers(tmp_path):
    code = """
from fastapi.testclient import TestClient
from akousmata_app.server import app
with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
    identity = client.get('/owner/identity').json()
    assert identity['owner'] == 'akousmata'
    assert identity['workspace_id'] == 'ws_khipu_canonical_0001'
    assert identity['generation'] == 'gen-khipu-1'
    assert client.put('/api/settings', json={}).status_code == 409
    khipu_headers = {
        'X-Khipu-Workspace': identity['workspace_id'],
        'X-Khipu-Generation': identity['generation'],
        'X-Khipu-Binding': identity['binding'],
    }
    assert client.put('/api/settings', json={}, headers=khipu_headers).status_code == 200
    dual_headers = {
        **khipu_headers,
        'X-Centaur-Workspace': identity['workspace_id'],
        'X-Centaur-Generation': identity['generation'],
        'X-Centaur-Binding': identity['binding'],
    }
    assert client.put('/api/settings', json={}, headers=dual_headers).status_code == 200
    conflict_headers = {**khipu_headers, 'X-Centaur-Workspace': 'ws_other'}
    assert client.put('/api/settings', json={}, headers=conflict_headers).status_code == 409
"""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("KHIPU_WORKSPACE_", "TELAR_WORKSPACE_", "LISTENINGSTACK_WORKSPACE_"))
    }
    env.update(
        KHIPU_WORKSPACE_ID="ws_khipu_canonical_0001",
        KHIPU_WORKSPACE_GENERATION="gen-khipu-1",
        AKOUSMATA_PATH=str(tmp_path / "memory"),
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_conflicting_workspace_env_fails_closed(tmp_path):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("KHIPU_WORKSPACE_", "TELAR_WORKSPACE_", "LISTENINGSTACK_WORKSPACE_"))
    }
    env.update(
        KHIPU_WORKSPACE_ID="ws_a",
        LISTENINGSTACK_WORKSPACE_ID="ws_b",
        AKOUSMATA_PATH=str(tmp_path / "memory"),
    )
    result = subprocess.run(
        [sys.executable, "-c", "import akousmata_app.server"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "conflicts with legacy" in result.stderr


def test_owner_transport_does_not_follow_redirects():
    import threading
    import urllib.error
    import urllib.request
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import pytest
    from akousmata_app.server import _owner_open

    visited = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            visited.append(self.path)
            self.send_response(302)
            self.send_header('Location', '/redirected')
            self.end_headers()

        def log_message(self, *_args):
            pass

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request(
                f'http://127.0.0.1:{server.server_port}/owner/identity',
                headers={'X-Centaur-Binding': 'fixture-binding'},
            )
            with pytest.raises(urllib.error.HTTPError) as error:
                _owner_open(request, timeout=2)
            assert error.value.code == 302
            assert visited == ['/owner/identity']
        finally:
            server.shutdown()
            thread.join(timeout=2)
