"""HTTP stand-ins: a local server on an ephemeral port, and canned replies for the outbound clients."""

import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from types import SimpleNamespace


@contextmanager
def serve_http(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


class FakeReply:
    """One canned reply, in the shape transport.Http reads from its session."""

    def __init__(self, status=200, body=b"", headers=None, step=64 * 1024):
        self.status_code, self.body, self.headers, self.step = status, body, headers or {}, step
        self.sent = 0  # 已经交出去多少字节：提前收手的读取不该把整页读完。
        self.closed = False

    def iter_content(self, chunk_size=1):
        while self.sent < len(self.body):
            chunk = self.body[self.sent : self.sent + min(chunk_size, self.step)]
            self.sent += len(chunk)
            yield chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False


class FakeSession:
    """Stands in for transport.Http's session: hands out the queued replies and keeps each request.

    The last reply repeats. A queued exception is raised instead of returned.
    """

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def request(self, method, url, *, data=None, headers=None, **_):
        self.requests.append(SimpleNamespace(method=method, url=url, data=data, headers=dict(headers or {})))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, BaseException):
            raise reply
        return reply


class FakeResponse:
    """A reply on one of the catalog's kept connections (http.client's interface)."""

    def __init__(self, status, body, headers=None, will_close=False):
        self.status = status
        self._body = body
        self._headers = headers or {}
        self.will_close = will_close
        self._closed = False

    def read(self, amt=None):
        self._closed = True
        return self._body

    def isclosed(self):
        return self._closed

    def getheader(self, name, default=None):
        return self._headers.get(name, default)


class FakeConnection:
    """A kept connection of the catalog; ``server`` holds the queued replies and failures."""

    def __init__(self, server, host, port, proxy, timeout):
        self.server = server
        self.target = (host, port, proxy)
        self.timeout = timeout
        self.sock = None
        self.closed = False
        self.sent = []

    def request(self, method, selector, headers=None):
        self.sent.append((method, selector, headers))
        failure = self.server["fail"].pop(0) if self.server["fail"] else None
        if failure:
            raise failure

    def getresponse(self):
        return self.server["replies"].pop(0)

    def close(self):
        self.closed = True
