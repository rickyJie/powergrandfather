"""`/api/oss-reader/*`（启停控制 + 同源反代）的单元级覆盖。

不真的起进程、不碰真实 8001 端口与真实 pidfile：probe / spawn / pid 存活
等模块内部函数全部 monkeypatch，settings.project_root 指向 tmp_path，端口
换成测试专用值。反代走 httpx.MockTransport（与 test_oss_preview 的做法
一致，只是这里沿用 test_backup_api 的 AsyncClient + ASGITransport 风格）。
"""
from __future__ import annotations

import asyncio
import signal
from pathlib import Path

import httpx
import pytest_asyncio
from csm.api import oss_reader
from csm.config import settings
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

# 测试专用端口，避开真实 8001。
_TEST_PORT = 48001


def _write_pidfile(tmp_path: Path, pid: int) -> Path:
    d = tmp_path / ".csm"
    d.mkdir(exist_ok=True)
    pidfile = d / "oss-reader.pid"
    pidfile.write_text(f"{pid}\n")
    return pidfile


async def _probe_true():
    return True


def _kill_recorder(monkeypatch) -> list:
    """记录 os.kill 调用为 (pid, signum)，替代真实发信号。"""
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(oss_reader.os, "kill", lambda pid, sig: calls.append((pid, sig)))
    return calls


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    """Mount oss-reader router against a tmp project root + test port."""
    monkeypatch.setattr(settings, "project_root", tmp_path)
    monkeypatch.setattr(settings, "oss_reader_port", _TEST_PORT)
    app = FastAPI()
    app.include_router(oss_reader.router)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


# ---- status ---------------------------------------------------------------


async def test_status_reports_stopped_state(client, monkeypatch):
    async def probe():
        return False

    monkeypatch.setattr(oss_reader, "_probe_health", probe)
    r = await client.get("/api/oss-reader/status")
    assert r.status_code == 200
    assert r.json() == {
        "running": False,
        "healthy": False,
        "port": _TEST_PORT,
        "pid": None,
        "managed": False,
    }


async def test_status_reports_managed_pid(client, tmp_path, monkeypatch):
    _write_pidfile(tmp_path, 4242)
    monkeypatch.setattr(oss_reader, "_probe_health", _probe_true)
    monkeypatch.setattr(oss_reader, "_pid_alive", lambda pid: pid == 4242)
    r = await client.get("/api/oss-reader/status")
    assert r.json() == {
        "running": True,
        "healthy": True,
        "port": _TEST_PORT,
        "pid": 4242,
        "managed": True,
    }


# ---- start ----------------------------------------------------------------


async def test_start_is_noop_when_already_healthy(client, monkeypatch):
    monkeypatch.setattr(oss_reader, "_probe_health", _probe_true)

    def boom():
        raise AssertionError("must not spawn when already healthy")

    monkeypatch.setattr(oss_reader, "_spawn_reader", boom)
    r = await client.post("/api/oss-reader/start")
    assert r.status_code == 200
    assert r.json()["running"] is True


async def test_start_spawns_then_reports_healthy(client, tmp_path, monkeypatch):
    probes = {"n": 0}

    async def probe():
        probes["n"] += 1
        return probes["n"] >= 2  # 首次不健康，spawn 之后变绿

    spawned = []

    def spawn():
        spawned.append(1)
        _write_pidfile(tmp_path, 5150)
        return 5150

    monkeypatch.setattr(oss_reader, "_probe_health", probe)
    monkeypatch.setattr(oss_reader, "_spawn_reader", spawn)
    monkeypatch.setattr(oss_reader, "_pid_alive", lambda pid: pid == 5150)
    r = await client.post("/api/oss-reader/start")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {
        "running": True,
        "healthy": True,
        "port": _TEST_PORT,
        "pid": 5150,
        "managed": True,
    }
    assert spawned == [1]


async def test_concurrent_starts_spawn_one_reader(client, tmp_path, monkeypatch):
    spawned = []

    async def probe():
        healthy = bool(spawned)
        await asyncio.sleep(0)
        return healthy

    def spawn():
        spawned.append(5150)
        _write_pidfile(tmp_path, 5150)
        return 5150

    monkeypatch.setattr(oss_reader, "_probe_health", probe)
    monkeypatch.setattr(oss_reader, "_spawn_reader", spawn)
    monkeypatch.setattr(oss_reader, "_pid_alive", lambda pid: True)
    results = await asyncio.gather(*(client.post("/api/oss-reader/start") for _ in range(2)))
    assert [response.status_code for response in results] == [200, 200]
    assert spawned == [5150]


async def test_start_timeout_terminates_and_returns_500(client, tmp_path, monkeypatch):
    async def probe():
        return False  # 永远起不来

    def spawn():
        _write_pidfile(tmp_path, 6161)
        return 6161

    monkeypatch.setattr(oss_reader, "_probe_health", probe)
    monkeypatch.setattr(oss_reader, "_spawn_reader", spawn)
    monkeypatch.setattr(oss_reader, "_pid_alive", lambda pid: False)  # SIGTERM 即死
    monkeypatch.setattr(oss_reader, "_START_WAIT_SEC", 0.1)
    kills = _kill_recorder(monkeypatch)

    r = await client.post("/api/oss-reader/start")
    assert r.status_code == 500
    assert "detail" in r.json()
    assert kills == [(6161, signal.SIGTERM)]
    assert not (tmp_path / ".csm" / "oss-reader.pid").exists()


# ---- stop -----------------------------------------------------------------


async def test_stop_refuses_unmanaged_process_without_pidfile(client, monkeypatch):
    # 端口上有健康进程但 pidfile 缺失 → 409，绝不 kill。
    monkeypatch.setattr(oss_reader, "_probe_health", _probe_true)
    kills = _kill_recorder(monkeypatch)
    r = await client.post("/api/oss-reader/stop")
    assert r.status_code == 409
    assert "not started by CSM" in r.json()["detail"]
    assert kills == []


