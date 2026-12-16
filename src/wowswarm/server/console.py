"""Type a line into the mangosd server console (the container's stdin).

Only needed once, to create the admin account that SOAP then uses for
everything else. This talks to the Docker Engine API directly, attaching to the
container's stdin. Closing the connection does not close the container's stdin
(Compose does not set `stdin_once`), so the server keeps running.
"""

from __future__ import annotations

import os
import socket
import time


def _docker_socket_path() -> str:
    host = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")
    if not host.startswith("unix://"):
        raise RuntimeError(f"only a unix-socket DOCKER_HOST is supported, not {host!r}")
    return host[len("unix://") :]


def send_console_line(container_id: str, line: str) -> None:
    if "\n" in line or "\r" in line:
        raise ValueError("send one console line at a time")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(_docker_socket_path())
        request = (
            f"POST /containers/{container_id}/attach?stream=1&stdin=1 HTTP/1.1\r\n"
            "Host: docker\r\n"
            "Upgrade: tcp\r\n"
            "Connection: Upgrade\r\n"
            "Content-Length: 0\r\n\r\n"
        )
        sock.sendall(request.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                break
            head += chunk
        status = head.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 101 " not in status and " 200 " not in status:
            raise RuntimeError(f"Docker refused to attach to {container_id}: {status}")
        # The console runs on a TTY, where Enter arrives as a carriage return.
        sock.sendall(line.encode() + b"\r")
        time.sleep(0.5)
