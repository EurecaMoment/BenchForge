"""Hold new loopback connections during a single worker's rolling restart."""
import argparse
import asyncio
from pathlib import Path


async def serve(port, upstream, switch):
    active = set()
    async def connection(reader, writer):
        task = asyncio.current_task()
        active.add(task)
        peer = None
        try:
            while not switch.exists():
                await asyncio.sleep(.075)
            other, peer = await asyncio.open_connection('127.0.0.1', upstream, local_addr=('127.0.0.2', 0))
            async def copy(source, destination):
                while data := await source.read(65536):
                    destination.write(data)
                    await destination.drain()
                destination.write_eof()
            await asyncio.gather(copy(reader, peer), copy(other, writer))
        except (ConnectionError, OSError):
            pass
        finally:
            active.discard(task)
            writer.close()
            if peer:
                peer.close()
    server = await asyncio.start_server(connection, '127.0.0.1', port, backlog=256)
    print(server.sockets[0].getsockname()[1], flush=True)
    retired = switch.with_name('retire-' + str(upstream))
    async with server:
        while not retired.exists():
            await asyncio.sleep(.2)
        server.close()
        await server.wait_closed()
        if active:
            await asyncio.gather(*list(active), return_exceptions=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('upstream', type=int)
    parser.add_argument('switch', type=Path)
    opts = parser.parse_args()
    asyncio.run(serve(0, opts.upstream, opts.switch))
