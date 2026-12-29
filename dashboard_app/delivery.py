"""Faster page delivery: compressed responses and long-lived static files."""

import gzip
import os

from flask import request

_MIN_BYTES = 1024
_TYPES = ("text/", "application/json", "application/javascript",
          "image/svg+xml", "application/manifest+json")
_cache = {}          # static file URL + ETag -> compressed bytes


def init_app(app):
    @app.url_defaults
    def _static_version(endpoint, values):
        # The file's own change time: an edited file gets a new address.
        if endpoint != "static" or "v" in values or not values.get("filename"):
            return
        try:
            path = os.path.join(app.static_folder, values["filename"])
            values["v"] = format(int(os.stat(path).st_mtime), "x")
        except OSError:
            pass

    @app.after_request
    def _deliver(resp):
        static = request.endpoint == "static"
        if static and resp.status_code in (200, 304) and request.args.get("v"):
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return _compress(resp, static)


def _compress(resp, static):
    if (resp.status_code != 200 or request.method != "GET"
            or not (resp.mimetype or "").startswith(_TYPES)
            or resp.headers.get("Content-Encoding")):
        return resp
    resp.vary.add("Accept-Encoding")
    if not request.accept_encodings["gzip"]:
        return resp
    etag = resp.get_etag()[0]
    key = (request.path, etag) if static and etag else None
    body = _cache.get(key) if key else None
    if body is None:
        resp.direct_passthrough = False
        data = resp.get_data()
        if len(data) < _MIN_BYTES:
            return resp
        body = gzip.compress(data, 9 if static else 5, mtime=0)
        if key:
            for old in [k for k in _cache if k[0] == key[0]]:
                _cache.pop(old, None)
            _cache[key] = body
    else:
        resp.direct_passthrough = False
        resp.close()             # the file that would have been sent
    resp.set_data(body)
    resp.headers["Content-Encoding"] = "gzip"
    if etag:
        resp.set_etag(etag, weak=True)
    return resp
