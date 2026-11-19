"""CH906A 高层客户端：查询重试、设定值回读校验。"""

from __future__ import annotations

import time
from typing import Callable, Optional, TypeVar, Union

from . import protocol as P
from .config import SENSE_LOCKED_MESSAGE, SafetyError
from .protocol import (
    CurrentRange,
    Measurement,
    ProtocolError,
    ResponseError,
    validate_command,
)
from .transport import (
    IncompleteResponse,
    ResponseTimeout,
    SerialTransport,
    TransportError,
)

T = TypeVar("T")


class QueryFailed(ProtocolError):
    """多次重试后仍无法得到可解析的响应。"""


class DeviceMismatch(ProtocolError):
    """写入后回读值与目标不一致（设备未接受、被钳位或通信受扰）。"""


class CH906:
    """电池模拟器客户端。

    :param transport: 实现 ``write``/``query`` 的传输对象（真实串口或模拟器）
    :param retries: 单次操作的最大尝试次数
    :param settle: 设置命令后等待设备稳定的时间（秒）
    :param check_limits: 是否按手册范围校验设定值
    :param verify: 写入后是否回读校验
    :param allow_remote_sense: 是否允许打开远端测量（默认 False，安全锁定）
    :param output_settle: 开输出后等待软启动建立的时间（实测约 1.2s）
    """

    def __init__(
        self,
        transport,
        *,
        retries: int = 3,
        settle: float = 0.05,
        check_limits: bool = True,
        verify: bool = True,
        allow_remote_sense: bool = False,
        output_settle: float = 1.5,
    ) -> None:
        self.transport = transport
        self.retries = max(1, int(retries))
        self.settle = max(0.0, float(settle))
        self.check_limits = check_limits
        self.verify = verify
        self.allow_remote_sense = bool(allow_remote_sense)
        self.output_settle = max(0.0, float(output_settle))
        self._port = None
        self._baudrate = None
        self._timeout = None
        #: 最近一次 set_output(True) 是否因安全策略强制关闭了 SENSE
        self.forced_sense_off = False

    # -- 生命周期 ---------------------------------------------------------
    @classmethod
    def connect(
        cls,
        port: str,
        baudrate: int = 115200,
        timeout: float = 1.0,
        **kwargs,
    ) -> "CH906":
        client = cls(SerialTransport(port, baudrate, timeout), **kwargs)
        client._port = port
        client._baudrate = baudrate
        client._timeout = timeout
        return client

    def reconnect(self) -> None:
        """关闭并重新打开同一串口；USB 重枚举/句柄失效后恢复采样。"""
        if not self._port:
            raise TransportError("未记录串口，无法自动重连")
        try:
            self.transport.close()
        except Exception:
            pass
        self.transport = SerialTransport(
            self._port, self._baudrate or 115200, self._timeout or 1.0
        )

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "CH906":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- 查询 -------------------------------------------------------------
    def _query(
        self,
        command: str,
        parser: Callable[[str], T],
        attempts: Optional[int] = None,
    ) -> T:
        attempts = self.retries if attempts is None else max(1, attempts)
        last_error: Optional[BaseException] = None
        for _ in range(attempts):
            try:
                line = self.transport.query(command)
                return parser(line)
            except (ResponseTimeout, IncompleteResponse, ResponseError) as exc:
                last_error = exc
                time.sleep(0.03)
        raise QueryFailed(f"查询 {command!r} 失败（重试 {attempts} 次）：{last_error}") from last_error

    def _query_stable(
        self,
        command: str,
        parser: Callable[[str], T],
        reads: int = 2,
    ) -> T:
        """连续读取多次并要求结果一致，用于过滤偶发的位翻转。"""
        last_values: list[T] = []
        for _ in range(self.retries):
            values = [self._query(command, parser) for _ in range(reads)]
            last_values = values
            if all(value == values[0] for value in values[1:]):
                return values[0]
            time.sleep(0.02)
        raise QueryFailed(
            f"查询 {command!r} 连续多次结果不一致：{last_values!r}（通信干扰较强）"
        )

    def _apply(
        self,
        command: str,
        target,
        getter: Callable[[], T],
        equals: Callable[[T, object], bool],
        label: str,
    ):
        """发送设置命令，回读并校验；不一致则重试。"""
        self.transport.write(command)
        if not self.verify:
            time.sleep(self.settle)
            return None

        time.sleep(self.settle)
        actual = None
        last_error: Optional[BaseException] = None
        for _ in range(self.retries):
            try:
                actual = getter()
            except QueryFailed as exc:
                last_error = exc
                # 回读失败时重发一次设置，避免命令本身被干扰
                self.transport.write(command)
                time.sleep(self.settle)
                continue
            if equals(actual, target):
                return actual
            self.transport.write(command)
            time.sleep(self.settle)

        if actual is None and last_error is not None:
            raise last_error
        raise DeviceMismatch(
            f"{label}未生效：目标 {target!r}，设备回读 {actual!r}"
            "（可能被设备钳位或通信受扰）"
        )

    # -- 系统 -------------------------------------------------------------
    def idn(self) -> str:
        return self._query(P.cmd_idn(), P.parse_idn)

    # -- 输出 -------------------------------------------------------------
    def get_output(self) -> bool:
        return self._query_stable(P.cmd_output_query(), P.parse_bool)

    def _force_sense_off(self) -> None:
        """强制关闭远端测量并回读确认；无法确认时拒绝继续。"""
        for _ in range(self.retries):
            self.transport.write(P.cmd_set_sense(False))
            time.sleep(self.settle)
            try:
                if not self.get_sense():
                    self.forced_sense_off = True
                    return
            except QueryFailed:
                pass
        raise SafetyError(
            "无法确认远端测量已关闭，已拒绝开启输出。\n"
            "请检查接线/通信后重试，或先用 sense off 确认。"
        )

    def set_output(self, on: Union[bool, int, str]) -> Optional[bool]:
        desired = P.format_bool(on) == "1"
        self.forced_sense_off = False
        if desired and not self.allow_remote_sense:
            # 开输出前必须确认 SENSE 已关，否则输出瞬间可能升到 21V
            if self.get_sense():
                self._force_sense_off()
        result = self._apply(
            P.cmd_output(on),
            desired,
            self.get_output,
            lambda actual, target: bool(actual) == target,
            "输出开关",
        )
        if desired:
            # ON? 会立刻变 1，但输出软启动约 1.2s 才建立电压
            time.sleep(self.output_settle)
        return result

    # -- 测量 -------------------------------------------------------------
    def measure(self) -> Measurement:
        return self._query(P.cmd_measure(), P.parse_measurement)

    def measure_voltage(self) -> float:
        return self._query(P.cmd_voltage_query(), P.parse_voltage)

    def measure_current(self) -> float:
        return self._query(P.cmd_current_query(), P.parse_current)

    # -- 设定值 -----------------------------------------------------------
    def get_voltage(self) -> float:
        return self._query_stable(P.cmd_voltage_set_query(), P.parse_voltage)

    def set_voltage(self, value: float) -> Optional[float]:
        command = P.cmd_set_voltage(value, check=self.check_limits)
        target = float(value)
        return self._apply(
            command,
            target,
            self.get_voltage,
            lambda actual, expected: abs(actual - expected) <= 1e-3,
            "电压设定",
        )

    def get_current(self) -> float:
        return self._query_stable(P.cmd_current_set_query(), P.parse_set_current)

    def set_current(self, value: float) -> Optional[float]:
        command = P.cmd_set_current(value, check=self.check_limits)
        target = float(value)
        return self._apply(
            command,
            target,
            self.get_current,
            lambda actual, expected: abs(actual - expected) <= 1e-3,
            "电流设定",
        )

    def get_resistance(self) -> float:
        return self._query_stable(P.cmd_resistance_query(), P.parse_resistance)

    def set_resistance(self, value: float) -> Optional[float]:
        command = P.cmd_set_resistance(value, check=self.check_limits)
        target = float(value)
        return self._apply(
            command,
            target,
            self.get_resistance,
            lambda actual, expected: abs(actual - expected) <= 1e-3,
            "内阻设定",
        )

    def get_range(self) -> CurrentRange:
        return self._query_stable(P.cmd_range_query(), P.parse_range)

    def set_range(self, value: Union[int, str, CurrentRange]) -> Optional[CurrentRange]:
        code = P.format_range(value)
        target = CurrentRange(code)
        return self._apply(
            P.cmd_set_range(code),
            target,
            self.get_range,
            lambda actual, expected: CurrentRange(actual) == expected,
            "电流量程",
        )

    def get_sense(self) -> bool:
        return self._query_stable(P.cmd_sense_query(), P.parse_bool)

    def set_sense(self, on: Union[bool, int, str]) -> Optional[bool]:
        desired = P.format_bool(on) == "1"
        if desired and not self.allow_remote_sense:
            raise SafetyError(SENSE_LOCKED_MESSAGE)
        return self._apply(
            P.cmd_set_sense(on),
            desired,
            self.get_sense,
            lambda actual, target: bool(actual) == target,
            "远端测量",
        )

    def remote_compensate(self) -> None:
        """执行一次远端补偿（仅硬件 V2.0+；无回读）。"""
        self.transport.write(P.cmd_remote_compensate())
        time.sleep(max(self.settle, 0.3))

    # -- 原始命令 ---------------------------------------------------------
    def _guard_raw(self, command: str) -> None:
        """安全锁定时，拦截 raw 中绕过策略的命令。"""
        for part in command.split(";"):
            tokens = part.strip().split()
            if not tokens:
                continue
            head = tokens[0].upper()
            if head.endswith("?"):
                continue
            arg = " ".join(tokens[1:]).strip().upper()
            if head == "SENSE" and arg not in ("0", "OFF"):
                raise SafetyError(SENSE_LOCKED_MESSAGE)
            if head == "ON" and arg not in ("0", "OFF"):
                raise SafetyError(
                    "安全策略：请使用 output on/off 控制输出"
                    "（它会先确认远端测量已关闭），不要用 raw 发送 ON 1。"
                )

    def raw(self, command: str) -> Optional[str]:
        """发送任意命令；带 ``?`` 的会返回原始响应行（不做解析）。"""
        text = validate_command(command)
        if not self.allow_remote_sense:
            self._guard_raw(text)
        if text.endswith("?"):
            return self.transport.query(text)
        self.transport.write(text)
        time.sleep(self.settle)
        return None

    # -- 汇总 -------------------------------------------------------------
    def status(self) -> dict:
        """一次性读取设备全部状态。"""
        idn = self.idn()
        output = self.get_output()
        voltage_set = self.get_voltage()
        current_set = self.get_current()
        resistance = self.get_resistance()
        range_mode = self.get_range()
        sense = self.get_sense()
        measurement = self.measure()
        return {
            "idn": idn,
            "output": output,
            "voltage_set": voltage_set,
            "current_set": current_set,
            "resistance": resistance,
            "range": P.RANGE_NAMES[range_mode],
            "range_code": int(range_mode),
            "sense": sense,
            "sense_locked": not self.allow_remote_sense,
            "allow_remote_sense": self.allow_remote_sense,
            "voltage": measurement.voltage,
            "current": measurement.current,
            "measurement_raw": str(measurement),
        }
