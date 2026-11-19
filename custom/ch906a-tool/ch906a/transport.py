"""串口传输层。

处理 CH906A 的实际线路特性：

* 每条命令后设备先发约 100 个 0x00 字节，再发 ASCII 响应；
* 偶发首字节丢失/位翻转（USB-RS485 方向切换导致），由上层重试；
* 响应以 ``\\r\\n`` 结束。

因此读取时丢弃 0x00 等非打印字节、按 ``\\n`` 切帧，并限制单行长度。
"""

from __future__ import annotations

import time
from typing import Iterable, Optional

from .protocol import ProtocolError, TERMINATOR, parse_idn, validate_command

DEFAULT_BAUDRATE = 115200
DEFAULT_TIMEOUT = 1.0
PROBE_BAUDRATES = (115200, 9600, 57600, 38400, 19200, 4800)
_MAX_LINE = 1024


class TransportError(OSError):
    """串口打开/读写出错。"""


class ResponseTimeout(TimeoutError):
    """等待响应超时。"""


class IncompleteResponse(TimeoutError):
    """收到了部分响应但始终没有行尾。"""


def list_ports() -> list[tuple[str, str]]:
    """返回 ``[(设备名, 描述), ...]``；未安装 pyserial 时返回空列表。"""
    try:
        from serial.tools import list_ports as _list_ports
    except ImportError:
        return []
    return [(p.device, p.description or "") for p in _list_ports.comports()]


def autodetect_port() -> Optional[str]:
    """只有一个串口时直接返回它，否则返回 None。"""
    ports = list_ports()
    if len(ports) == 1:
        return ports[0][0]
    return None


class SerialTransport:
    """基于 pyserial 的同步请求/响应传输。"""

    def __init__(
        self,
        port: str,
        baudrate: int = DEFAULT_BAUDRATE,
        timeout: float = DEFAULT_TIMEOUT,
        *,
        write_timeout: Optional[float] = None,
    ) -> None:
        try:
            import serial  # noqa: F401
        except ImportError as exc:  # pragma: no cover - 环境相关
            raise TransportError(
                "未安装 pyserial，请先执行：python -m pip install pyserial"
            ) from exc

        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.dropped_bytes = 0
        self._serial = serial
        try:
            self._ser = serial.Serial(
                port=port,
                baudrate=baudrate,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=min(0.05, timeout),
                write_timeout=write_timeout or timeout,
            )
        except Exception as exc:  # serial.SerialException 等
            raise TransportError(
                f"打开串口 {port} 失败：{exc}\n"
                "请检查：端口号是否正确、是否被其他软件占用、USB 驱动是否安装。"
            ) from exc

    # -- 生命周期 ---------------------------------------------------------
    @property
    def is_open(self) -> bool:
        return bool(getattr(self._ser, "is_open", False))

    def close(self) -> None:
        try:
            self._ser.close()
        except Exception:
            pass

    def __enter__(self) -> "SerialTransport":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- 底层收发 ---------------------------------------------------------
    def write(self, command: str) -> str:
        """发送一行命令（自动补 ``\\n``），不等待响应。"""
        text = validate_command(command)
        try:
            self._ser.reset_input_buffer()
            self._ser.write((text + TERMINATOR).encode("ascii"))
            self._ser.flush()
        except Exception as exc:
            raise TransportError(f"串口写入失败：{exc}") from exc
        return text

    def readline(self, timeout: Optional[float] = None) -> str:
        """读取一行响应，自动过滤 NUL 等噪声。"""
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        buf = bytearray()
        while time.monotonic() < deadline:
            try:
                waiting = self._ser.in_waiting
            except Exception as exc:
                raise TransportError(f"串口读取失败：{exc}") from exc

            if not waiting:
                time.sleep(0.001)
                continue

            try:
                chunk = self._ser.read(min(waiting, 4096))
            except Exception as exc:
                raise TransportError(f"串口读取失败：{exc}") from exc

            for byte in chunk:
                if byte == 0x0A:  # \n
                    line = bytes(buf).rstrip(b"\r").decode("ascii", "replace")
                    return line
                if byte == 0x0D or 0x20 <= byte <= 0x7E:
                    if len(buf) < _MAX_LINE:
                        buf.append(byte)
                else:
                    self.dropped_bytes += 1

        if buf:
            raise IncompleteResponse(
                f"响应不完整（缺少换行）: {bytes(buf)[:100]!r}"
            )
        raise ResponseTimeout(
            f"{self.port} 在 {timeout if timeout is not None else self.timeout:.2f}s 内无响应"
        )

    def query(self, command: str, timeout: Optional[float] = None) -> str:
        """发送查询并读取一行响应。"""
        self.write(command)
        return self.readline(timeout)


def probe_baudrates(
    port: str,
    baudrates: Iterable[int] = PROBE_BAUDRATES,
    timeout: float = 0.5,
) -> Optional[tuple[int, str]]:
    """在给定串口上尝试常见波特率，返回 ``(波特率, IDN)`` 或 None。"""
    for baud in baudrates:
        transport = None
        try:
            transport = SerialTransport(port, baudrate=baud, timeout=timeout)
            line = transport.query("*IDN?", timeout=timeout)
            return baud, parse_idn(line)
        except (TransportError, ResponseTimeout, IncompleteResponse, ProtocolError):
            continue
        finally:
            if transport is not None:
                transport.close()
    return None
