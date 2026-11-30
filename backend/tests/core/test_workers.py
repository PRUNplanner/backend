import asyncio
import inspect
import runpy
from pathlib import Path

import pytest
from core import workers
from core.workers import FinishOnShutdown, HttpOnlyUvicornWorker
from django.core.asgi import get_asgi_application
from uvicorn import Config, Server
from uvicorn._types import ASGIReceiveCallable, ASGISendCallable, Scope
from uvicorn_worker import UvicornWorker

GUNICORN_CONF = Path(__file__).resolve().parents[2] / 'gunicorn.conf.py'


def test_worker_disables_websockets() -> None:
    assert HttpOnlyUvicornWorker.CONFIG_KWARGS['ws'] == 'none'


def test_gunicorn_uses_http_only_worker() -> None:
    conf = runpy.run_path(str(GUNICORN_CONF))
    assert conf['worker_class'] == 'core.workers.HttpOnlyUvicornWorker'


def _request_during_shutdown(app, path: str) -> list[dict]:
    """One GET whose receive() answers http.disconnect after the body, as uvicorn's does once its worker shuts down."""
    messages = iter([{'type': 'http.request', 'body': b'', 'more_body': False}])
    sent: list[dict] = []

    async def receive() -> dict:
        return next(messages, {'type': 'http.disconnect'})

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'GET', 'scheme': 'http',
        'path': path, 'raw_path': path.encode(), 'query_string': b'', 'root_path': '',
        'headers': [(b'host', b'testserver')], 'client': ('127.0.0.1', 1), 'server': ('testserver', 80),
    }  # fmt: skip
    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=5))
    return sent


def test_a_request_in_flight_at_shutdown_still_gets_its_response() -> None:
    django_app = get_asgi_application()
    # Django alone aborts the view: no response, so uvicorn sends a 500
    assert _request_during_shutdown(django_app, '/no-such-page/') == []

    sent = _request_during_shutdown(FinishOnShutdown(django_app, frozenset({'/data/stream/'})), '/no-such-page/')
    assert [m['status'] for m in sent if m['type'] == 'http.response.start'] == [404]


def test_the_live_stream_is_exempt() -> None:
    from core.asgi import application

    assert application.stream_paths == frozenset({'/data/stream/'})


def _stream(app, receive) -> list[str]:
    """Runs a stream request whose app records what its second receive() gets, as Django's disconnect listener."""
    heard: list[str] = []

    async def stream_app(scope, receive, send) -> None:
        await receive()
        heard.append((await receive())['type'])

    async def send(message: dict) -> None:
        pass

    scope = {'type': 'http', 'path': '/data/stream/'}
    asyncio.run(asyncio.wait_for(app(stream_app)(scope, receive, send), timeout=5))
    return heard


def test_a_stream_ends_when_the_worker_shuts_down(monkeypatch: pytest.MonkeyPatch) -> None:
    # uvicorn >= 0.45 sends a stream nothing on shutdown: past the body its receive() just waits
    monkeypatch.setattr(workers, 'shutting_down', asyncio.Event())
    body = iter([{'type': 'http.request', 'body': b'', 'more_body': False}])

    async def receive() -> dict:
        if (message := next(body, None)) is not None:
            return message
        workers.shutting_down.set()  # the worker starts shutting down while the stream waits
        await asyncio.Future()
        raise AssertionError('unreachable')

    assert _stream(lambda app: FinishOnShutdown(app, frozenset({'/data/stream/'})), receive) == ['http.disconnect']


def test_a_stream_still_gets_a_real_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workers, 'shutting_down', asyncio.Event())
    messages = iter([{'type': 'http.request', 'body': b'', 'more_body': False}, {'type': 'http.disconnect'}])

    async def receive() -> dict:
        return next(messages)

    assert _stream(lambda app: FinishOnShutdown(app, frozenset({'/data/stream/'})), receive) == ['http.disconnect']
    assert not workers.shutting_down.is_set()


async def _noop_app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
    pass


def test_the_server_flags_its_shutdown_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workers, 'shutting_down', asyncio.Event())
    seen: list[bool] = []

    async def uvicorn_shutdown(self, sockets=None) -> None:
        seen.append(workers.shutting_down.is_set())

    monkeypatch.setattr(Server, 'shutdown', uvicorn_shutdown)
    asyncio.run(workers._FlaggingServer(Config(app=_noop_app)).shutdown())
    assert seen == [True]


def test_the_worker_serves_through_the_flagging_server() -> None:
    # HttpOnlyUvicornWorker._serve copies uvicorn-worker's; if upstream changes it, copy it again
    assert 'server = Server(config=self.config)' in inspect.getsource(UvicornWorker._serve)
    assert '_FlaggingServer(config=self.config)' in inspect.getsource(HttpOnlyUvicornWorker._serve)
