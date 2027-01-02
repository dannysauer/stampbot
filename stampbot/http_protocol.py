# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""An HTTP protocol that limits what one connection may send."""

from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

# GitHub's webhook headers take under 2 KiB.
MAX_REQUEST_HEAD_SIZE = 16 * 1024
# Requests one connection may send ahead of the response in progress. GitHub and
# the usual proxies wait for each response.
MAX_PIPELINED_REQUESTS = 8


class LimitedHttpProtocol(HttpToolsProtocol):
    """Uvicorn's httptools protocol, with limits on what it buffers and serves.

    By itself it reads headers, and requests sent ahead, without limit. The
    application can't enforce this, because it doesn't see a request until the
    headers are complete.

    The size limit covers everything that arrives without finishing the headers
    or adding to the body, so trailers and chunk extensions count too. It's
    checked after each read from the socket, so one read can go past it.

    An upgrade offer is the last request a connection may send. For httptools, a
    request with ``Connection: Upgrade`` and ``Upgrade`` ends at its headers, and
    so does a ``CONNECT``. It can take what arrives next for a new request, even
    when that's the first one's body. A proxy that forwards ``Upgrade`` and reuses
    connections could then mix up its clients' requests.

    Uvicorn's h11 protocol limits headers and doesn't have the problem with
    upgrades. But its parser is written in Python: one client that sends its body
    in tiny chunks can keep it busy enough that health probes time out. It also
    accepts ambiguous requests that httptools refuses, such as one with both
    ``Content-Length`` and ``Transfer-Encoding``.
    """

    _pending = 0
    _in_headers = True

    def data_received(self, data: bytes) -> None:
        """Parse a read from the socket, then refuse the request if it's over the limit.

        Whatever arrives after an upgrade offer is ignored.
        """
        # The parser stops at an offer, so it keeps reporting that one.
        if self.parser.should_upgrade():
            return
        self._pending += len(data)
        super().data_received(data)
        if self._pending > MAX_REQUEST_HEAD_SIZE and not self.transport.is_closing():
            message = "Request headers are too large."
            self.logger.warning(message)
            self.send_400_response(message)

    def on_message_begin(self) -> None:
        """Prepare for a new request."""
        self._in_headers = True
        super().on_message_begin()

    def on_header(self, name: bytes, value: bytes) -> None:
        """Keep a header, but not a trailer, which could pass for a missing header."""
        if self._in_headers:
            super().on_header(name, value)

    def on_headers_complete(self) -> None:
        """Start the request, and count from zero for what follows the headers.

        Raises:
            ValueError: If too many requests are waiting. The parser then
                answers 400 and closes the connection.
        """
        self._pending = 0
        self._in_headers = False
        if len(self.pipeline) >= MAX_PIPELINED_REQUESTS:
            raise ValueError("Too many pipelined requests")
        if self.parser.should_upgrade():
            # Uvicorn closes the connection after a request that starts past its deadline.
            self.deadline = 0.0
        super().on_headers_complete()

    def on_body(self, body: bytes) -> None:
        """Pass on part of the body, which the application limits by itself."""
        self._pending = 0
        super().on_body(body)

    def on_message_complete(self) -> None:
        """Finish the request, and count from zero for the next one."""
        self._pending = 0
        super().on_message_complete()
