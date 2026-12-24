"""Serve HTTP and optional TLS on one port with one ASGI application lifespan."""

import asyncio
import errno
import ipaddress
import logging
import os
import socket
import ssl
import sys

import uvicorn

from backend.logging_setup import configure_logging, set_secret_source
from backend.selfupdate import restart

# 后台整理、识别时线程一直在算，网页请求每读一行 SQLite 都要重新等 GIL，默认一次最多等 5 毫秒。
# 三个线程同时在忙时，一次片单详情会从十几毫秒拖到好几秒；缩短到 0.5 毫秒后约 0.25 秒，
# 后台只慢几个百分点。
SWITCH_INTERVAL = 0.0005


class SharedPortServer(uvicorn.Server):
    """Hand each socket to Uvicorn without consuming any of its HTTP or TLS bytes."""

    def __init__(self, config, listener, context):
        super().__init__(config)
        self.listener = listener
        self.context = context
        self.accepting = None
        self.negotiating = set()

    def accept_finished(self, task):
        if not task.cancelled() and task.exception():
            logging.getLogger("uvicorn.error").error(
                "HTTP/TLS listener stopped", exc_info=task.exception()
            )
            self.should_exit = True

    async def startup(self, sockets=None):
        # Start the application's worker and scheduler once. Our listener handles
        # accepting; Uvicorn manages every resulting HTTP protocol and its shutdown.
        await super().startup(sockets=[])
        if self.should_exit:
            return
        self.accepting = asyncio.create_task(self.accept_connections())
        self.accepting.add_done_callback(self.accept_finished)
        logging.getLogger("uvicorn.error").info(
            "HTTP and HTTPS listening on %s", self.listener.getsockname()
        )

    async def accept_connections(self):
        loop = asyncio.get_running_loop()
        while True:
            try:
                connection, _ = await loop.sock_accept(self.listener)
            except OSError as exc:
                if exc.errno in (
                    errno.ECONNABORTED,
                    errno.EAGAIN,
                    errno.EWOULDBLOCK,
                    errno.EINTR,
                ):
                    continue
                if exc.errno in (errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM):
                    logging.getLogger("uvicorn.error").warning(
                        "Transient accept error (%s); retrying", exc.errno
                    )
                    await asyncio.sleep(0.2)
                    continue
                raise
            if len(self.negotiating) >= 128:
                # Shed excess unnegotiated connections instead of stalling accept().
                connection.close()
                continue
            connection.setblocking(False)
            task = asyncio.create_task(self.handoff(connection))
            self.negotiating.add(task)
            task.add_done_callback(self.negotiating.discard)

    async def handoff(self, connection):
        loop = asyncio.get_running_loop()
        try:
            readable = asyncio.Event()
            descriptor = connection.fileno()
            loop.add_reader(descriptor, readable.set)
            try:
                await asyncio.wait_for(readable.wait(), timeout=3)
                prefix = connection.recv(1, socket.MSG_PEEK)
            finally:
                loop.remove_reader(descriptor)
            if not prefix:
                return
            # A TLS ClientHello starts with a handshake record (0x16). OpenSSL
            # validates the full handshake and owns TLS state from this point.
            tls = prefix == b"\x16"

            def protocol():
                return self.config.http_protocol_class(
                    config=self.config,
                    server_state=self.server_state,
                    app_state=self.lifespan.state,
                )

            await loop.connect_accepted_socket(
                protocol,
                connection,
                ssl=self.context if tls else None,
                ssl_handshake_timeout=8 if tls else None,
            )
            connection = None  # The asyncio transport now owns it.
        except (TimeoutError, OSError):
            pass  # A peer may close or abandon its handshake.
        finally:
            if connection is not None:
                connection.close()

    async def shutdown(self, sockets=None):
        if self.accepting is not None:
            self.accepting.cancel()
            await asyncio.gather(self.accepting, return_exceptions=True)
        self.listener.close()
        pending = list(self.negotiating)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await super().shutdown()


def _create_listener(host, port, backlog):
    clean = host.strip("[]")
    try:
        is_v6 = isinstance(ipaddress.ip_address(clean), ipaddress.IPv6Address)
    except ValueError:
        is_v6 = ":" in clean
    if is_v6:
        dualstack = clean == "::" and socket.has_dualstack_ipv6()
        return socket.create_server(
            (clean, port),
            family=socket.AF_INET6,
            backlog=backlog,
            dualstack_ipv6=dualstack,
        )
    return socket.create_server((clean, port), backlog=backlog)


def build_app():
    """Create the application, then let the log filter mask the secrets it has saved."""
    from backend.app import create_app

    app = create_app()
    set_secret_source(app.state.library.config)
    return app


def main():
    # Before anything logs: Uvicorn gets log_config=None and writes through this handler.
    configure_logging()
    sys.setswitchinterval(SWITCH_INTERVAL)
    port = int(os.environ.get("ANIMEBD_LISTEN_PORT", "8787"))
    host = os.environ.get("ANIMEBD_LISTEN_HOST", "0.0.0.0")
    config = uvicorn.Config(
        build_app,
        factory=True,
        host=host,
        port=port,
        access_log=False,
        log_config=None,
    )
    cert = os.environ.get("ANIMEBD_TLS_CERTFILE")
    key = os.environ.get("ANIMEBD_TLS_KEYFILE")
    if not (cert or key):
        server = uvicorn.Server(config)
        restart.bind(server)
        server.run()
        restart.exit_if_requested()
        return
    if not cert or not key:
        raise SystemExit("Set both ANIMEBD_TLS_CERTFILE and ANIMEBD_TLS_KEYFILE")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    context.set_alpn_protocols(["http/1.1"])
    if sys.platform == "win32":
        # The selector loop supports readiness notification without consuming bytes.
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    with _create_listener(config.host, port, config.backlog) as listener:
        listener.setblocking(False)
        server = SharedPortServer(config, listener, context)
        restart.bind(server)
        asyncio.run(server.serve())
    restart.exit_if_requested()


if __name__ == "__main__":
    main()
