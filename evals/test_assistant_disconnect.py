"""Disconnect cancellation owns a real child process, not a mocked provider completion."""

import asyncio
import sys
import pytest
from starlette.requests import Request
from amberd.assistant_api import ClientDisconnected, until_disconnect


@pytest.mark.anyio
async def test_disconnect_cancels_and_reaps_child_process():
    started = asyncio.Event()
    stopped = asyncio.Event()
    process = None

    async def work():
        nonlocal process
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(30)"
        )
        started.set()
        try:
            await process.wait()
        finally:
            if process.returncode is None:
                process.terminate()
            await process.wait()
            stopped.set()

    async def receive():
        await started.wait()
        return {"type": "http.disconnect"}

    request = Request({"type": "http"}, receive=receive)
    with pytest.raises(ClientDisconnected):
        await until_disconnect(request, work())
    assert stopped.is_set() and process.returncode is not None
