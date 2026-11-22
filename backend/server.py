"""Serve HTTP and optional TLS on one port with one ASGI application lifespan."""

import asyncio
import logging
import os
import socket
import ssl
import sys

import uvicorn


class SharedPortServer(uvicorn.Server):
    """Hand each socket to Uvicorn without consuming any of its HTTP or TLS bytes."""

    def __init__(self, config, listener, context):
        super().__init__(config)
        self.listener = listener
        self.context = context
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
            if len(self.negotiating) >= 128:
                await asyncio.wait(
                    self.negotiating, return_when=asyncio.FIRST_COMPLETED
                )
            connection, _ = await loop.sock_accept(self.listener)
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
                await asyncio.wait_for(readable.wait(), timeout=5)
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
        self.accepting.cancel()
        await asyncio.gather(self.accepting, return_exceptions=True)
        self.listener.close()
        pending = list(self.negotiating)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await super().shutdown()


def main():
    port = int(os.environ.get("ANIMEBD_LISTEN_PORT", "8787"))
    host = os.environ.get("ANIMEBD_LISTEN_HOST", "0.0.0.0")
    config = uvicorn.Config(
        "backend.app:create_app", factory=True, host=host, port=port, access_log=False
    )
    cert = os.environ.get("ANIMEBD_TLS_CERTFILE")
    key = os.environ.get("ANIMEBD_TLS_KEYFILE")
    if not (cert or key):
        uvicorn.Server(config).run()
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
    with socket.create_server((config.host, port), backlog=config.backlog) as listener:
        listener.setblocking(False)
        asyncio.run(SharedPortServer(config, listener, context).serve())


if __name__ == "__main__":
    main()
