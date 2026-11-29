import asyncio
import os
import subprocess
import sys
import textwrap

import anyio
import pytest

from gangtise_openapi._client import _LOOP_CLOSERS, AsyncGangtiseClient
from gangtise_openapi._config import Config
from gangtise_openapi._facade import _AsyncFacade, _Facade


@pytest.fixture()
def env_keys(monkeypatch, tmp_path):
    monkeypatch.setenv("GANGTISE_ACCESS_KEY", "ak")
    monkeypatch.setenv("GANGTISE_SECRET_KEY", "sk")
    monkeypatch.setenv("GANGTISE_TOKEN_CACHE_PATH", str(tmp_path / "tok.json"))
    monkeypatch.setenv("GANGTISE_TITLE_CACHE_PATH", str(tmp_path / "title.json"))


def test_async_mirror_lazy_creates_async_client(monkeypatch, tmp_path):
    monkeypatch.setenv("GANGTISE_ACCESS_KEY", "ak")
    monkeypatch.setenv("GANGTISE_SECRET_KEY", "sk")
    monkeypatch.setenv("GANGTISE_TOKEN_CACHE_PATH", str(tmp_path / "tok.json"))
    monkeypatch.setenv("GANGTISE_TITLE_CACHE_PATH", str(tmp_path / "title.json"))

    f = _Facade()
    async_facade = f.async_
    # cached
    assert async_facade is f.async_

    from gangtise_openapi._client import AsyncGangtiseClient

    assert isinstance(async_facade._ensure_client(), AsyncGangtiseClient)


def test_async_facade_unknown_domain_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("GANGTISE_ACCESS_KEY", "ak")
    monkeypatch.setenv("GANGTISE_SECRET_KEY", "sk")
    monkeypatch.setenv("GANGTISE_TOKEN_CACHE_PATH", str(tmp_path / "tok.json"))

    f = _Facade()
    with pytest.raises(AttributeError):
        _ = f.async_.does_not_exist


def test_async_facade_underscore_attribute_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("GANGTISE_ACCESS_KEY", "ak")
    monkeypatch.setenv("GANGTISE_SECRET_KEY", "sk")
    monkeypatch.setenv("GANGTISE_TOKEN_CACHE_PATH", str(tmp_path / "tok.json"))

    f = _Facade()
    with pytest.raises(AttributeError):
        _ = f.async_._not_a_domain


def test_configure_propagates_to_async_facade(monkeypatch, tmp_path):
    monkeypatch.delenv("GANGTISE_ACCESS_KEY", raising=False)
    monkeypatch.delenv("GANGTISE_SECRET_KEY", raising=False)
    monkeypatch.setenv("GANGTISE_TOKEN_CACHE_PATH", str(tmp_path / "tok.json"))
    monkeypatch.setenv("GANGTISE_TITLE_CACHE_PATH", str(tmp_path / "title.json"))

    f = _Facade()
    f.configure(access_key="cfg-ak", secret_key="cfg-sk", base_url="https://cfg.test")
    async_client = f.async_._ensure_client()
    assert async_client.config == f._client.config
    assert async_client.config.access_key == "cfg-ak"


def test_async_facade_falls_back_to_env_without_configure(env_keys):
    f = _Facade()
    assert f.async_._ensure_client().config.access_key == "ak"


def test_reset_invalidates_cached_async_facade(env_keys):
    f = _Facade()
    f.configure(access_key="ak", secret_key="sk")
    async_facade = f.async_
    f.reset()
    assert f.async_ is not async_facade


def test_reset_closes_cached_async_client(env_keys):
    f = _Facade()
    f.configure(access_key="ak", secret_key="sk")

    async def make_client():
        client = f.async_._ensure_client()
        client._http_client()
        return client

    async_client = anyio.run(make_client)
    assert async_client._http is not None
    f.reset()
    assert async_client._http is None


