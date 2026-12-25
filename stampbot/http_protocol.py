# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""An HTTP protocol that closes the connection after an upgrade offer."""

from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol


class CloseAfterUpgradeProtocol(HttpToolsProtocol):
    """Uvicorn's httptools protocol, serving nothing after an upgrade offer.

    For httptools, a request with ``Connection: Upgrade`` and ``Upgrade`` ends at
    its headers, and so does a ``CONNECT``. It can take what arrives next for a
    new request, even when that's the first one's body. A proxy that forwards
    ``Upgrade`` and reuses connections could then mix up its clients' requests.

    Uvicorn's h11 protocol doesn't have this problem, but it accepts other
    ambiguous requests that httptools refuses, such as one with both
    ``Content-Length`` and ``Transfer-Encoding``.
    """

    def data_received(self, data: bytes) -> None:
        """Parse a read from the socket, unless an upgrade offer came before it."""
        # The parser stops at an offer, so it keeps reporting that one.
        if not self.parser.should_upgrade():
            super().data_received(data)

    def on_headers_complete(self) -> None:
        """Start the request, and make it the connection's last if it offers an upgrade."""
        if self.parser.should_upgrade():
            # Uvicorn closes the connection after a request that starts past its deadline.
            self.deadline = 0.0
        super().on_headers_complete()
