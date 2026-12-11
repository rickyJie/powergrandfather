"""Web 端的 OSS 阅读器启停控制 + 同源反代。

手机端 APK 通过 SSH 转发访问独立 OSS 阅读器进程（`python -m mobile.oss_reader`，
监听 127.0.0.1:8001，/healthz 返回 204 + `X-Oss-Reader: 1`）。web 端此前
没有开关：SSH 隧道场景下 8001 不在隧道内，浏览器既打不开该端口，也无法
启停进程。此 API 补齐 web 侧能力：

    GET   /api/oss-reader/status         探测 /healthz + pidfile 汇报
    POST  /api/oss-reader/start          幂等拉起（已健康则 no-op）
    POST  /api/oss-reader/stop           只结束本系统拉起的进程，否则 409
    GET/HEAD /api/oss-reader/proxy/{p}   同源反代到 http://127.0.0.1:{port}/{p}

健康判定（running/healthy）以 /healthz 探测为准，不依赖 pidfile；pidfile
（project_root/.csm/oss-reader.pid）只用来区分"CSM 拉起的"与"用户手动起的"，
stop 据此拒绝 kill 未知进程。
"""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request, Response

from csm.config import settings


@asynccontextmanager
async def _lifespan(app):
    app.state.oss_reader_control = asyncio.Lock()
    yield


router = APIRouter(prefix="/api/oss-reader", tags=["oss-reader"], lifespan=_lifespan)

# /healthz 探测超时：探测要能快速失败，status 才不会拖慢页面。
_PROBE_TIMEOUT_SEC = 1.5
# start 后等待 healthz 变绿的窗口与轮询间隔。
_START_WAIT_SEC = 5.0
_START_POLL_SEC = 0.25
# stop 的 SIGTERM → SIGKILL 梯子宽度（与 workflow poll_executor 的惯例一致）。
_STOP_GRACE_SEC = 3.0
# 响应侧剥离的 hop-by-hop 头；content-length 由 Response 按实际 body 重算。
_HOP_BY_HOP = {
    "connection", "keep-alive", "transfer-encoding", "te", "trailer",
    "upgrade", "content-length",
}

def _pid_file() -> Path:
    return settings.project_root / ".csm" / "oss-reader.pid"


def _log_file() -> Path:
    return settings.project_root / ".workflow" / "state" / "oss-reader.log"


def _pid_from_file() -> int | None:
    """读 pidfile；缺失或内容不合法时返回 None。"""
    try:
        text = _pid_file().read_text()
    except OSError:
        return None
    try:
        pid = int(text.strip())
        return pid if pid > 1 else None
    except ValueError:
        return None


def _pid_alive(pid: int) -> bool:
    """回收已退出的子进程；续接的阅读器则用 `kill(pid, 0)` 探测。"""
    try:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def _cmdline_is_oss_reader(pid: int) -> bool:
    """/proc/<pid>/cmdline 包含 `mobile.oss_reader` 才算我们的进程。"""
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"mobile.oss_reader" in cmdline


async def _probe_health() -> bool:
    """GET /healthz：204 且 X-Oss-Reader == "1" 才算健康。"""
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=_PROBE_TIMEOUT_SEC) as client:
            r = await client.get(f"http://127.0.0.1:{settings.oss_reader_port}/healthz")
    except httpx.RequestError:
        return False
    return r.status_code == 204 and r.headers.get("X-Oss-Reader") == "1"


async def _status() -> dict:
    """契约 shape：running 以探测为准，managed 以 pidfile + pid 存活为准。"""
    healthy = await _probe_health()
    pid = _pid_from_file()
    return {
        "running": healthy,
        "healthy": healthy,
        "port": settings.oss_reader_port,
        "pid": pid,
        "managed": pid is not None and _pid_alive(pid),
    }


