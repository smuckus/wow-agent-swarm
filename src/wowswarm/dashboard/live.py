"""Read-only gateway to one private MediaMTX HLS path."""

import asyncio
import http.client
import re
from urllib.parse import urlsplit

_ASSET = re.compile(r"[a-zA-Z0-9_-]{1,100}\.(m3u8|mp4|mp|ts)")
_SESSION = re.compile(r"session=[a-zA-Z0-9_-]{1,128}")
_MEDIA_TYPES = {
    "m3u8": "application/vnd.apple.mpegurl",
    "mp4": "video/mp4",
    "mp": "video/mp4",
    "ts": "video/mp2t",
}
_MAX_ASSET = 4 << 20  # Match hlsSegmentMaxSize in server/viewer-stream.yaml.


class LiveStream:
    def __init__(self, endpoint: str):
        url = urlsplit(endpoint)
        if (
            url.scheme != "http"
            or not url.hostname
            or url.username is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
        ):
            raise ValueError("WOWSWARM_LIVE_URL must be an internal HTTP origin")
        self.hostname = url.hostname
        self.port = url.port or 80
        self.slots = asyncio.Semaphore(4)

    async def read(self, target: str, fetch_site: str | None) -> tuple[int, str, bytes]:
        if fetch_site not in (None, "none", "same-origin"):
            return 403, "text/plain", b"Cross-origin playback is disabled"
        asset, separator, query = target.partition("?")
        match = _ASSET.fullmatch(asset)
        if asset == "hls.min.js" and not separator:
            mime = "text/javascript; charset=utf-8"
        elif asset == "index.m3u8" and not separator:
            # MediaMTX normally redirects once to check for HTTPS-only cookies.
            # Request its query-string session mode directly on the internal HTTP hop.
            mime = _MEDIA_TYPES["m3u8"]
            target = f"{asset}?cookieCheck=1"
        elif match and asset != "index.m3u8" and _SESSION.fullmatch(query):
            mime = _MEDIA_TYPES[match[1]]
        else:
            return 404, "text/plain", b"Not found"
        if self.slots.locked():
            return 503, "text/plain", b"Stream is busy"
        async with self.slots:
            try:
                status, body = await asyncio.to_thread(self._fetch, target)
            except (OSError, http.client.HTTPException):
                return 503, "text/plain", b"Stream is unavailable"
        return status, mime if status == 200 else "text/plain", body

    def _fetch(self, asset: str) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection(self.hostname, self.port, timeout=1.5)
        try:
            connection.request("GET", f"/solocraft/{asset}")
            with connection.getresponse() as response:
                if response.status != 200:
                    status = 404 if response.status == 404 else 502
                    return status, b"Stream is unavailable"
                body = response.read(_MAX_ASSET + 1)
                if len(body) > _MAX_ASSET:
                    return 502, b"Stream response is too large"
                return 200, body
        finally:
            connection.close()
