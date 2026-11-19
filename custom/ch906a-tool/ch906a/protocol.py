"""CH906A 电池模拟器 SCPI 协议编解码。

协议依据《CH906通讯协议.pdf》V1.2，并按真机固件 V2.22.0517 的实测行为做了
必要修正（详见 docs/protocol.md）：

* 下行、上行均为 ASCII，命令以 ``\\n``（<NL>）结束；
* 设置命令（ON/VSET/ISET/RES/RANG/SENSE/RMTC）**没有应答**，查询命令才返回一行；
* 上行行尾为 ``\\r\\n``；数值查询返回 **6 字符定宽**数字（如 ``3.7000``、``21.000``）；
* ``DATA?`` 实际返回 ``data 3.7010V,+0.0102mA``，电流单位会随量级变化（A/mA/uA）。

本模块只做纯文本编解码，不依赖 pyserial，便于单元测试。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import IntEnum
from typing import Union

TERMINATOR = "\n"
ENCODING = "ascii"

#: 手册给出的可设定范围（工具默认按此校验；可用 --no-check 跳过）
VSET_RANGE = (0.0, 20.0)
ISET_RANGE = (0.0, 10.0)
RES_RANGE = (0.0, 1.0)

Number = Union[int, float]


class ProtocolError(ValueError):
    """命令/数据不符合协议。"""


class OutOfRangeError(ProtocolError):
    """设定值超出协议范围。"""


class ResponseError(ProtocolError):
    """设备返回内容无法解析（通常意味着通信噪声或设备回了错误值）。"""


class CurrentRange(IntEnum):
    """电流量程。"""

    LOW = 0
    HIGH = 1
    AUTO = 2


RANGE_NAMES = {
    CurrentRange.LOW: "low",
    CurrentRange.HIGH: "high",
    CurrentRange.AUTO: "auto",
}
RANGE_LABELS = {
    CurrentRange.LOW: "低量程",
    CurrentRange.HIGH: "高量程",
    CurrentRange.AUTO: "自动量程",
}
_RANGE_ALIASES = {
    "0": 0, "low": 0, "l": 0, "低": 0, "低量程": 0,
    "1": 1, "high": 1, "h": 1, "高": 1, "高量程": 1,
    "2": 2, "auto": 2, "a": 2, "自动": 2, "自动量程": 2,
}


@dataclass(frozen=True)
class Measurement:
    """一次电压/电流测量，主单位分别为 V、A。"""

    voltage: float
    current: float
    voltage_raw: str = ""
    current_raw: str = ""

    def __str__(self) -> str:
        v = self.voltage_raw or f"{self.voltage:.4f}V"
        i = self.current_raw or f"{self.current:.4f}A"
        return f"{v}, {i}"


# --------------------------------------------------------------------------
# 数值格式
# --------------------------------------------------------------------------

_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_FIXED6_RE = re.compile(r"^[+-]?\d+\.\d+$")
_CURR_RE = re.compile(r"^[+-]?\d\.\d{4}E[+-]\d{2}$")
_IDN_RE = re.compile(r"^CH906", re.IGNORECASE)
_DATA_RE = re.compile(
    r"^data\s+([+-]?\d+(?:\.\d+)?)\s*(V|mV)\s*,\s*"
    r"([+-]?\d+(?:\.\d+)?)\s*(A|mA|uA|µA|μA)\s*$",
    re.IGNORECASE,
)

_VOLT_SCALE = {"V": 1.0, "MV": 1e-3}
# µA(U+00B5) 与 μA(U+03BC) 转大写后都是 ΜA(U+039C)，一个键即可
_CURR_SCALE = {"A": 1.0, "MA": 1e-3, "UA": 1e-6, "ΜA": 1e-6}


def format_number(value: Number) -> str:
    """把设定值格式化为设备易解析的十进制文本（不用科学计数法，除非极小值）。"""
    if isinstance(value, bool):
        raise ProtocolError("数值参数不能是布尔值")
    try:
        f = float(value)
    except (TypeError, ValueError) as exc:
        raise ProtocolError(f"不是合法数字: {value!r}") from exc
    if not math.isfinite(f):
        raise ProtocolError(f"不是有限数字: {value!r}")

    text = f"{f:.4f}".rstrip("0").rstrip(".")
    if text in ("", "-0"):
        text = "0"
    if text == "0" and f != 0:
        # 小于 0.0001 的值用通用格式，避免被四舍五入成 0
        text = f"{f:g}"
    return text


def _number_text(
    value: Number,
    limits: tuple[float, float],
    label: str,
    unit: str,
    *,
    check: bool = True,
) -> str:
    if isinstance(value, bool):
        raise ProtocolError(f"{label}参数不能是布尔值")
    try:
        f = float(value)
    except (TypeError, ValueError) as exc:
        raise ProtocolError(f"{label}参数必须是数字: {value!r}") from exc
    if not math.isfinite(f):
        raise ProtocolError(f"{label}参数必须是有限数字: {value!r}")
    lo, hi = limits
    if check and not (lo - 1e-12 <= f <= hi + 1e-12):
        raise OutOfRangeError(
            f"{label} {f:g}{unit} 超出范围 {lo:g}~{hi:g}{unit}"
            "（如确认设备允许，可加 --no-check）"
        )
    return format_number(f)


def format_bool(value: Union[bool, int, str]) -> str:
    """把 ON/OFF、0/1 统一成 ``1``/``0``。"""
    if isinstance(value, str):
        s = value.strip().upper()
        if s in ("1", "ON", "TRUE", "开", "打开"):
            return "1"
        if s in ("0", "OFF", "FALSE", "关", "关闭"):
            return "0"
        raise ProtocolError(f"开关值必须是 on/off 或 1/0: {value!r}")
    if isinstance(value, bool):
        return "1" if value else "0"
    if value == 0 or value == 1:
        return str(int(value))
    raise ProtocolError(f"开关值必须是 on/off 或 1/0: {value!r}")


def format_range(value: Union[int, str, CurrentRange]) -> int:
    """把 low/high/auto（或 0/1/2）统一成量程代码。"""
    if isinstance(value, CurrentRange):
        return int(value)
    if isinstance(value, bool):
        raise ProtocolError("量程必须是 low/high/auto 或 0/1/2")
    if isinstance(value, int):
        if value in (0, 1, 2):
            return value
        raise ProtocolError(f"量程代码必须是 0/1/2: {value!r}")
    key = str(value).strip().lower()
    if key in _RANGE_ALIASES:
        return _RANGE_ALIASES[key]
    raise ProtocolError(f"量程必须是 low/high/auto 或 0/1/2: {value!r}")


# --------------------------------------------------------------------------
# 命令构造
# --------------------------------------------------------------------------

def cmd_idn() -> str:
    return "*IDN?"


def cmd_output(on: Union[bool, int, str]) -> str:
    return f"ON {format_bool(on)}"


def cmd_output_query() -> str:
    return "ON?"


def cmd_measure() -> str:
    return "DATA?"


def cmd_voltage_query() -> str:
    return "VOLT?"


def cmd_current_query() -> str:
    return "CURR?"


def cmd_set_voltage(value: Number, *, check: bool = True) -> str:
    return "VSET " + _number_text(value, VSET_RANGE, "电压", "V", check=check)


def cmd_voltage_set_query() -> str:
    return "VSET?"


def cmd_set_current(value: Number, *, check: bool = True) -> str:
    return "ISET " + _number_text(value, ISET_RANGE, "电流", "A", check=check)


def cmd_current_set_query() -> str:
    return "ISET?"


def cmd_set_resistance(value: Number, *, check: bool = True) -> str:
    return "RES " + _number_text(value, RES_RANGE, "内阻", "Ω", check=check)


def cmd_resistance_query() -> str:
    return "RES?"


def cmd_set_range(value: Union[int, str, CurrentRange]) -> str:
    return f"RANG {format_range(value)}"


def cmd_range_query() -> str:
    return "RANG?"


def cmd_set_sense(on: Union[bool, int, str]) -> str:
    return f"SENSE {format_bool(on)}"


def cmd_sense_query() -> str:
    return "SENSE?"


def cmd_remote_compensate() -> str:
    return "RMTC"


def validate_command(command: str) -> str:
    """校验用户通过 raw 输入的命令：单行、可打印 ASCII、非空。"""
    if not isinstance(command, str):
        raise ProtocolError("命令必须是字符串")
    text = command.strip(" \t")
    if not text:
        raise ProtocolError("命令不能为空")
    if "\r" in text or "\n" in text:
        raise ProtocolError("一次只能发送一行命令")
    if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in text):
        raise ProtocolError("命令只能包含可打印 ASCII 字符")
    return text


# --------------------------------------------------------------------------
# 响应解析
# --------------------------------------------------------------------------

def parse_idn(text: str) -> str:
    s = text.strip()
    if not s or any(ord(ch) < 0x20 for ch in s):
        raise ResponseError(f"IDN 响应异常: {text!r}")
    if len(s) > 128 or not (1 <= s.count(";") <= 5):
        raise ResponseError(f"IDN 长度/字段异常（可能受到干扰）: {text!r}")
    if not _IDN_RE.match(s):
        raise ResponseError(f"不是 CH906 的 IDN（可能受到干扰）: {text!r}")
    return s


def _parse_six(text: str, label: str) -> float:
    """解析 6 字符定宽数值，例如 ``3.7000`` / ``21.000`` / ``-1.000``。"""
    s = text.strip()
    if len(s) != 6 or not _FIXED6_RE.match(s):
        raise ResponseError(f"{label}响应格式异常: {text!r}（期望 6 字符数字）")
    return float(s)


def parse_voltage(text: str) -> float:
    return _parse_six(text, "电压")


def parse_setpoint(text: str, label: str = "设定值") -> float:
    return _parse_six(text, label)


def parse_resistance(text: str) -> float:
    return _parse_six(text, "内阻")


def parse_set_current(text: str) -> float:
    return _parse_six(text, "设定电流")


def parse_current(text: str) -> float:
    """解析 CURR? 的科学计数法（如 ``+0.0150E-03``，单位 A）。"""
    s = text.strip()
    if not _CURR_RE.match(s):
        raise ResponseError(f"电流响应格式异常: {text!r}")
    return float(s)


def parse_bool(text: str) -> bool:
    s = text.strip()
    if s == "1":
        return True
    if s == "0":
        return False
    raise ResponseError(f"开关响应格式异常: {text!r}（期望 0/1）")


def parse_range(text: str) -> CurrentRange:
    s = text.strip()
    if s not in ("0", "1", "2"):
        raise ResponseError(f"量程响应格式异常: {text!r}（期望 0/1/2）")
    return CurrentRange(int(s))


def parse_measurement(text: str) -> Measurement:
    """解析 DATA? 实际格式：``data 3.7010V,+0.0102mA``。

    也兼容手册中的 ``<NR2>,<NR2>`` 形式（默认单位 V、A）。
    """
    s = text.strip()
    match = _DATA_RE.match(s)
    if match:
        v_text, v_unit, i_text, i_unit = match.groups()
        v = float(v_text) * _VOLT_SCALE[v_unit.upper()]
        i = float(i_text) * _CURR_SCALE[i_unit.upper()]
        v_raw = f"{v_text}{v_unit}"
        i_raw = f"{i_text}{i_unit}"
        return Measurement(v, i, v_raw, i_raw)

    parts = [p.strip() for p in s.split(",")]
    if len(parts) == 2 and all(_NUM_RE.match(p) for p in parts):
        return Measurement(float(parts[0]), float(parts[1]), parts[0] + "V", parts[1] + "A")
    raise ResponseError(f"测量响应格式异常: {text!r}")
