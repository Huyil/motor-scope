"""CH906A 内存模拟器，用于无硬件演示与自动化测试。

行为按真机固件 V2.22.0517 实测结果实现：

* 设置命令无应答，查询命令返回一行文本（不含线路上的 NUL 噪声）；
* 数值回读为 6 字符定宽（``3.7000`` / ``21.000``）；
* ``DATA?`` 返回 ``data <电压>V,<电流>A|mA``；
* 未知命令：查询返回 ``0``，写入无应答（与真机一致，均无错误上报）。

与真机的差异：模拟器会把设定值钳位到 0 以上（真机曾接受负值），
因此它更适合演示正常用法，而不是复现固件缺陷。
"""

from __future__ import annotations

import math
from typing import Optional

from .protocol import format_bool, format_range, validate_command

_IDN = "CH906A;BEICH Electronic Technology Co.,Ltd;B0-28-11107;V2.22.0517"

# 真机实测的钳位上限（手册标称 20V/10A/1Ω）
_VSET_MAX = 21.0
_ISET_MAX = 10.5
_RES_MAX = 1.0


def _fmt6(value: float) -> str:
    """按设备风格格式化为 6 字符字段（``3.7000`` / ``21.000`` / ``-1.000``）。"""
    if abs(value) < 5e-10:
        value = 0.0
    sign = "-" if value < 0 else ""
    int_len = len(str(int(abs(value))))
    decimals = max(0, 6 - len(sign) - int_len - 1)
    return f"{value:.{decimals}f}"


class SimulatedCH906:
    """实现与 :class:`ch906a.transport.SerialTransport` 相同的 ``write``/``query`` 接口。"""

    def __init__(
        self,
        *,
        voltage: float = 3.7,
        current_limit: float = 0.01,
        resistance: float = 0.08,
        load: Optional[float] = None,
        output: bool = False,
        sense: bool = False,
        range_mode: int = 2,
        baudrate: int = 115200,
    ) -> None:
        self.voltage = float(voltage)
        self.current_limit = float(current_limit)
        self.resistance = float(resistance)
        self.load = None if load is None else float(load)
        self.output = bool(output)
        self.sense = bool(sense)
        self.range_mode = int(range_mode)
        self.baudrate = baudrate
        self.closed = False

    # -- 传输接口 ---------------------------------------------------------
    @property
    def is_open(self) -> bool:
        return not self.closed

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> "SimulatedCH906":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def write(self, command: str) -> str:
        text = validate_command(command)
        self._process(text)
        return text

    def query(self, command: str, timeout: Optional[float] = None) -> str:
        text = validate_command(command)
        response = self._process(text)
        if response is None:
            return ""
        return response

    # -- 设备行为 ---------------------------------------------------------
    def _measure(self) -> tuple[float, float]:
        if not self.output:
            return 0.0, 0.0
        if self.load is None or not math.isfinite(self.load):
            return self.voltage, 0.0
        resistance = max(self.resistance, 0.0)
        load = max(self.load, 1e-9)
        current = min(self.voltage / (resistance + load), max(self.current_limit, 0.0))
        voltage = max(self.voltage - current * resistance, 0.0)
        return voltage, current

    def _data_text(self, voltage: float, current: float) -> str:
        if current != 0 and abs(current) < 0.01:
            current_text = f"{current * 1e3:+.4f}mA"
        else:
            current_text = f"{current:+.4f}A"
        return f"data {_fmt6(voltage)}V,{current_text}"

    def _process(self, command: str) -> Optional[str]:
        """处理一行命令（可用 ``;`` 分隔多条），返回最后一条查询的响应。"""
        response: Optional[str] = None
        for part in command.split(";"):
            text = part.strip()
            if not text:
                continue
            result = self._process_one(text)
            if result is not None:
                response = result
        return response

    def _process_one(self, text: str) -> Optional[str]:
        body = text.strip()
        is_query = body.endswith("?")
        if is_query:
            body = body[:-1].strip()
        head, _, arg = body.upper().partition(" ")
        arg = arg.strip()

        if head == "*IDN":
            return _IDN if is_query else None

        if head == "ON":
            if is_query:
                return "1" if self.output else "0"
            try:
                self.output = format_bool(arg) == "1"
            except ValueError:
                pass
            return None

        if head == "DATA":
            if is_query:
                v, i = self._measure()
                return self._data_text(v, i)
            return None

        if head == "VOLT":
            if is_query:
                v, _ = self._measure()
                return _fmt6(v)
            return None

        if head == "CURR":
            if is_query:
                _, i = self._measure()
                return f"{i:+.4E}"
            return None

        if head == "VSET":
            if is_query:
                return _fmt6(self.voltage)
            try:
                self.voltage = min(max(float(arg), 0.0), _VSET_MAX)
            except ValueError:
                pass
            return None

        if head == "ISET":
            if is_query:
                return _fmt6(self.current_limit)
            try:
                self.current_limit = min(max(float(arg), 0.0), _ISET_MAX)
            except ValueError:
                pass
            return None

        if head == "RES":
            if is_query:
                return _fmt6(self.resistance)
            try:
                self.resistance = min(max(float(arg), 0.0), _RES_MAX)
            except ValueError:
                pass
            return None

        if head == "RANG":
            if is_query:
                return str(self.range_mode)
            try:
                self.range_mode = format_range(arg)
            except ValueError:
                pass
            return None

        if head == "SENSE":
            if is_query:
                return "1" if self.sense else "0"
            try:
                self.sense = format_bool(arg) == "1"
            except ValueError:
                pass
            return None

        if head == "RMTC":
            return None

        # 未知命令：与真机一样没有错误上报
        return "0" if is_query else None

    def __repr__(self) -> str:
        return (
            f"SimulatedCH906(voltage={self.voltage}, current_limit={self.current_limit}, "
            f"resistance={self.resistance}, load={self.load}, output={self.output})"
        )
