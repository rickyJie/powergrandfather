"""Minimal ACP stdio client with one stdout reader pump.

ACP is newline-delimited JSON-RPC 2.0. The agent can send notifications and
requests (notably permission/elicitation) while a long-running prompt request
is still outstanding, so stdout must have exactly one reader which dispatches
all three message shapes.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

JsonObject = dict[str, Any]
RequestHandler = Callable[[str, JsonObject], Awaitable[Any]]
NotificationHandler = Callable[[str, JsonObject], Awaitable[None]]


class AcpError(RuntimeError):
    """Base error raised by the ACP transport."""


class AcpProtocolError(AcpError):
    """The child wrote an invalid or unsafe protocol frame."""


class AcpProcessExited(AcpError):
    """The ACP subprocess exited while requests were outstanding."""


class AcpRemoteError(AcpError):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"ACP error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


def encode_frame(message: Mapping[str, Any], *, max_bytes: int) -> bytes:
    try:
        payload = json.dumps(
            dict(message), ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise AcpProtocolError(f"message is not JSON serializable: {exc}") from exc
    if len(payload) > max_bytes:
        raise AcpProtocolError(f"ACP frame exceeds {max_bytes} bytes")
    return payload + b"\n"


def decode_frame(line: bytes, *, max_bytes: int) -> JsonObject:
    if len(line) > max_bytes + 1:
        raise AcpProtocolError(f"ACP frame exceeds {max_bytes} bytes")
    if not line.endswith(b"\n"):
        raise AcpProtocolError("ACP frame is not newline terminated")
    try:
        value = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AcpProtocolError(f"invalid ACP JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise AcpProtocolError("ACP frame must be a JSON object")
    if value.get("jsonrpc") != "2.0":
        raise AcpProtocolError("ACP frame must declare jsonrpc=2.0")
    if not ({"method", "result", "error"} & value.keys()):
        raise AcpProtocolError("ACP frame has no method, result or error")
    return value


async def _unsupported_request(method: str, _params: JsonObject) -> Any:
    raise AcpRemoteError(-32601, f"method not supported: {method}")


async def _ignore_notification(_method: str, _params: JsonObject) -> None:
    return None


class AcpClient:
    """Own one ACP child process and multiplex its JSON-RPC stream."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: str | Path,
        env: Mapping[str, str] | None = None,
        request_handler: RequestHandler = _unsupported_request,
        notification_handler: NotificationHandler = _ignore_notification,
        max_frame_bytes: int = 64 * 1024 * 1024,
        stderr_line_bytes: int = 4096,
    ) -> None:
        if not command or not all(command):
            raise ValueError("ACP command cannot be empty")
        if max_frame_bytes < 1024:
            raise ValueError("max_frame_bytes is unreasonably small")
        self._command = tuple(command)
        self._cwd = str(cwd)
        self._env = dict(env) if env is not None else None
        self._request_handler = request_handler
        self._notification_handler = notification_handler
        self._max_frame_bytes = max_frame_bytes
        self._stderr_line_bytes = stderr_line_bytes

        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._next_request_id = 1
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._handler_tasks: set[asyncio.Task[None]] = set()
        self._handler_errors: deque[BaseException] = deque(maxlen=32)
        # ACP updates are ordered patches. Concurrent notification handlers
        # could persist a later chunk before an earlier one when the first
        # handler awaits I/O, so keep a single consumer for notifications.
        # A large history replay can contain tool output or images. Bound the
        # number of decoded frames waiting for persistence; the stdout reader
        # applies backpressure while the notification handler catches up.
        self._notifications: asyncio.Queue[tuple[str, JsonObject]] = asyncio.Queue(
            maxsize=8
        )
        self._notification_task: asyncio.Task[None] | None = None
        self._protocol_error: BaseException | None = None

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def returncode(self) -> int | None:
        return self._process.returncode if self._process is not None else None

    async def start(self) -> None:
        if self._process is not None:
            raise RuntimeError("ACP client already started")
        self._process = await asyncio.create_subprocess_exec(
            *self._command,
            cwd=self._cwd,
            env=self._env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=self._max_frame_bytes + 1,
        )
        self._notification_task = asyncio.create_task(
            self._notification_loop(), name=f"acp-notifications-{self._process.pid}"
        )
        self._reader_task = asyncio.create_task(
            self._reader_loop(), name=f"acp-stdout-{self._process.pid}"
        )
        self._stderr_task = asyncio.create_task(
            self._stderr_loop(), name=f"acp-stderr-{self._process.pid}"
        )

    async def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        on_sent: Callable[[], Awaitable[None]] | None = None,
    ) -> Any:
        self._ensure_running()
        request_id = self._next_request_id
        self._next_request_id += 1
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[request_id] = future
        try:
            await self._send({
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": dict(params or {}),
            })
            if on_sent is not None:
                await on_sent()
            if timeout is None:
                return await future
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        except TimeoutError:
            if not future.done():
                future.cancel()
            raise
        except asyncio.CancelledError:
            if not future.done():
                future.cancel()
            raise
        finally:
            self._pending.pop(request_id, None)

    async def notify(
        self, method: str, params: Mapping[str, Any] | None = None
    ) -> None:
        self._ensure_running()
        await self._send({
            "jsonrpc": "2.0",
            "method": method,
            "params": dict(params or {}),
        })

    async def wait(self) -> int:
        if self._process is None:
            raise RuntimeError("ACP client not started")
        code = await self._process.wait()
        if self._reader_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task
        await self.drain_notifications()
        return code

    async def drain_notifications(self) -> None:
        """Wait until all received ACP updates have reached their handler."""
        await self._notifications.join()
        if self._protocol_error is not None:
            raise AcpProcessExited(
                f"ACP notification processing stopped: {self._protocol_error}"
            ) from self._protocol_error

    async def drain_requests(self, *, timeout: float = 5.0) -> None:
        """Wait for agent-initiated requests preceding a prompt response."""
        tasks = tuple(self._handler_tasks)
        if tasks:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout
            )
        if self._handler_errors:
            error = self._handler_errors.popleft()
            raise AcpProcessExited(
                f"ACP client request response failed: {error}"
            ) from error

    async def close(self, *, timeout: float = 2.0) -> None:
        process = self._process
        if process is None:
            return
        if process.stdin is not None and not process.stdin.is_closing():
            process.stdin.close()
            try:
                await asyncio.wait_for(process.stdin.wait_closed(), timeout)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                # A child that stopped reading stdin must not block shutdown.
                pass
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout)
            except TimeoutError:
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout)
                except TimeoutError:
                    # A CLI that ignores SIGTERM must not outlive its CSM
                    # runtime binding and keep an unowned ACP server around.
                    if process.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            process.kill()
                    await process.wait()
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        if self._handler_tasks:
            for task in self._handler_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*self._handler_tasks, return_exceptions=True)
        try:
            await asyncio.wait_for(self.drain_notifications(), timeout)
        except TimeoutError:
            log.warning("dropping ACP notifications after close timeout")
        except AcpProcessExited:
            # The caller is already closing the failed transport. Preserve
            # the original handler/request error at its call site.
            pass
        if self._notification_task is not None:
            self._notification_task.cancel()
        await asyncio.gather(
            *(
                task for task in (
                    self._reader_task, self._stderr_task, self._notification_task
                ) if task is not None
            ),
            return_exceptions=True,
        )
        self._fail_pending(AcpProcessExited("ACP client closed"))

    def _ensure_running(self) -> None:
        if self._protocol_error is not None:
            raise AcpProcessExited(f"ACP protocol stopped: {self._protocol_error}")
        if self._process is None or self._process.returncode is not None:
            raise AcpProcessExited("ACP process is not running")

    async def _send(self, message: Mapping[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise AcpProcessExited("ACP process stdin is unavailable")
        # Prompts can carry image content, so serializing them on the event
        # loop would pause unrelated sessions for large payloads.
        frame = await asyncio.to_thread(
            encode_frame, message, max_bytes=self._max_frame_bytes
        )
        async with self._write_lock:
            try:
                process.stdin.write(frame)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise AcpProcessExited("ACP process closed stdin") from exc

    async def _reader_loop(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        try:
            while True:
                try:
                    line = await self._process.stdout.readline()
                except (ValueError, asyncio.LimitOverrunError) as exc:
                    raise AcpProtocolError(
                        f"ACP frame exceeds {self._max_frame_bytes} bytes"
                    ) from exc
                if not line:
                    break
                if len(line) > 128 * 1024:
                    message = await asyncio.to_thread(
                        decode_frame, line, max_bytes=self._max_frame_bytes
                    )
                else:
                    message = decode_frame(line, max_bytes=self._max_frame_bytes)
                await self._dispatch(message)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self._protocol_error = exc
            log.warning("ACP stdout protocol failed: %s", exc)
        finally:
            code = self._process.returncode
            reason = self._protocol_error or AcpProcessExited(
                f"ACP process stdout closed (exit={code})"
            )
            self._fail_pending(reason)

    async def _dispatch(self, message: JsonObject) -> None:
        if "method" in message:
            method = message.get("method")
            params = message.get("params") or {}
            if not isinstance(method, str) or not isinstance(params, dict):
                raise AcpProtocolError("ACP method and params have invalid types")
            if "id" in message:
                task = asyncio.create_task(
                    self._handle_request(message["id"], method, params),
                    name=f"acp-request-{method}",
                )
                self._handler_tasks.add(task)
                task.add_done_callback(self._request_task_done)
            else:
                await self._notifications.put((method, params))
            return

        request_id = message.get("id")
        if not isinstance(request_id, int):
            raise AcpProtocolError("ACP response id must be an integer")
        future = self._pending.get(request_id)
        if future is None or future.done():
            log.info("ignoring late ACP response id=%s", request_id)
            return
        if "error" in message:
            error = message["error"]
            if not isinstance(error, dict):
                future.set_exception(AcpProtocolError("ACP error must be an object"))
                return
            future.set_exception(AcpRemoteError(
                int(error.get("code", -32000)),
                str(error.get("message", "unknown error")),
                error.get("data"),
            ))
        else:
            future.set_result(message.get("result"))

    def _request_task_done(self, task: asyncio.Task[None]) -> None:
        self._handler_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self._handler_errors.append(error)
            if self._protocol_error is None:
                self._protocol_error = error
            self._fail_pending(AcpProcessExited(
                f"ACP client request response failed: {error}"
            ))

    async def _handle_request(
        self, request_id: Any, method: str, params: JsonObject
    ) -> None:
        try:
            result = await self._request_handler(method, params)
        except AcpRemoteError as exc:
            await self._send({
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": exc.code, "message": exc.message, "data": exc.data},
            })
        except Exception:
            log.exception("ACP client request handler failed method=%s", method)
            await self._send({
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32603, "message": "internal client error"},
            })
        else:
            await self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    async def _handle_notification(self, method: str, params: JsonObject) -> None:
        await self._notification_handler(method, params)

    async def _notification_loop(self) -> None:
        try:
            while True:
                method, params = await self._notifications.get()
                try:
                    await self._handle_notification(method, params)
                finally:
                    self._notifications.task_done()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            self._protocol_error = exc
            log.exception("ACP notification handler failed")
            self._fail_pending(AcpProcessExited(
                f"ACP notification handler failed: {exc}"
            ))
            # The stdout reader may be blocked on a full notification queue.
            # No consumer remains after this failure, so stop that pump too.
            if self._reader_task is not None and not self._reader_task.done():
                self._reader_task.cancel()
            while not self._notifications.empty():
                self._notifications.get_nowait()
                self._notifications.task_done()

    async def _stderr_loop(self) -> None:
        assert self._process is not None and self._process.stderr is not None
        try:
            while line := await self._process.stderr.readline():
                safe = line[: self._stderr_line_bytes].decode("utf-8", errors="replace").rstrip()
                if safe:
                    log.info("ACP stderr: %s", safe)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("ACP stderr drain failed")

    def _fail_pending(self, reason: BaseException) -> None:
        for future in tuple(self._pending.values()):
            if not future.done():
                future.set_exception(reason)
