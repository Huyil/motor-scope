"""把 CH906A 模拟成 MotorScope 可读写的 TCL 伪 MCU。

MotorScope 的 ``attach`` 源本质是一个 OpenOCD Tcl-RPC 端点：它按地址发
``ms_read`` / ``mww``，拿回 32 位字或写入寄存器。本模块启动一个“假 OpenOCD”，
把 CH906A 映射到 SFR 寄存器区：

    0x40000000  VMEAS   实测电压   uV，只读
    0x40000004  IMEAS   实测电流   uA，只读
    0x40000008  VSET    电压设定   mV，可写
    0x4000000C  ISET    电流设定   mA，可写
    0x40000010  CTRL    输出/量程/远端位，可写（SENSE 位被安全策略拒绝）
    0x40000014  RES     内阻设定   mΩ，可写
    0x40000018  STATUS  输出/远端/数据有效位，只读
    0x4000001C  SAMPLE  采样计数，只读
    0x40000020  POWER   功率       uW，只读
    0x40000024  ID      设备 ID 0x906A，只读

对应的 MotorScope 型号/寄存器表在 ``D:/Code/motor-scope/profiles/CH906A``。
0x20000000/4/8/C 保留为旧版 RAM 伪地址兼容。

用法（通常由 ``python -m ch906a scope`` 调用）::

    bridge = TclBridge(port=6767)
    bridge.writer = RegisterWriter(client, bridge, lock)
    bridge.start()
    SamplerThread(client, bridge, rate=20).start()
    MotorScopeClient("http://127.0.0.1:8899").ensure_ch906a_source(6767)
"""

from __future__ import annotations

import json
import re
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from typing import Any, List, Optional

from .netutil import ensure_port_available
from .protocol import ProtocolError
from .transport import ResponseTimeout, TransportError

DELIM = b"\x1a"

# 早期 RAM 伪地址（兼容已有文档/测试）
VOLTAGE_ADDR = 0x20000000
CURRENT_ADDR = 0x20000004
COUNTER_ADDR = 0x20000008
FLAGS_ADDR = 0x2000000C

# CH906A 型号的 SFR 寄存器区，对应 profiles/CH906A/signals.json
SFR_BASE = 0x40000000
VMEAS_ADDR = SFR_BASE + 0x00
IMEAS_ADDR = SFR_BASE + 0x04
VSET_ADDR = SFR_BASE + 0x08
ISET_ADDR = SFR_BASE + 0x0C
CTRL_ADDR = SFR_BASE + 0x10
RES_ADDR = SFR_BASE + 0x14
STATUS_ADDR = SFR_BASE + 0x18
SAMPLE_ADDR = SFR_BASE + 0x1C
POWER_ADDR = SFR_BASE + 0x20
ID_ADDR = SFR_BASE + 0x24
DEVICE_ID = 0x906A

SCALE = 1e-6          # 电压/电流测量：uV / uA
SET_SCALE = 1e-3      # VSET mV、ISET mA、RES mΩ（写寄存器更顺手）

_REGION_RE = re.compile(r"\{0x([0-9a-fA-F]+)\s+(\d+)\}")
_READ_MEMORY_RE = re.compile(
    r"^read_memory\s+0x([0-9a-fA-F]+)\s+(8|16|32)\s+(\d+)\s*$", re.IGNORECASE
)
_WRITE_RE = re.compile(
    r"^(mww|mwh|mwb)\s+0x([0-9a-fA-F]+)\s+(0x[0-9a-fA-F]+|\d+)\s*$",
    re.IGNORECASE,
)


def _u32(value: int) -> int:
    return int(value) & 0xFFFFFFFF


def _s32(value: int) -> int:
    value = int(value) & 0xFFFFFFFF
    return value - 0x100000000 if value & 0x80000000 else value


