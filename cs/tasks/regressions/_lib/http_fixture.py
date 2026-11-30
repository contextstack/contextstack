"""Helpers for fake HTTP servers in the regression suite."""


def read_request_body(handler):
    """Consume the body before replying so unread bytes cannot reset the socket."""
    return handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
