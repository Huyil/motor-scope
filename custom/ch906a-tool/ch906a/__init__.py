"""CH906A 电池模拟器串口控制工具。

协议依据《CH906通讯协议.pdf》V1.2，并按真机固件 V2.22.0517 实测行为修正。
"""

from .client import CH906, DeviceMismatch, QueryFailed
from .config import (
    ConfigError,
    SafetyConfig,
    SafetyError,
    load_safety_config,
)
from .protocol import (
    CurrentRange,
    Measurement,
    OutOfRangeError,
    ProtocolError,
    ResponseError,
)
from .simulator import SimulatedCH906
from .transport import (
    IncompleteResponse,
    ResponseTimeout,
    SerialTransport,
    TransportError,
)

__version__ = "0.2.0"

__all__ = [
    "CH906",
    "ConfigError",
    "CurrentRange",
    "DeviceMismatch",
    "IncompleteResponse",
    "Measurement",
    "OutOfRangeError",
    "ProtocolError",
    "QueryFailed",
    "ResponseError",
    "ResponseTimeout",
    "SafetyConfig",
    "SafetyError",
    "SerialTransport",
    "SimulatedCH906",
    "TransportError",
    "__version__",
    "load_safety_config",
]
