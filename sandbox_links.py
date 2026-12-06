"""Run inside a private network namespace; expose only this job's two sockets."""

import asyncio
import contextlib
import os
import sys


async def relay(reader, writer, connect):
    async def pump(source, dest):
        while chunk := await source.read(65536):
            dest.write(chunk)
            await dest.drain()
        if dest.can_write_eof():
            dest.write_eof()

    peer = None
    try:
        upstream, peer = await connect()
        await asyncio.gather(pump(reader, peer), pump(upstream, writer))
    except (OSError, ConnectionError):
        pass
    finally:
        for stream in (writer, peer):
            if stream:
                stream.close()
                with contextlib.suppress(OSError):
                    await stream.wait_closed()


async def main():
    model = await asyncio.start_server(
        lambda r, w: relay(r, w, lambda: asyncio.open_unix_connection("/model.sock")), "127.0.0.1", 9412
    )
    api = await asyncio.start_unix_server(
        lambda r, w: relay(r, w, lambda: asyncio.open_connection("127.0.0.1", 9411)),
        "/bridge/agent.sock",
    )
    os.chmod("/bridge/agent.sock", 0o600)
    async with model, api:
        proc = await asyncio.create_subprocess_exec(
            "/tools/opencode", "serve", "--hostname", "127.0.0.1", "--port", "9411", "--print-logs"
        )
        return await proc.wait()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
