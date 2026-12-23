"""Local setup: ports are picked for the user, and expired sessions are removed by the server."""

import json
import socket
from datetime import timedelta

import anyio
import pytest
from fastapi.testclient import TestClient
from musclememory import api, local
from musclememory.storage import Run, utcnow


def busy(monkeypatch, *ports):
    monkeypatch.setattr(local, "port_in_use", lambda port: port in ports)


def test_a_new_setup_takes_the_next_free_port(monkeypatch):
    busy(monkeypatch)
    assert local.choose_port({}) == 8080
    busy(monkeypatch, 8080, 8090)
    assert local.choose_port({}) == 8091
    busy(monkeypatch, 8080, *range(8090, 8110))
    with pytest.raises(SystemExit, match="busy"):
        local.choose_port({})


def test_setting_up_again_keeps_the_port_agents_use(monkeypatch):
    busy(monkeypatch, 8093)
    assert local.choose_port({"port": 8093}) == 8093


def test_port_in_use_sees_a_real_listener():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        assert local.port_in_use(port)
    assert not local.port_in_use(port)


def test_start_explains_a_busy_port(monkeypatch, tmp_path):
    monkeypatch.setenv("MM_HOME", str(tmp_path))
    (tmp_path / "config.json").write_text(json.dumps({"url": "http://127.0.0.1:1", "port": 1}))
    busy(monkeypatch, 1)
    monkeypatch.setattr(local, "healthy", lambda url: False)
    with pytest.raises(SystemExit, match="--port"):
        local.start()


def expired_run(service):
    with service.db.transaction() as session:
        session.add(
            Run(
                tenant="t",
                run_token="old",
                namespace="default",
                intent="Old task",
                runtime={},
                created_at=utcnow() - timedelta(days=31),
                expires_at=utcnow() - timedelta(days=1),
            )
        )
        session.commit()


def stored(service):
    with service.db.session() as session:
        return session.get(Run, ("t", "old")) is not None


def test_the_local_server_removes_expired_sessions(service):
    expired_run(service)
    with TestClient(api.create_app(service)):
        for _ in range(50):
            if not stored(service):
                break
            anyio.run(anyio.sleep, 0.05)
    assert not stored(service)


def test_a_failed_cleanup_is_tried_again():
    calls = []

    class Service:
        def purge_expired(self):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("database is locked")

    async def main():
        with anyio.move_on_after(2):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(api.purge_regularly, Service(), 0.01)
                while len(calls) < 2:
                    await anyio.sleep(0.01)
                tasks.cancel_scope.cancel()

    anyio.run(main)
    assert len(calls) >= 2
