import asyncio
import socket
import sys
from collections.abc import Awaitable, Callable

from gunicorn.arbiter import Arbiter
from uvicorn import Server
from uvicorn._types import ASGIReceiveCallable, ASGIReceiveEvent, ASGISendCallable, Scope
from uvicorn_worker import UvicornWorker

# set once this worker starts a graceful shutdown (deploy, HUP reload, max_requests recycle); one per process
shutting_down = asyncio.Event()


class _FlaggingServer(Server):
    """uvicorn's Server, flagging the shutdown first: since uvicorn 0.45 it no longer tells open streams, which
    would hold the worker until gunicorn's timeout kills it."""

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        shutting_down.set()
        await super().shutdown(sockets)


class HttpOnlyUvicornWorker(UvicornWorker):
    """UvicornWorker without websocket support, serving through _FlaggingServer.

    The app serves no websockets (live updates are SSE), so upgrade requests
    from scanners get a plain HTTP response from uvicorn instead of reaching
    Django, which raises on websocket scopes.
    """

    CONFIG_KWARGS = {**UvicornWorker.CONFIG_KWARGS, 'ws': 'none'}

    async def _serve(self) -> None:
        # uvicorn-worker 0.4's _serve, with our Server
        self.config.app = self.wsgi
        server = _FlaggingServer(config=self.config)
        self._install_sigquit_handler()
        await server.serve(sockets=self.sockets)
        if not server.started:
            sys.exit(Arbiter.WORKER_BOOT_ERROR)


class FinishOnShutdown:
    """ASGI wrapper: a request in flight when its worker shuts down still gets its response; a stream ends.

    Past the body, a request's receive() only reports a disconnect, which makes Django abort the view (uvicorn
    then sends a 500), so this wrapper never reports one: the view finishes, as it did under WSGI; a client that
    really left gets an answer nobody reads. Streams get http.disconnect once the worker shuts down, which is
    what ends them.
    """

    def __init__(self, app: Callable[..., Awaitable[None]], stream_paths: frozenset[str]) -> None:
        self.app = app
        self.stream_paths = stream_paths

    async def __call__(self, scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)

        if scope['path'] in self.stream_paths:

            async def receive_until_shutdown() -> ASGIReceiveEvent:
                message = asyncio.ensure_future(receive())
                shutdown = asyncio.ensure_future(shutting_down.wait())
                await asyncio.wait({message, shutdown}, return_when=asyncio.FIRST_COMPLETED)
                if message.done():
                    shutdown.cancel()
                    return message.result()
                message.cancel()
                return {'type': 'http.disconnect'}

            return await self.app(scope, receive_until_shutdown, send)

        body_read = False

        async def receive_body() -> ASGIReceiveEvent:
            nonlocal body_read
            if body_read:
                # only Django's disconnect listener asks now; it is cancelled once the response is sent
                await asyncio.Future()
            message = await receive()
            if message['type'] == 'http.request' and not message.get('more_body', False):
                body_read = True
            return message

        return await self.app(scope, receive_body, send)
