"""Transport for the pure-Python core, built on `requests`.

The core never opens a connection itself. It calls a function with this shape:
`transport(method, url, headers, body, connect_timeout, read_timeout, max_bytes)`
and gets `(status, headers_lowercase, body_bytes)` back.
"""

import requests

from ..bsv_core.errors import ServiceError, TooLarge

CONNECT_TIMEOUT = 5
READ_TIMEOUT = 10
_CHUNK = 16384


def requests_transport(method, url, headers, body, connect_timeout=CONNECT_TIMEOUT,
                       read_timeout=READ_TIMEOUT, max_bytes=2000000):
    """Send one request and read at most `max_bytes` of the answer.

    Redirects are never followed. A connection failure or a timeout raises
    `ServiceError(0, None)`. An answer longer than `max_bytes` raises `TooLarge`.
    """
    try:
        response = requests.request(
            method,
            url,
            headers=headers or {},
            data=body,
            stream=True,
            allow_redirects=False,
            timeout=(connect_timeout, read_timeout),
        )
    except requests.exceptions.RequestException:
        raise ServiceError(0, None)
    try:
        chunks = []
        size = 0
        try:
            for chunk in response.iter_content(_CHUNK):
                size += len(chunk)
                if size > max_bytes:
                    raise TooLarge("The answer is larger than the allowed size.", "too large")
                chunks.append(chunk)
        except requests.exceptions.RequestException:
            raise ServiceError(0, None)
        reply_headers = {key.lower(): value for key, value in response.headers.items()}
        return response.status_code, reply_headers, b"".join(chunks)
    finally:
        response.close()
