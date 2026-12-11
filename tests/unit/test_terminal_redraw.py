"""A cold OpenCode replay needs a real size change to repaint missing cells."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock, call, patch

import pytest
from csm.adapters.claude_subprocess import PtyHandle
from csm.modules.session_manager.manager import SessionManager, _LiveSession
from csm.modules.session_manager.ring_buffer import RingBuffer
from ptyprocess import PtyProcess


def test_redraw_changes_size_before_restoring_requested_dimensions():
    proc = Mock()
    handle = PtyHandle(proc)
    with patch("csm.adapters.claude_subprocess.time.sleep") as pause:
        handle.redraw(34, 225)
    assert proc.setwinsize.call_args_list == [call(34, 224), call(34, 225)]
    pause.assert_called_once_with(0.15)


def test_redraw_restores_size_even_if_interrupted():
    proc = Mock()
    with patch("csm.adapters.claude_subprocess.time.sleep", side_effect=RuntimeError):
        with pytest.raises(RuntimeError):
            PtyHandle(proc).redraw(34, 225)
    assert proc.setwinsize.call_args_list == [call(34, 224), call(34, 225)]


def test_redraw_keeps_a_single_column_terminal_valid():
    proc = Mock()
    with patch("csm.adapters.claude_subprocess.time.sleep"):
        PtyHandle(proc).redraw(24, 1)
    assert proc.setwinsize.call_args_list == [call(24, 2), call(24, 1)]


def test_pty_teardown_waits_for_the_current_fd_write(monkeypatch):
    proc = Mock()
    proc.fileno.return_value = 42
    proc.isalive.return_value = True
    proc.exitstatus = 0
    handle = PtyHandle(proc)
    entered_write = Event()
    release_write = Event()
    closing = Event()

    def write(fd, data):
        assert fd == 42
        entered_write.set()
        assert release_write.wait(2)
        return len(data)

    monkeypatch.setattr(handle, "_send_signal", lambda _: closing.set())
    monkeypatch.setattr(handle, "_wait_exit", lambda _: True)
    with patch("csm.adapters.claude_subprocess.os.write", side_effect=write) as raw_write:
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending_write = pool.submit(handle.write_nonblocking, b"test")
            try:
                assert entered_write.wait(1)
                shutdown = pool.submit(handle.terminate, False)
                assert not closing.wait(0.1)
            finally:
                release_write.set()
            assert pending_write.result(timeout=1) == 4
            assert shutdown.result(timeout=1) == 0
        assert handle.fileno() == -1
        assert handle.write(b"late input") == 0
        raw_write.assert_called_once_with(42, b"test")


def test_real_pty_redraw_repaints_at_unchanged_final_size():
    # Model the TUI's cached screen: same-size notifications do no work.
    program = """
import os, signal, time
size = os.get_terminal_size()
def resize(*_):
    global size
    new = os.get_terminal_size()
    if size != new:
        size = new
        print('FULL_SCREEN', size.columns, size.lines, flush=True)
signal.signal(signal.SIGWINCH, resize)
print('READY', flush=True)
time.sleep(10)
"""
    proc = PtyProcess.spawn([sys.executable, "-u", "-c", program], dimensions=(34, 225))
    handle = PtyHandle(proc)

    def until(marker):
        data = b""
        deadline = time.monotonic() + 3
        while marker not in data and time.monotonic() < deadline:
            data += handle.read(timeout=0.05)
        assert marker in data, data
        return data

    try:
        until(b"READY")
        handle.setwinsize(34, 225)
        assert handle.read(timeout=0.1) == b""
        handle.redraw(34, 225)
        output = until(b"FULL_SCREEN 225 34")
        assert b"FULL_SCREEN 224 34" in output
        assert proc.getwinsize() == (34, 225)
    finally:
        proc.terminate(force=True)
        proc.close()


@pytest.mark.asyncio
async def test_websocket_redraw_and_other_viewer_resize_are_serialized():
    proc = Mock()
    live = _LiveSession(id="s1", pty=PtyHandle(proc), ring=RingBuffer())
    mgr = SessionManager.__new__(SessionManager)
    mgr._lock = asyncio.Lock()
    mgr._live = {"s1": live}

    class Socket:
        def __init__(self, control):
            self.control = control

        async def accept(self):
            pass

        async def send_bytes(self, data):
            pass

        async def receive(self):
            if self.control is not None:
                control, self.control = self.control, None
                return {"type": "websocket.receive", "text": json.dumps(control)}
            return {"type": "websocket.disconnect"}

    # A second viewer must not overwrite the temporary size before restore,
    # nor have its newer dimensions overwritten by the first viewer's restore.
    await asyncio.gather(
        mgr.attach_websocket("s1", Socket({"type": "redraw", "rows": 34, "cols": 225})),
        mgr.attach_websocket("s1", Socket({"type": "resize", "rows": 40, "cols": 180})),
    )
    assert proc.setwinsize.call_args_list == [
        call(34, 224), call(34, 225), call(40, 180),
    ]
