"""网络端口辅助。"""

from __future__ import annotations

import socket


def ensure_port_available(host: str, port: int) -> None:
    """端口有活动监听时抛 OSError。

    只探测“能否连上”，不占用端口；TIME_WAIT 不会误判为占用。
    真正 bind 时允许 SO_REUSEADDR，以便 Windows 在 TIME_WAIT 后快速重启。
    """
    port = int(port)
    if port <= 0:
        return
    probe = str(host or "127.0.0.1")
    if probe in ("0.0.0.0", ""):
        probe = "127.0.0.1"
    elif probe == "::":
        probe = "::1"
    family = socket.AF_INET6 if ":" in probe else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        try:
            sock.connect((probe, port))
        except OSError:
            return
        raise OSError(f"端口 {probe}:{port} 已有程序监听")