async def test_stop_refuses_pidfile_pointing_at_foreign_process(client, tmp_path, monkeypatch):
    # pidfile 存在但 cmdline 不是 oss_reader → 同样 409，pidfile 不动。
    _write_pidfile(tmp_path, 7777)
    monkeypatch.setattr(oss_reader, "_probe_health", _probe_true)
    monkeypatch.setattr(oss_reader, "_cmdline_is_oss_reader", lambda pid: False)
    kills = _kill_recorder(monkeypatch)
    r = await client.post("/api/oss-reader/stop")
    assert r.status_code == 409
    assert "not started by CSM" in r.json()["detail"]
    assert kills == []
    assert (tmp_path / ".csm" / "oss-reader.pid").exists()


async def test_stop_when_not_running_is_noop(client, monkeypatch):
    async def probe():
        return False

    monkeypatch.setattr(oss_reader, "_probe_health", probe)
    r = await client.post("/api/oss-reader/stop")
    assert r.status_code == 200
    assert r.json()["running"] is False


async def test_stop_terminates_managed_process_and_removes_pidfile(
    client, tmp_path, monkeypatch
):
    pidfile = _write_pidfile(tmp_path, 8888)

    async def probe():
        return False

    monkeypatch.setattr(oss_reader, "_probe_health", probe)
    monkeypatch.setattr(oss_reader, "_cmdline_is_oss_reader", lambda pid: pid == 8888)
    monkeypatch.setattr(oss_reader, "_pid_alive", lambda pid: False)  # SIGTERM 即死
    kills = _kill_recorder(monkeypatch)

    r = await client.post("/api/oss-reader/stop")
    assert r.status_code == 200
    body = r.json()
    assert body["running"] is False and body["pid"] is None and body["managed"] is False
    assert kills == [(8888, signal.SIGTERM)]
    assert not pidfile.exists()


async def test_stop_escalates_to_sigkill_when_process_ignores_sigterm(
    client, tmp_path, monkeypatch
):
    _write_pidfile(tmp_path, 9999)

    async def probe():
        return False

    monkeypatch.setattr(oss_reader, "_probe_health", probe)
    monkeypatch.setattr(oss_reader, "_cmdline_is_oss_reader", lambda pid: True)
    monkeypatch.setattr(oss_reader, "_pid_alive", lambda pid: True)  # 拒绝退出
    monkeypatch.setattr(oss_reader, "_STOP_GRACE_SEC", 0.1)
    kills = _kill_recorder(monkeypatch)

    r = await client.post("/api/oss-reader/stop")
    assert r.status_code == 200
    assert kills == [(9999, signal.SIGTERM), (9999, signal.SIGKILL)]
    assert not (tmp_path / ".csm" / "oss-reader.pid").exists()


# ---- proxy ----------------------------------------------------------------


async def test_proxy_unhealthy_returns_502(client, monkeypatch):
    async def probe():
        return False

    monkeypatch.setattr(oss_reader, "_probe_health", probe)
    r = await client.get("/api/oss-reader/proxy/api/files/oss/view/reports/x")
    assert r.status_code == 502
    assert r.json() == {"detail": "oss reader not running"}


def _mock_upstream(monkeypatch, serve) -> list:
    """把模块内新建的 AsyncClient 换成 MockTransport（见 test_oss_preview）。"""
    seen: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def recorder(request):
        seen.append(request)
        return serve(request)

    def factory(**kwargs):
        assert kwargs.get("trust_env") is False
        return real_client(transport=httpx.MockTransport(recorder), **kwargs)

    monkeypatch.setattr(oss_reader.httpx, "AsyncClient", factory)
    return seen


async def test_proxy_passes_through_status_headers_and_body(client, monkeypatch):
    monkeypatch.setattr(oss_reader, "_probe_health", _probe_true)

    def serve(request):
        if request.url.path == "/api/files/oss/view/reports/notes.md":
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "text/markdown; charset=utf-8",
                    "Content-Disposition": 'inline; filename="notes.md"',
                    "Transfer-Encoding": "chunked",  # hop-by-hop，应被剥离
                },
                content=b"# notes",
            )
        return httpx.Response(404, headers={"Content-Type": "text/plain"}, content=b"nope")

    seen = _mock_upstream(monkeypatch, serve)

    r = await client.get(
        "/api/oss-reader/proxy/api/files/oss/view/reports/notes.md",
        params={"download": "true"},
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    assert r.headers["content-disposition"] == 'inline; filename="notes.md"'
    assert r.headers["cache-control"] == "no-store"
    assert "transfer-encoding" not in r.headers
    assert r.content == b"# notes"
    # 命中配置端口 + 路径 + query string 原样透传。
    assert len(seen) == 1
    assert seen[0].url.host == "127.0.0.1" and seen[0].url.port == _TEST_PORT
    assert seen[0].url.path == "/api/files/oss/view/reports/notes.md"
    assert seen[0].url.query == b"download=true"
    # 状态码透传（非 200 也原样返回）。
    missing = await client.get("/api/oss-reader/proxy/missing")
    assert missing.status_code == 404
    assert missing.content == b"nope"


async def test_proxy_supports_head(client, monkeypatch):
    monkeypatch.setattr(oss_reader, "_probe_health", _probe_true)

    def serve(request):
        return httpx.Response(204, headers={"X-Oss-Reader": "1"})

    _mock_upstream(monkeypatch, serve)
    r = await client.head("/api/oss-reader/proxy/healthz")
    assert r.status_code == 204
    assert r.headers["x-oss-reader"] == "1"
