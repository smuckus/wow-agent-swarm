"""GM console over VMaNGOS's SOAP interface.

The server runs each command with console rights and returns its text output.
A failed command comes back as a SOAP fault that carries the same text.
"""

from __future__ import annotations

import base64
import urllib.error
import urllib.request
from xml.etree import ElementTree
from xml.sax.saxutils import escape

_ENVELOPE = (
    '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/"'
    ' xmlns:ns1="urn:MaNGOS"><SOAP-ENV:Body><ns1:executeCommand>'
    "<command>{command}</command>"
    "</ns1:executeCommand></SOAP-ENV:Body></SOAP-ENV:Envelope>"
)


class GMError(Exception):
    """The GM console could not be reached or the login was refused."""


class GMCommandError(GMError):
    """The server ran the command and reported that it failed."""

    def __init__(self, command: str, output: str) -> None:
        super().__init__(f"{command!r} failed: {output.strip() or '(no output)'}")
        self.command = command
        self.output = output


def build_request(command: str) -> bytes:
    return _ENVELOPE.format(command=escape(command)).encode()


def parse_response(command: str, body: bytes) -> str:
    """Return the command output, or raise GMCommandError for a SOAP fault."""
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError as exc:
        raise GMError(f"unreadable SOAP response: {body[:200]!r}") from exc

    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "Fault":
            detail = ""
            for child in element.iter():
                child_tag = child.tag.rsplit("}", 1)[-1]
                if child_tag in ("faultstring", "detail") and child.text:
                    detail += child.text
            raise GMCommandError(command, detail)
        if tag == "result":
            return element.text or ""
    raise GMError(f"SOAP response has no result: {body[:200]!r}")


class SoapGM:
    """Run GM commands as `account` (which needs GM level 6, administrator)."""

    def __init__(
        self, host: str, port: int, account: str, password: str, timeout: float = 30.0
    ) -> None:
        self.url = f"http://{host}:{port}/"
        token = base64.b64encode(f"{account}:{password}".encode()).decode()
        self._headers = {
            "Content-Type": "text/xml",
            "SOAPAction": "urn:MaNGOS",
            "Authorization": f"Basic {token}",
        }
        self.timeout = timeout

    def execute(self, command: str) -> str:
        request = urllib.request.Request(
            self.url, data=build_request(command), headers=self._headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()
            if exc.code in (401, 403):
                raise GMError(
                    f"SOAP login refused (HTTP {exc.code}): check the admin account and that "
                    "its GM level is 6"
                ) from exc
            if exc.code != 500:  # gSOAP sends faults with HTTP 500
                raise GMError(f"SOAP request failed with HTTP {exc.code}") from exc
        except OSError as exc:
            raise GMError(f"cannot reach the SOAP console at {self.url}: {exc}") from exc
        return parse_response(command, body)

    def __call__(self, command: str) -> str:
        return self.execute(command)