def _spawn_reader() -> int:
    """拉起 `python -m mobile.oss_reader` 并写 pidfile，返回 pid。

    start_new_session 让阅读器脱离 CSM 的进程组，CSM 重启不连带杀掉它；
    stdout/stderr 追加到 .workflow/state/oss-reader.log 供启动失败时排查。
    """
    log_path = _log_file()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _pid_file().parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as logfh:
        proc = subprocess.Popen(
            [sys.executable, "-m", "mobile.oss_reader"],
            cwd=str(settings.project_root),
            start_new_session=True,
            stdout=logfh,
            stderr=subprocess.STDOUT,
        )
    _pid_file().write_text(f"{proc.pid}\n")
    return proc.pid


async def _terminate(pid: int, grace_sec: float) -> None:
    """SIGTERM → 等 grace_sec → 仍存活则 SIGKILL。"""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline and _pid_alive(pid):
        await asyncio.sleep(0.05)
    if _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@router.get("/status")
async def oss_reader_status() -> dict:
    """探测 + pidfile 汇报，不做任何写操作。"""
    return await _status()


@router.post("/start")
async def oss_reader_start(request: Request) -> dict:
    """幂等拉起阅读器；已健康（含用户手动起的）则 no-op 直接返回。"""
    async with request.app.state.oss_reader_control:
        return await _start()


async def _start() -> dict:
    if await _probe_health():
        return await _status()
    pid = _spawn_reader()
    deadline = time.monotonic() + _START_WAIT_SEC
    while True:
        if await _probe_health():
            return await _status()
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(_START_POLL_SEC)
    # 起不来：SIGTERM 清理 + 删 pidfile，日志留在 oss-reader.log 供排查。
    await _terminate(pid, _STOP_GRACE_SEC)
    _pid_file().unlink(missing_ok=True)
    raise HTTPException(
        status_code=500,
        detail=(
            f"oss reader did not become healthy within {_START_WAIT_SEC:.0f}s "
            f"(see {_log_file()})"
        ),
    )


@router.post("/stop")
async def oss_reader_stop(request: Request) -> dict:
    """只结束 CSM 拉起的阅读器；端口上有未知进程时 409，绝不 kill。"""
    async with request.app.state.oss_reader_control:
        return await _stop()


async def _stop() -> dict:
    pid = _pid_from_file()
    if pid is None or not _cmdline_is_oss_reader(pid):
        # pidfile 缺失或 cmdline 对不上：可能是用户手动起的进程。
        if await _probe_health():
            raise HTTPException(
                status_code=409,
                detail="oss reader is running but was not started by CSM",
            )
        return await _status()
    await _terminate(pid, _STOP_GRACE_SEC)
    _pid_file().unlink(missing_ok=True)
    return await _status()


@router.api_route("/proxy/{rest:path}", methods=["GET", "HEAD"])
async def oss_reader_proxy(rest: str, request: Request) -> Response:
    """同源反代：SSH 隧道场景下浏览器到不了隧道外的 127.0.0.1:{port}。"""
    if not await _probe_health():
        raise HTTPException(status_code=502, detail="oss reader not running")
    target = f"http://127.0.0.1:{settings.oss_reader_port}/{rest}"
    if request.url.query:
        target += "?" + request.url.query
    # 透传除 hop-by-hop 外的请求头；Accept-Encoding 固定 identity，避免
    # httpx 自动解压后 upstream 的 content-encoding 头与 body 对不上。
    fwd_headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in {"host", "content-length", "connection", "accept-encoding"}
    }
    fwd_headers["Accept-Encoding"] = "identity"
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=30, follow_redirects=False) as client:
            upstream = await client.request(request.method, target, headers=fwd_headers)
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"oss reader proxy error: {e}") from e
    # 剥离 hop-by-hop 头后原样透传状态码 / Content-Type / Content-Disposition
    # 等；Cache-Control 覆盖为 no-store（阅读器页面是即时状态，不该被缓存）。
    out_headers = {
        k: v for k, v in upstream.headers.items() if k.lower() not in _HOP_BY_HOP
    }
    out_headers["Cache-Control"] = "no-store"
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=out_headers,
        media_type=upstream.headers.get("content-type"),
    )