def test_async_facade_recreates_client_across_asyncio_run(env_keys):
    f = _Facade()
    clients = []

    async def capture_client():
        client = f.async_._ensure_client()
        client._http_client()
        clients.append(client)

    asyncio.run(capture_client())
    asyncio.run(capture_client())

    assert clients[0] is not clients[1]


@pytest.mark.parametrize("name", sorted(_AsyncFacade._DOMAIN_FACTORIES))
def test_async_domain_registry_resolves_to_declared_class(env_keys, name):
    f = _Facade()
    expected_class = _AsyncFacade._DOMAIN_FACTORIES[name].split(":")[1]
    assert type(getattr(f.async_, name)).__name__ == expected_class


def test_async_dir_lists_domains(env_keys):
    f = _Facade()
    assert set(_AsyncFacade._DOMAIN_FACTORIES) <= set(dir(f.async_))


def test_async_facade_domain_access_follows_a_new_event_loop(env_keys):
    """A cached wrapper must not carry an earlier, closed loop's client into the next
    asyncio.run()."""
    f = _Facade()
    seen = []

    async def access():
        seen.append(f.async_.fundamental._client)

    asyncio.run(access())
    asyncio.run(access())
    assert seen[0] is not seen[1]


def test_async_clients_close_with_their_event_loop(env_keys):
    """Their connections belong to the loop: once asyncio.run() returns they could no
    longer be closed, and the interpreter's exit would find them open."""
    f = _Facade()
    https = []

    async def use():
        https.append(f.async_._ensure_client()._http_client())

    asyncio.run(use())
    asyncio.run(use())
    assert https[0] is not https[1]
    assert all(http.is_closed for http in https)
    assert not _LOOP_CLOSERS


def test_an_explicit_aclose_takes_the_loops_hold_away(tmp_path):
    """A long-running loop that opens and closes many clients keeps none of them."""
    cfg = Config(
        base_url="https://api.test",
        token="tok",
        token_cache_path=tmp_path / "tok.json",
        title_cache_path=tmp_path / "title.json",
    )

    async def open_and_close():
        for _ in range(3):
            async with AsyncGangtiseClient(_config=cfg) as client:
                assert client._http is not None
        # Still inside the loop: nothing waits for its shutdown.
        assert not _LOOP_CLOSERS

    asyncio.run(open_and_close())


def test_close_at_exit_closes_the_default_sync_client(env_keys):
    f = _Facade()
    client = f.fundamental._client
    client._http_client()
    f._close_at_exit()
    assert client._http is None
    f._close_at_exit()  # nothing left to close: no error


def test_a_script_reusing_the_default_clients_exits_without_unclosed_connections(tmp_path):
    """End to end under -X dev, against a local server: the sync client, and the async
    client across two asyncio.run() calls."""
    script = tmp_path / "script.py"
    script.write_text(
        textwrap.dedent(
            """
            import asyncio, json, os, threading
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

            class Answer(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def do_POST(self):
                    self.rfile.read(int(self.headers.get("content-length") or 0))
                    body = json.dumps({"code": "000000", "status": True, "data": {"list": []}})
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body.encode())

                def log_message(self, *args):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            os.environ["GANGTISE_BASE_URL"] = f"http://127.0.0.1:{server.server_address[1]}"
            from gangtise_openapi import gangtise

            gangtise.fundamental.income_statement(security_code="600519.SH", period="latest")

            async def main():
                await gangtise.async_.fundamental.income_statement(
                    security_code="600519.SH", period="latest"
                )

            asyncio.run(main())
            asyncio.run(main())
            print("done")
            """
        )
    )
    env = {
        **os.environ,
        "GANGTISE_TOKEN": "tok",
        "GANGTISE_TOKEN_CACHE_PATH": str(tmp_path / "tok.json"),
        "GANGTISE_TITLE_CACHE_PATH": str(tmp_path / "title.json"),
    }
    env.pop("GANGTISE_PROXY", None)
    run = subprocess.run(
        [sys.executable, "-X", "dev", str(script)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    assert "done" in run.stdout
    assert "ResourceWarning" not in run.stderr, run.stderr
