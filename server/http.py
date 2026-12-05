import json
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from urllib.parse import urlsplit


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http(url, *, method=None, headers=None, body=None, timeout=25):
    opener = (build_opener(ProxyHandler({}), NoRedirect())
              if urlsplit(url).hostname in {"localhost", "127.0.0.1", "::1"}
              else build_opener(NoRedirect()))
    return opener.open(Request(url, headers=headers or {}, data=body, method=method), timeout=timeout)


def json_http(url, *, payload=None, headers=None, method=None, timeout=25, max_bytes=None):
    headers = {"Accept": "application/json", **(headers or {})}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, ensure_ascii=False).encode()
    with http(url, method=method, headers=headers, body=body, timeout=timeout) as response:
        raw = response.read() if max_bytes is None else response.read(max_bytes + 1)
        if max_bytes is not None and len(raw) > max_bytes:
            raise ValueError("Слишком большой ответ API.")
        return json.loads(raw) if raw else None


def events(response):
    data = []
    for raw in response:
        line = raw.decode("utf-8").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line and data:
            yield "\n".join(data)
            data.clear()
    if data:
        yield "\n".join(data)
