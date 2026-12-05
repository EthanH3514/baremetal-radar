import gzip
import json
import ssl
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


# Accept the same range in Retry-After headers and Telegram response bodies.
MAX_RETRY_AFTER = 9_999_999
MAX_RESPONSE_SIZE = 16 * 1024 * 1024


class RequestFailed(Exception):
    def __init__(self, reason, *, status=None, retry_after=None, transient=False):
        super().__init__(reason)
        self.status = status
        self.retry_after = retry_after
        self.transient = transient


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def json_request(url, *, headers=None, body=None, timeout=8):
    request = Request(
        url,
        headers={"User-Agent": "baremetal-radar/1.0", "Accept": "application/json",
                 "Accept-Encoding": "gzip", **(headers or {})},
        data=json.dumps(body).encode("utf-8") if body is not None else None,
    )
    if body is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            if response.headers.get("Content-Encoding", "").casefold() == "gzip":
                with gzip.GzipFile(fileobj=response) as decoded:
                    data = decoded.read(MAX_RESPONSE_SIZE + 1)
            else:
                data = response.read(MAX_RESPONSE_SIZE + 1)
    except HTTPError as error:
        with error:
            delay = error.headers.get("Retry-After", "")
            retry_after = int(delay) if delay.isascii() and delay.isdecimal() and len(delay) < 8 else None
            if body is not None and error.code == 429 and retry_after is None:
                try:
                    retry_after = json.loads(error.read(4096))["parameters"]["retry_after"]
                except (OSError, HTTPException, ValueError, KeyError, TypeError):
                    pass
                if type(retry_after) is not int or not 0 <= retry_after <= MAX_RETRY_AFTER:
                    retry_after = None
            raise RequestFailed(
                f"HTTP {error.code}", status=error.code, retry_after=retry_after,
                transient=error.code in (408, 429) or error.code >= 500,
            ) from None
    except (OSError, EOFError, HTTPException) as error:
        reason = getattr(error, "reason", error)
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise RequestFailed("TLS 证书验证失败") from None
        raise RequestFailed("网络连接失败或超时", transient=True) from None
    if len(data) > MAX_RESPONSE_SIZE:
        raise RequestFailed("响应超过大小限制")
    try:
        return json.loads(data)
    except ValueError:
        raise RequestFailed("响应不是有效 JSON") from None


def get_json(url, *, headers=None, timeout=8):
    for attempt in range(2):
        try:
            return json_request(url, headers=headers, timeout=timeout)
        except RequestFailed as error:
            delay = error.retry_after if error.retry_after is not None else 1
            if attempt or not error.transient or delay > 5:
                raise
            time.sleep(delay)