@dataclass(frozen=True)
class Snapshot:
    voltage: float = 0.0
    current: float = 0.0
    count: int = 0
    valid: bool = False
    updated: float = 0.0
    error: str = ""
    # 设备状态（由启动同步 + TCL/网页写入维护）
    vset: float = 0.0
    iset: float = 0.0
    resistance: float = 0.0
    range_mode: int = 2
    output: bool = False
    sense: bool = False


class TclBridge:
    """OpenOCD Tcl-RPC 兼容的 CH906A 伪 MCU。

    writer 为可选回调 ``writer(addr, size, value)``；提供后支持 mww/mwh/mwb 写入。
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 6767,
        *,
        stale_after: float = 2.0,
        writer=None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.stale_after = max(0.2, float(stale_after))
        self.writer = writer
        self._lock = threading.Lock()
        self._snapshot = Snapshot()
        self._server: Optional[socketserver.ThreadingTCPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._stopped = False
        self.clients = 0

    # -- 数据 -------------------------------------------------------------
    @property
    def snapshot(self) -> Snapshot:
        with self._lock:
            return self._snapshot

    def update(self, voltage: float, current: float) -> None:
        with self._lock:
            old = self._snapshot
            self._snapshot = replace(
                old,
                voltage=float(voltage),
                current=float(current),
                count=old.count + 1,
                valid=True,
                updated=time.monotonic(),
                error="",
            )

    def mark_error(self, error: str) -> None:
        with self._lock:
            self._snapshot = replace(
                self._snapshot,
                valid=False,
                error=str(error)[:300],
            )

    def update_state(self, **changes) -> None:
        with self._lock:
            self._snapshot = replace(self._snapshot, **changes)

    # -- 地址映射 ---------------------------------------------------------
    def word_at(self, addr: int) -> int:
        addr = int(addr) & ~0x3
        s = self.snapshot
        fresh = s.valid and (time.monotonic() - s.updated) <= self.stale_after
        if addr in (VOLTAGE_ADDR, VMEAS_ADDR):
            return _u32(round(s.voltage / SCALE))
        if addr in (CURRENT_ADDR, IMEAS_ADDR):
            return _u32(round(s.current / SCALE))
        if addr == VSET_ADDR:
            return _u32(round(s.vset / SET_SCALE))
        if addr == ISET_ADDR:
            return _u32(round(s.iset / SET_SCALE))
        if addr == RES_ADDR:
            return _u32(round(s.resistance / SET_SCALE))
        if addr == CTRL_ADDR:
            return ((1 if s.output else 0)
                    | ((int(s.range_mode) & 3) << 1)
                    | ((1 if s.sense else 0) << 3))
        if addr == STATUS_ADDR:
            return ((1 if s.output else 0)
                    | ((1 if s.sense else 0) << 1)
                    | ((1 if fresh else 0) << 2))
        if addr in (COUNTER_ADDR, SAMPLE_ADDR):
            return s.count & 0xFFFFFFFF
        if addr == FLAGS_ADDR:
            return 1 if fresh else 0
        if addr == POWER_ADDR:
            return _u32(round(s.voltage * s.current / SCALE))
        if addr == ID_ADDR:
            return DEVICE_ID
        return 0

    def _read_regions(self, body: str) -> str:
        values: List[int] = []
        for addr_text, count_text in _REGION_RE.findall(body):
            addr = int(addr_text, 16)
            count = int(count_text)
            for index in range(count):
                values.append(self.word_at(addr + index * 4))
        return " ".join(str(v) for v in values)

    # -- Tcl 协议 ---------------------------------------------------------
    def dispatch(self, command: str) -> str:
        text = command.strip()
        if not text:
            return ""
        if text.startswith("proc "):
            # MotorScope 连接时会下发 proc ms_read {...}，只需应答空串
            return ""
        if text.startswith("ms_read"):
            start = text.find("{")
            end = text.rfind("}")
            if start < 0 or end <= start:
                return ""
            return self._read_regions(text[start + 1:end])
        match = _READ_MEMORY_RE.match(text)
        if match:
            addr = int(match.group(1), 16)
            count = int(match.group(3))
            return " ".join(str(self.word_at(addr + i * 4)) for i in range(count))
        match = _WRITE_RE.match(text)
        if match:
            width = {"mwb": 1, "mwh": 2, "mww": 4}[match.group(1).lower()]
            addr = int(match.group(2), 16)
            try:
                value = int(match.group(3), 0)
            except ValueError:
                return ""
            if self.writer is not None:
                try:
                    self.writer(addr, width, value)
                except Exception as exc:  # 写失败不能让 Tcl 服务崩
                    print(f"[CH906A] TCL 写入异常: {exc}", file=sys.stderr, flush=True)
            return ""
        head = text.split(None, 1)[0].lower()
        if head == "version":
            return "CH906A-TCL-Bridge 2.0"
        if head in ("halt", "resume"):
            return ""
        # 未知命令按 OpenOCD 风格返回空串
        return ""

    # -- 服务 -------------------------------------------------------------
    def start(self) -> int:
        bridge = self

        class Handler(socketserver.BaseRequestHandler):
            def setup(self) -> None:
                super().setup()
                with bridge._lock:
                    bridge.clients += 1

            def finish(self) -> None:
                with bridge._lock:
                    bridge.clients = max(0, bridge.clients - 1)
                super().finish()

            def handle(self) -> None:
                buf = b""
                while True:
                    try:
                        chunk = self.request.recv(65536)
                    except OSError:
                        return
                    if not chunk:
                        return
                    buf += chunk
                    while DELIM in buf:
                        raw, _, buf = buf.partition(DELIM)
                        response = bridge.dispatch(raw.decode("utf-8", "replace"))
                        try:
                            self.request.sendall(
                                response.encode("utf-8", "replace") + DELIM
                            )
                        except OSError:
                            return

        class Server(socketserver.ThreadingTCPServer):
            # 先探测活动监听，避免 Windows SO_REUSEADDR 双监听；
            # 允许复用则是为了 TIME_WAIT 后能快速重启。
            allow_reuse_address = True
            daemon_threads = True

        ensure_port_available(self.host, self.port)
        server = Server((self.host, self.port), Handler)
        server.bridge = self  # type: ignore[attr-defined]
        self._server = server
        self._stopped = False
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="ch906a-tcl-bridge",
            daemon=True,
        )
        self._thread.start()
        return int(server.server_address[1])

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def __enter__(self) -> "TclBridge":
        self.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.stop()


class RegisterWriter:
    """把 TCL 寄存器写请求翻译成 CH906A 命令。"""

    def __init__(self, client, bridge: TclBridge, lock, logger=None) -> None:
        self.client = client
        self.bridge = bridge
        self._lock = lock
        self._logger = logger or (lambda msg: print(msg, file=sys.stderr, flush=True))

    def sync(self) -> None:
        """把设备当前设定/输出状态同步到寄存器快照。"""
        try:
            with self._lock:
                vset = self.client.get_voltage()
                iset = self.client.get_current()
                resistance = self.client.get_resistance()
                range_mode = int(self.client.get_range())
                output = self.client.get_output()
                sense = self.client.get_sense()
            self.bridge.update_state(
                vset=vset, iset=iset, resistance=resistance,
                range_mode=range_mode, output=output, sense=sense,
            )
        except (ProtocolError, TransportError, ResponseTimeout, OSError) as exc:
            self._logger(f"[CH906A] 初始化寄存器状态失败: {exc}")

    def __call__(self, addr: int, size: int, value: int) -> None:
        addr = int(addr)
        aligned = addr & ~0x3
        if size != 4:
            # 1/2 字节写：读回整字并合并，再按 32 位处理
            current = self.bridge.word_at(aligned)
            shift = (addr & 0x3) * 8
            mask = (1 << (size * 8)) - 1
            value = (current & ~(mask << shift)) | ((int(value) & mask) << shift)
        self._write_word(aligned, int(value) & 0xFFFFFFFF)

    def _write_word(self, addr: int, value: int) -> None:
        try:
            if addr == VSET_ADDR:
                target = _s32(value) / 1000.0
                with self._lock:
                    actual = self.client.set_voltage(target)
                    if actual is None:
                        actual = self.client.get_voltage()
                self.bridge.update_state(vset=float(actual))
            elif addr == ISET_ADDR:
                target = _s32(value) / 1000.0
                with self._lock:
                    actual = self.client.set_current(target)
                    if actual is None:
                        actual = self.client.get_current()
                self.bridge.update_state(iset=float(actual))
            elif addr == RES_ADDR:
                target = (value & 0xFFFFFFFF) / 1000.0
                with self._lock:
                    actual = self.client.set_resistance(target)
                    if actual is None:
                        actual = self.client.get_resistance()
                self.bridge.update_state(resistance=float(actual))
            elif addr == CTRL_ADDR:
                want_output = bool(value & 1)
                want_range = (value >> 1) & 3
                want_sense = bool((value >> 3) & 1)
                if want_sense:
                    # 安全策略：不允许通过 TCL 打开远端测量
                    with self._lock:
                        self.client.set_sense(False)
                    self.bridge.update_state(sense=False)
                    self._logger("[CH906A] 拒绝通过 TCL 打开 SENSE，已保持关闭")
                    return
                with self._lock:
                    # CTRL 写任何位都先确保 SENSE 关闭，避免外部遗留状态
                    self.client.set_sense(False)
                    if want_output:
                        if want_range in (0, 1, 2):
                            self.client.set_range(want_range)
                        self.client.set_output(True)
                    else:
                        self.client.set_output(False)
                        if want_range in (0, 1, 2):
                            self.client.set_range(want_range)
                    actual_output = self.client.get_output()
                    actual_range = int(self.client.get_range())
                    actual_sense = self.client.get_sense()
                self.bridge.update_state(
                    output=actual_output, range_mode=actual_range,
                    sense=bool(actual_sense),
                )
            else:
                # VMEAS/IMEAS/STATUS/SAMPLE/POWER/ID 等只读寄存器
                return
        except (ProtocolError, TransportError, ResponseTimeout, OSError) as exc:
            self._logger(
                f"[CH906A] 寄存器写 0x{addr:08x}=0x{value:08x} 失败: {exc}"
            )


class SamplerThread(threading.Thread):
    """后台按固定频率读 CH906A，并更新桥的懒快照。"""

    def __init__(self, client, bridge: TclBridge, rate: float = 20.0,
                 logger=None, lock=None) -> None:
        super().__init__(name="ch906a-sampler", daemon=True)
        self.client = client
        self.bridge = bridge
        self._client_lock = lock
        self.rate = max(0.5, min(100.0, float(rate)))
        self.interval = 1.0 / self.rate
        self.bridge.stale_after = max(0.5, 3.0 * self.interval)
        self._stop_event = threading.Event()
        self._logger = logger or (lambda msg: print(msg, file=sys.stderr, flush=True))
        self.failures = 0
        self._last_log = 0.0
        self._last_reconnect = 0.0

    def run(self) -> None:
        next_t = time.monotonic()
        while not self._stop_event.is_set():
            try:
                if self._client_lock is not None:
                    with self._client_lock:
                        measurement = self.client.measure()
                else:
                    measurement = self.client.measure()
                self.bridge.update(measurement.voltage, measurement.current)
                self.failures = 0
            except (ProtocolError, TransportError, ResponseTimeout, OSError) as exc:
                self.failures += 1
                self.bridge.mark_error(str(exc))
                now = time.monotonic()
                if now - self._last_log >= 5.0:
                    self._last_log = now
                    self._logger(
                        f"[CH906A] 采样失败 {self.failures} 次: {exc}"
                    )
                # 串口句柄失效（USB 重枚举/被其它程序抢占）时自动重连
                if (isinstance(exc, (TransportError, OSError))
                        and now - self._last_reconnect >= 2.0
                        and hasattr(self.client, "reconnect")):
                    self._last_reconnect = now
                    try:
                        if self._client_lock is not None:
                            with self._client_lock:
                                self.client.reconnect()
                        else:
                            self.client.reconnect()
                        self.failures = 0
                        self._logger("[CH906A] 串口已重新打开，恢复采样")
                    except Exception as reconnect_exc:
                        if now - self._last_log >= 5.0:
                            self._last_log = now
                            self._logger(f"[CH906A] 串口重连失败: {reconnect_exc}")
            next_t += self.interval
            delay = next_t - time.monotonic()
            if delay > 0:
                self._stop_event.wait(delay)
            else:
                # 落后太多就重新对齐，避免积压后突发
                next_t = time.monotonic()

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=2.0)


class MotorScopeError(RuntimeError):
    """MotorScope HTTP API 调用失败。"""


class MotorScopeClient:
    """MotorScope HTTP API 的最小客户端。"""

    def __init__(self, base_url: str, timeout: float = 3.0) -> None:
        url = str(base_url or "").strip()
        if url and "://" not in url:
            url = "http://" + url
        self.base = url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: Optional[dict] = None) -> Any:
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise MotorScopeError(
                f"{method} {path} 返回 HTTP {exc.code}: {detail}"
            ) from exc
        except OSError as exc:
            raise MotorScopeError(f"无法连接 MotorScope {self.base}: {exc}") from exc
        try:
            return json.loads(body)
        except ValueError:
            return {"raw": body}

    def get(self, path: str) -> Any:
        return self._request("GET", path)

    def post(self, path: str, payload: Optional[dict] = None) -> Any:
        return self._request("POST", path, payload or {})

    def delete(self, path: str) -> Any:
        return self._request("DELETE", path)

    # -- 信号定义 ---------------------------------------------------------
    @staticmethod
    def signal_defs(source_id: str = "", *, include_source: bool = True) -> List[dict]:
        items = [
            {
                "id": "voltage",
                "name": "CH906A 电压",
                "addr": VOLTAGE_ADDR,
                "size": 4,
                "signed": True,
                "scale": SCALE,
                "offset": 0.0,
                "unit": "V",
                "axis": "left",
            },
            {
                "id": "current",
                "name": "CH906A 电流",
                "addr": CURRENT_ADDR,
                "size": 4,
                "signed": True,
                "scale": SCALE,
                "offset": 0.0,
                "unit": "A",
                "axis": "right",
            },
        ]
        if include_source and source_id:
            for item in items:
                item["source"] = source_id
                item["key"] = f"{source_id}::{item['id']}"
        return items

    @staticmethod
    def profile_signal_defs(source_id: str = "") -> List[dict]:
        """与 profiles/CH906A/signals.json 对齐的 14 个变量。"""
        def item(name, addr, *, scale=1.0, unit="", axis="left",
                 bit=None, signed=True):
            return {
                "id": name, "name": name, "addr": addr, "size": 4,
                "signed": signed, "bit": bit, "scale": scale,
                "offset": 0.0, "unit": unit, "axis": axis, "visible": True,
            }
        defs = [
            item("CH906A.voltage", VMEAS_ADDR, scale=1e-6, unit="V", axis="left"),
            item("CH906A.current", IMEAS_ADDR, scale=1e-6, unit="A", axis="right"),
            item("CH906A.vset", VSET_ADDR, scale=1e-3, unit="V", axis="left"),
            item("CH906A.iset", ISET_ADDR, scale=1e-3, unit="A", axis="right"),
            item("CH906A.output", CTRL_ADDR, bit=[0, 1], signed=False),
            item("CH906A.range", CTRL_ADDR, bit=[1, 2], signed=False),
            item("CH906A.sense", CTRL_ADDR, bit=[3, 1], signed=False),
            item("CH906A.resistance", RES_ADDR, scale=1e-3, unit="Ω", signed=False),
            item("CH906A.output_state", STATUS_ADDR, bit=[0, 1], signed=False),
            item("CH906A.sense_state", STATUS_ADDR, bit=[1, 1], signed=False),
            item("CH906A.valid", STATUS_ADDR, bit=[2, 1], signed=False),
            item("CH906A.sample_count", SAMPLE_ADDR, signed=False),
            item("CH906A.power", POWER_ADDR, scale=1e-6, unit="W", axis="right"),
            item("CH906A.device_id", ID_ADDR, signed=False),
        ]
        if source_id:
            for entry in defs:
                entry["source"] = source_id
                entry["key"] = f"{source_id}::{entry['id']}"
        return defs

    def _apply_profile_config(self, source_id: str, rate: float) -> None:
        """修正已有信号的 scale/unit/地址，并补默认列。"""
        config = self.get("/api/config")
        defs = {d["id"]: d for d in self.profile_signal_defs(source_id)}
        defaults = ["CH906A.voltage", "CH906A.current", "CH906A.vset",
                    "CH906A.iset", "CH906A.output_state", "CH906A.power"]
        prefix = source_id + "::"
        signals = []
        present = set()
        for raw in config.get("signals") or []:
            key = str(raw.get("key") or "")
            if key.startswith(prefix):
                local = str(raw.get("id") or "")
                base = defs.get(local)
                if base is not None:
                    merged = dict(base)
                    for keep in ("color", "visible", "step"):
                        if keep in raw and raw.get(keep) not in (None, ""):
                            merged[keep] = raw[keep]
                    signals.append(merged)
                    present.add(local)
                else:
                    signals.append(raw)
                    present.add(local)
            else:
                signals.append(raw)
        for name in defaults:
            if name not in present:
                signals.append(defs[name])
                present.add(name)

        sources = []
        found = False
        for raw in config.get("sources") or []:
            sid = str(raw.get("id") or "")
            if not sid:
                continue
            sources.append({"id": sid, "rate": float(raw.get("rate") or rate)})
            if sid == source_id:
                sources[-1]["rate"] = rate
                found = True
        if not found:
            sources.append({"id": source_id, "rate": rate})
        fusion = max(rate, float(config.get("fusion_rate") or rate))
        self.post("/api/config", {
            "fusion_rate": min(300.0, fusion),
            "sources": sources,
            "signals": signals,
        })

    def _profile_config_ok(self, source_id: str) -> bool:
        try:
            config = self.get("/api/config")
        except MotorScopeError:
            return False
        found = {
            str(item.get("id") or ""): item
            for item in config.get("signals") or []
            if str(item.get("source") or "") == source_id
        }
        expected = {
            "CH906A.voltage": (1e-6, "V"),
            "CH906A.current": (1e-6, "A"),
            "CH906A.vset": (1e-3, "V"),
            "CH906A.iset": (1e-3, "A"),
        }
        for name, (scale, unit) in expected.items():
            item = found.get(name)
            if item is None:
                return False
            try:
                if abs(float(item.get("scale") or 1) - scale) > 1e-12:
                    return False
            except (TypeError, ValueError):
                return False
            if str(item.get("unit") or "") != unit:
                return False
        return True

    def _find_source(self, sources: List[dict], label: str, port: int) -> Optional[dict]:
        # 同名源优先复用；即使它现在是 openocd，后面也会用 mode=attach 连成 TCL 源
        for source in sources:
            if str(source.get("label") or "") == label:
                return source
        return None

    def _apply_config(self, source_id: str, rate: float) -> None:
        config = self.get("/api/config")
        new_defs = self.signal_defs(source_id)
        new_keys = {item["key"] for item in new_defs}
        signals = [
            item for item in (config.get("signals") or [])
            if item.get("key") not in new_keys
        ]
        signals.extend(new_defs)

        sources = []
        found = False
        for item in config.get("sources") or []:
            sid = str(item.get("id") or "")
            if not sid:
                continue
            sources.append({"id": sid, "rate": float(item.get("rate") or rate)})
            if sid == source_id:
                found = True
                sources[-1]["rate"] = rate
        if not found:
            sources.append({"id": source_id, "rate": rate})
        fusion = max(rate, float(config.get("fusion_rate") or rate))
        self.post("/api/config", {
            "fusion_rate": min(300.0, fusion),
            "sources": sources,
            "signals": signals,
        })

    def _profile_available(self, profile_id: str) -> bool:
        try:
            data = self.get("/api/profiles")
        except MotorScopeError:
            return False
        for item in data.get("items") or []:
            if (str(item.get("id") or "") == profile_id
                    and item.get("available", False)):
                return True
        return False

    def ensure_ch906a_source(
        self,
        *,
        tcl_host: str = "127.0.0.1",
        tcl_port: int = 6767,
        label: str = "CH906A",
        rate: float = 20.0,
        profile: str = "CH906A",
        configure_signals: bool = True,
    ) -> dict:
        """创建/复用 attach 源；优先使用 MotorScope 的 CH906A 型号。"""
        payload = self.get("/api/sources")
        sources = payload.get("sources") or []
        source = self._find_source(sources, label, tcl_port)
        connect_host = tcl_host
        if connect_host in ("0.0.0.0", "::", ""):
            connect_host = "127.0.0.1"
        use_profile = self._profile_available(profile)
        result = {"profile": profile if use_profile else ""}

        if source is None:
            request = {
                "label": label,
                "kind": "attach",
                "rate": rate,
                "connection": {"host": connect_host, "port": tcl_port},
            }
            if use_profile:
                request["profile"] = profile
            else:
                request["signals"] = self.signal_defs(include_source=False)
            created = self.post("/api/sources", request)
            source = created.get("source") or {}
        source_id = str(source.get("id") or "")
        if not source_id:
            raise MotorScopeError("MotorScope 未返回输入源 ID")

        if use_profile and str(source.get("profile") or "") != profile:
            # 旧的自定义信号源：切到 CH906A 型号，拿到默认寄存器组
            try:
                self.post(f"/api/sources/{source_id}/profile",
                          {"profile": profile})
            except MotorScopeError:
                use_profile = False
                result["profile"] = ""

        # 复用旧源时同步连接参数/速率
        self.post(f"/api/sources/{source_id}", {
            "rate": rate,
            "connection": {"host": connect_host, "port": tcl_port},
        })
        self.post(f"/api/sources/{source_id}/connect", {
            "mode": "attach",
            "host": connect_host,
            "port": tcl_port,
        })
        if use_profile:
            # 修正已有信号的 scale/unit/addr，并补齐默认列；
            # 源刚转换时页面可能回写旧配置，校验后重试一次
            self._apply_profile_config(source_id, rate)
            if not self._profile_config_ok(source_id):
                time.sleep(0.3)
                self._apply_profile_config(source_id, rate)
        elif configure_signals:
            self._apply_config(source_id, rate)
        return {"id": source_id, "label": label, "host": connect_host,
                "port": tcl_port, "rate": rate,
                "profile": profile if use_profile else ""}

    def disconnect(self, source_id: str) -> None:
        try:
            self.post(f"/api/sources/{urllib.parse.quote(source_id)}/disconnect", {})
        except MotorScopeError:
            pass


def detect_motorscope(
    candidates: tuple[str, ...] = ("http://127.0.0.1:8765", "http://127.0.0.1:8899"),
    timeout: float = 0.8,
) -> str:
    """尝试常见端口，返回第一个可用的 MotorScope API 地址。"""
    for url in candidates:
        try:
            MotorScopeClient(url, timeout=timeout).get("/api/status")
            return url
        except MotorScopeError:
            continue
    return ""
