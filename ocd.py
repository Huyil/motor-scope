#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenOCD TCL-RPC 客户端 + 进程管理 (MotorScope 的采样后端).

要点:
  * TCL RPC: 连 tcl_port, 每条命令以 0x1a 结束, 返回也以 0x1a 结束.
  * 采样用 Tcl 的 read_memory 原语, 一次命令读多个区域, 不做 halt.
  * 一次 OpenOCD 进程 + 一条长连接; 每次采样只是一次 TCP 往返.

为什么不用 gdb / telnet:
  * gdb 连上会 halt 内核, 电机测试要活体读;
  * telnet 会回显/带提示符, 机器接口用 tcl_port 更干净.
"""
from __future__ import annotations

import os
import re
import socket
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, Iterable, List, Optional, Sequence, Tuple

DELIM = b"\x1a"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _socket_gone(exc: OSError) -> bool:
    """关闭/断开时对已关闭 socket 的操作：Windows 10038、Linux EBADF 等。"""
    code = getattr(exc, "winerror", None)
    if code is None:
        code = getattr(exc, "errno", None)
    if code in (9, 32, 10038, 10053, 10054, 10057, 104, 107):
        return True
    text = str(exc).lower()
    return ("10038" in text or "not a socket" in text
            or "非套接字" in text or "bad file descriptor" in text)


def _socket_timed_out(exc: OSError) -> bool:
    return (isinstance(exc, TimeoutError) or getattr(exc, "winerror", None) == 10060
            or exc.errno in (110, 10060))


class OcdError(RuntimeError):
    pass


class OcdTransportError(OcdError):
    """TCL 连接已失效，需要重建；不能继续复用该 socket。"""


class OcdTimeoutError(OcdTransportError):
    """TCL 命令超时；迟到的回复不能当成下一条命令的回复。"""


class OcdReadIntegrityError(OcdError):
    """OpenOCD 返回的批读结果不可信，不能发布为有效样本。"""


class TclClient:
    """OpenOCD tcl_port 的同步客户端。外部 TCL 源默认使用原有协议。"""

    def __init__(self, host: str = "127.0.0.1", port: int = 6666,
                 timeout: float = 4.0, *, checked_reads: bool = False):
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self.checked_reads = checked_reads
        # 外部 TCL 桥可能只实现 read_memory 原语（自定义调试器约定），
        # 连上后探测一次；失败时改用直接下发 read_memory。
        self.use_ms_read = True
        self.check_error = ""
        self._sock: Optional[socket.socket] = None
        self._buf = b""
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()

    @property
    def connected(self) -> bool:
        with self._state_lock:
            return self._sock is not None

    def connect(self) -> None:
        self.close()
        sock = None
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            sock.settimeout(self.timeout)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            if sock is not None:
                self._close_socket(sock)
            cls = OcdTimeoutError if _socket_timed_out(exc) else OcdTransportError
            raise cls("连接 TCL %s:%d 失败: %s" % (self.host, self.port, exc)) from exc
        with self._state_lock:
            old, self._sock = self._sock, sock
            self._buf = b""
        if old is not None:
            self._close_socket(old)

    @staticmethod
    def _close_socket(sock: socket.socket) -> None:
        try:
            sock.close()
        except OSError:
            pass

    def _invalidate(self, expected: Optional[socket.socket] = None) -> None:
        with self._state_lock:
            if expected is not None and self._sock is not expected:
                return  # 旧命令的失败不能关闭已经替换的新 socket。
            sock, self._sock = self._sock, None
            self._buf = b""
        if sock is not None:
            self._close_socket(sock)

    def close(self) -> None:
        self._invalidate()

    @staticmethod
    def _recv_until(sock: socket.socket, buf: bytes, marker: bytes,
                    deadline: float) -> Tuple[bytes, bytes]:
        while marker not in buf:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise TimeoutError("TCL response deadline exceeded")
            sock.settimeout(remain)
            chunk = sock.recv(65536)
            if not chunk:
                raise OcdTransportError("OpenOCD TCL 连接被关闭")
            buf += chunk
        data, _, rest = buf.partition(marker)
        return data, rest

    def command(self, text: str, timeout: Optional[float] = None) -> str:
        with self._lock:
            with self._state_lock:
                sock, buf = self._sock, self._buf
            if sock is None:
                raise OcdTransportError("OpenOCD TCL 已断开")
            limit = self.timeout if timeout is None else float(timeout)
            deadline = time.monotonic() + limit
            try:
                if limit <= 0:
                    raise TimeoutError("TCL command deadline exceeded")
                sock.settimeout(limit)
                sock.sendall(text.encode("utf-8") + DELIM)
                data, rest = self._recv_until(sock, buf, DELIM, deadline)
            except OcdTransportError:
                self._invalidate(sock)
                raise
            except OSError as exc:
                self._invalidate(sock)
                if _socket_timed_out(exc):
                    raise OcdTimeoutError("TCL 通信失败: 响应超时 (%.2fs)" % limit) from exc
                if _socket_gone(exc):
                    raise OcdTransportError("OpenOCD TCL 已断开") from exc
                raise OcdTransportError("TCL 通信失败: %s" % exc) from exc
            with self._state_lock:
                if sock is not self._sock:
                    raise OcdTransportError("OpenOCD TCL 已断开")
                self._buf = rest
            return data.decode("utf-8", "replace")

    def install_halt_reader(self) -> None:
        """RISC-V: 内存读必须先 halt；一条 Tcl 命令内完成 halt→读→resume。"""
        proc = (
            "proc ms_read_halt {regions} {\n"
            "  catch {halt}\n"
            "  set code [catch {\n"
            "    set out {}\n"
            "    foreach r $regions {\n"
            "      set out [concat $out [read_memory [lindex $r 0] 32 [lindex $r 1]]]\n"
            "    }\n"
            "  } result]\n"
            "  catch {resume}\n"
            "  if {$code} { error $result }\n"
            "  return $out\n"
            "}"
        )
        self.command(proc)

    def read_regions_halt(self, regions: Sequence[Tuple[int, int]]) -> List[int]:
        if not regions:
            return []
        spec = " ".join("{0x%08x %d}" % (int(a), int(n)) for a, n in regions)
        return self._read_memory("ms_read_halt", spec, sum(int(n) for _, n in regions))

    def resume(self) -> None:
        self.command("resume")

    # ---- 采样相关 -------------------------------------------------
    def install_reader(self) -> None:
        """安装批量读内存的 Tcl 过程 (幂等)."""
        proc = (
            "proc ms_read {regions} {\n"
            "  set out {}\n"
            "  foreach r $regions {\n"
            "    set out [concat $out [read_memory [lindex $r 0] 32 [lindex $r 1]]]\n"
            "  }\n"
            "  return $out\n"
            "}"
        )
        self.command(proc)
        if not self.checked_reads:
            return
        # `capture` 同步挂 OpenOCD 的日志回调：有输出时它返回日志而**不是**
        # Tcl 结果，所以结果和状态先存进局部变量，再用“帧 + 状态”返回。
        try:
            ack = self.command(
                "proc ms_read_checked {reader regions} {\n"
                "  set logs [capture {set rc [catch {$reader $regions} result]; list}]\n"
                # 适配器层的任何报错都说明这批字不可信，不只是 transfer count：
                # 现场还见过 \"CMSIS-DAP command mismatch. Expected 0x5 received 0x0\"
                # （它同样会把错位数据当结果返回）。
                "  set low [string tolower $logs]\n"
                "  if {[string match {*cmsis-dap*} $low] && (\n"
                "      [string match {*mismatch*} $low] || [string match {*error*} $low]\n"
                "      || [string match {*fail*} $low])} {\n"
                "    return \"MS_READ_MISMATCH\\n$logs\"\n"
                "  }\n"
                "  if {$rc != 0} { return \"MS_READ_ERROR\\n$result\\n$logs\" }\n"
                "  return \"MS_READ_OK\\n$result\"\n"
                "}; if {[string trim [capture {echo motorscope-capture-ready; list}]] "
                "ne \"motorscope-capture-ready\"} {error {OpenOCD capture callback unavailable}}; "
                "ms_read_checked list {}"
            )
            if ack != "MS_READ_OK\n{}":
                raise OcdReadIntegrityError("OpenOCD 批读校验初始化失败: %r" % ack[:200])
        except OcdReadIntegrityError as exc:
            # 老构建没有 capture/回调：退回原来的未校验读取并把原因记在 client 上
            # 留给日志。不能因为“加不上保险”就拒绝连接——那会让本来能用的
            # 第三方 OpenOCD 装机直接不可用。
            self.checked_reads = False
            self.check_error = str(exc)

    def _read_memory(self, reader: str, spec: str, expect: int) -> List[int]:
        if not self.checked_reads:
            return _parse_int_list(self.command("%s {%s}" % (reader, spec)), expect=expect)
        resp = self.command("ms_read_checked %s {%s}" % (reader, spec))
        tag, sep, payload = resp.partition("\n")
        if tag == "MS_READ_MISMATCH" and sep:
            # 取第一条 CMSIS-DAP 相关日志原文（transfer count / command
            # mismatch / 其它适配器错误），错误里要能看出真实原因
            detail = next((line.strip() for line in payload.splitlines()
                           if "cmsis-dap" in line.lower()), "")
            raise OcdReadIntegrityError(detail or "CMSIS-DAP 适配器报错（批读不可信）")
        if tag == "MS_READ_ERROR" and sep:
            detail = payload.strip()
            low = detail.lower()
            # “断连/适配器错”这类失败必须按可恢复错误报上去：否则采样线程只
            # 记一条红字、不重建会话，就会出现“显示错误但永远不自动重连”。
            if any(k in low for k in ("cmsis-dap", "failed to read memory",
                                      "jtag", "swd", "connection", "no ack")):
                raise OcdReadIntegrityError("适配器读取失败: %s" % detail[:200])
            raise OcdError("read_memory 失败: %s" % detail[:200])
        if tag != "MS_READ_OK" or not sep:
            raise OcdReadIntegrityError("OpenOCD 返回未校验的批读数据: %r" % resp[:200])
        try:
            return _parse_int_list(payload, expect=expect)
        except OcdError as exc:
            raise OcdReadIntegrityError(str(exc)) from exc

    def read_memory_words(self, addr: int, count: int) -> List[int]:
        """直接下发 read_memory；供只认这条原语的桥使用。"""
        resp = self.command("read_memory 0x%08x 32 %d" % (int(addr), int(count)))
        return _parse_int_list(resp, expect=int(count))

    def read_words(self, addr: int, count: int) -> List[int]:
        if not self.use_ms_read:
            return self.read_memory_words(addr, count)
        return self._read_memory("ms_read", "{0x%08x %d}" % (int(addr), int(count)), int(count))

    def read_regions(self, regions: Sequence[Tuple[int, int]]) -> List[int]:
        """regions: [(word_aligned_addr, word_count), ...] -> 拼接后的 32bit 字列表."""
        if not regions:
            return []
        if not self.use_ms_read:
            out: List[int] = []
            for addr, words in regions:
                out.extend(self.read_memory_words(addr, words))
            return out
        spec = " ".join("{0x%08x %d}" % (int(a), int(n)) for a, n in regions)
        return self._read_memory("ms_read", spec, sum(int(n) for _, n in regions))

    def write_mem(self, addr: int, size: int, value: int) -> None:
        """写 1/2/4 字节. 调用方保证地址/值合法; 这是唯一会改目标内存的入口."""
        cmd = {1: "mwb", 2: "mwh", 4: "mww"}.get(int(size))
        if cmd is None:
            raise OcdError("不支持写入宽度: %s" % size)
        mask = (1 << (int(size) * 8)) - 1
        self.command("%s 0x%08x 0x%x" % (cmd, int(addr), int(value) & mask))


def _parse_int_list(text: str, expect: Optional[int] = None) -> List[int]:
    raw = text.strip()
    if raw.startswith("{") and raw.endswith("}"):
        raw = raw[1:-1].strip()
    out: List[int] = []
    for tok in raw.split():
        tok = tok.strip().strip(",")
        if not tok:
            continue
        try:
            out.append(int(tok, 0))
        except ValueError:
            raise OcdError("无法解析 read_memory 返回值: %r" % text[:200])
    if expect is not None and len(out) != expect:
        raise OcdError("read_memory 返回 %d 个字, 期望 %d 个: %r"
                       % (len(out), expect, text[:200]))
    return out


@dataclass
class OcdPaths:
    exe: str
    scripts: str
    iface: str
    target: str


def _exists(path: str) -> bool:
    return bool(path) and os.path.isfile(path)


def _candidate_roots(project_dir: str, override: Optional[str],
                     subdirs: Sequence[str]) -> List[str]:
    """候选 OpenOCD 根目录，按优先级：

      1. 用户在信号源面板填的「OpenOCD 根目录」/ --openocd（override）
      2. 工程内 tools/<subdir>/
      3. 工程上级目录的 tools/<subdir>/（源码放在子目录时用）
      4. 本文件同级的 tools/<subdir>/（ocd.py 与工程根目录同级时）

    只在这些位置找，不再扫描任何写死的绝对路径；找不到就明确报错，
    由用户自行指定位置或把发行版放到 tools/ 下。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    project_dir = os.path.abspath(project_dir or here)
    bases = [project_dir, os.path.dirname(project_dir), here]
    roots: List[str] = []
    if override:
        roots.append(str(override))
    for base in bases:
        for sub in subdirs:
            roots.append(os.path.join(base, "tools", sub))
    out: List[str] = []
    seen = set()
    for root in roots:
        root = os.path.abspath(os.path.expanduser(root))
        if root in seen:
            continue
        seen.add(root)
        out.append(root)
    return out


def _openocd_exe(root: str) -> str:
    """bin/ 下的可执行文件：两种命名都认，不依赖 os.name。
    这样同一份 tools/openocd/ 在 Windows 与 Linux/WSL 下都能被找到
    （Windows 版是 openocd.exe，Linux 版是 openocd）。"""
    for name in ("openocd.exe", "openocd"):
        exe = os.path.join(root, "bin", name)
        if _exists(exe):
            return exe
    return os.path.join(root, "bin", "openocd.exe" if os.name == "nt" else "openocd")


def find_openocd(project_dir: str, override: Optional[str] = None) -> Optional[OcdPaths]:
    """找 ARM/Cortex-M 用的标准 OpenOCD 0.12（exe + interface/target cfg + scripts）。"""
    for root in _candidate_roots(project_dir, override, ("openocd",)):
        exe = _openocd_exe(root)
        scripts = os.path.join(root, "share", "openocd", "scripts")
        iface = os.path.join(scripts, "interface", "cmsis-dap-v1.cfg")
        if not _exists(iface):
            iface = os.path.join(scripts, "interface", "cmsis-dap.cfg")
        target = os.path.join(scripts, "target", "cw32l01x-flm.cfg")
        if _exists(exe) and _exists(iface) and _exists(target):
            return OcdPaths(exe=exe, scripts=scripts, iface=iface, target=target)
    return None


def _wch_cfg(project_dir: str, root: str) -> str:
    """RISC-V 的 wch-riscv 配置，按优先级：
      1. 二进制发行包自带 bin/wch-riscv.cfg（或 scripts/ 下）
      2. cfg submodule: tools/openocd-cfg/target/ch32-riscv.cfg
      3. 源码 submodule: tools/riscv-openocd-wch/tcl/target/ 下同名文件
    这样用户 clone 主仓后即使二进制包里没带 cfg，也能从 submodule 取到。"""
    for p in (os.path.join(root, "bin", "wch-riscv.cfg"),
              os.path.join(root, "scripts", "wch-riscv.cfg"),
              os.path.join(root, "bin", "ch32-riscv.cfg")):
        if _exists(p):
            return p
    here = os.path.dirname(os.path.abspath(__file__))
    project_dir = os.path.abspath(project_dir or here)
    for base in (project_dir, os.path.dirname(project_dir), here):
        for rel in ("tools/openocd-cfg/target/ch32-riscv.cfg",
                    "tools/riscv-openocd-wch/tcl/target/ch32-riscv.cfg",
                    "tools/riscv-openocd-wch/tcl/target/wch-riscv.cfg"):
            p = os.path.join(base, rel)
            if _exists(p):
                return p
    return ""


def find_wch_openocd(project_dir: str, override: Optional[str] = None) -> Optional[OcdPaths]:
    """找 WCH/MounRiver 的 RISC-V OpenOCD (wlinke + wch_riscv)。
    二进制发行包放到 tools/openocd-wch-fast/ 下即可被找到；cfg 可来自
    tools/openocd-cfg submodule（clone 即用）。"""
    subdirs = ("openocd-wch-fast", "openocd-wch")
    for root in _candidate_roots(project_dir, override, subdirs):
        exe = _openocd_exe(root)
        if not _exists(exe):
            continue
        scripts = os.path.join(root, "share", "openocd", "scripts")
        cfg = _wch_cfg(project_dir, root)
        if cfg:
            return OcdPaths(exe=exe, scripts=scripts, iface=cfg, target="")
    return None


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


class OcdProcess:
    """启动/持有/关闭一个 openocd 进程, 并保持 TCL 连接."""

    def __init__(self, paths: OcdPaths, port: int = 0, verbose: bool = False,
                 serial: str = ""):
        self.paths = paths
        self.port = int(port or free_port())
        self.verbose = verbose
        # 指定用哪一个同款调试器（CMSIS-DAP 的 adapter serial）。
        # 空串 = 不指定，由 OpenOCD 自动选第一个。
        self.serial = str(serial or "").strip()
        self.proc: Optional[subprocess.Popen] = None
        self.client: Optional[TclClient] = None
        self.log: Deque[str] = deque(maxlen=400)
        self._reader: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._job = _WindowsJob()

    # ---- 日志 -----------------------------------------------------
    # OpenOCD 会把每条 Tcl 命令的返回值也打进自己的日志：采样期间就是
    # MS_READ_OK / 一串 0x 字，每秒几百行，会把真正的诊断冲掉。
    _ECHO_TAGS = ("MS_READ_OK", "MS_READ_MISMATCH", "MS_READ_ERROR")
    _ECHO_WORDS = re.compile(r"^(?:0x[0-9a-fA-F]+)(?:\s+0x[0-9a-fA-F]+)*$")

    def _append_log(self, line: str) -> None:
        line = line.rstrip("\r\n")
        if not line:
            return
        if line.startswith(self._ECHO_TAGS) or self._ECHO_WORDS.match(line):
            self._echo_dropped = getattr(self, "_echo_dropped", 0) + 1
            return
        # LKS/长块读时 openocd 会把整块数据回显到 stdout, 截断避免日志爆内存
        if len(line) > 400:
            line = line[:400] + " …(%d chars)" % len(line)
        with self._lock:
            self.log.append(line)
        if self.verbose:
            print("[openocd] " + line, flush=True)

    def log_tail(self, n: int = 40) -> List[str]:
        with self._lock:
            return list(self.log)[-n:]

    # 适配器层面的致命错误（不是目标/接线问题）。命中后可立即换后端重试。
    _ADAPTER_FATAL = (
        "unable to find a matching cmsis-dap",
        "cmd_info failed",
        "could not claim interface",
    )

    def _adapter_fatal_line(self) -> str:
        for line in reversed(self.log_tail(40)):
            low = line.lower()
            if any(k in low for k in self._ADAPTER_FATAL):
                return line.strip()
        return ""

    # ---- 生命周期 -------------------------------------------------
    def start(self, timeout: float = 15.0, require_cpuid: bool = True) -> TclClient:
        if self.proc is not None:
            raise OcdError("OpenOCD 进程已在运行")
        cmd = [self.paths.exe, "-s", self.paths.scripts, "-f", self.paths.iface]
        if self.paths.target:
            cmd += ["-f", self.paths.target]
        # 多个同款 CMSIS-DAP 靠序列号区分：必须在 interface cfg 之后设置，
        # 否则 OpenOCD 已经打开默认设备了。见 share/openocd/scripts/interface/cmsis-dap.cfg
        if self.serial:
            cmd += ["-c", "adapter serial %s" % self.serial]
        cmd += [
            "-c", "tcl_port %d" % self.port,
            "-c", "telnet_port disabled",
            "-c", "gdb_port disabled",
        ]
        self._append_log("$ " + " ".join(_quote_arg(c) for c in cmd))
        try:
            self.proc = subprocess.Popen(
                cmd,
                cwd=os.path.dirname(self.paths.exe) or None,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW,
                bufsize=1,
            )
        except OSError as exc:
            raise OcdError("启动 OpenOCD 失败: %s" % exc)

        self._reader = threading.Thread(target=self._reader_loop, name="ocd-log", daemon=True)
        self._reader.start()
        self._job.assign(self.proc)

        deadline = time.monotonic() + timeout
        last_err = ""
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                # 等日志读取线程把最后几行（如 CMD_INFO failed）收完再拼错
                if self._reader is not None:
                    self._reader.join(timeout=0.2)
                fatal = self._adapter_fatal_line()
                head = ("CMSIS-DAP 适配器初始化失败: %s (code=%s)" % (fatal, self.proc.returncode)) if fatal else (
                    "OpenOCD 已退出 (code=%s)" % self.proc.returncode)
                raise OcdError("%s\n%s" % (head, "\n".join(self.log_tail(30))))
            # CMD_INFO/claim 失败时 OpenOCD 可能仍挂在 server loop 里不退出，
            # 干等 15s 超时没意义；识别到就立刻抛，交给上层换后端/序列号。
            fatal = self._adapter_fatal_line()
            if fatal:
                raise OcdError("CMSIS-DAP 适配器初始化失败: %s" % fatal)
            client = TclClient("127.0.0.1", self.port, timeout=2.0, checked_reads=True)
            try:
                client.connect()
                client.install_reader()
                if getattr(client, "check_error", ""):
                    self._append_log("WARN: 批读完整性校验不可用，本次会话按未校验读取: %s"
                                     % client.check_error)
                # 握手: TCL 通了就算成功；CPUID 读不到时按 RISC-V/运行态继续
                cpuid = None
                try:
                    cpuid = client.read_words(0xE000ED00, 1)[0]
                except (OcdTransportError, OcdReadIntegrityError):
                    raise
                except Exception as exc:
                    if require_cpuid:
                        raise OcdError("CPUID 读取失败: %s" % exc) from exc
                    self._append_log("INFO: CPUID 读取失败（RISC-V 可能在运行），继续: %s" % exc)
                if cpuid == 0:
                    self._append_log("INFO: 目标不是 Cortex-M (CPUID=0)，按 RISC-V / 其它架构继续")
                elif cpuid is not None and cpuid not in (0x410CC200, 0x410CC601):
                    self._append_log("WARN: CPUID=0x%08x (期望 M0=0x410CC200 / M0+=0x410CC601，"
                                     "可能不是 Cortex-M)" % cpuid)
                self.client = client
                self._append_log("TCL 已连接 127.0.0.1:%d, CPUID=%s" % (
                    self.port, "0x%08x" % cpuid if cpuid is not None else "?"))
                return client
            except (OcdError, OSError) as exc:
                client.close()
                last_err = str(exc)
                time.sleep(0.15)
        raise OcdError("连接 OpenOCD TCL 超时 (port %d): %s\n%s"
                       % (self.port, last_err, "\n".join(self.log_tail(30))))

    def _reader_loop(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                self._append_log(line)
        except Exception:
            pass

    def stop(self) -> None:
        guard = 2.0
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=guard)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        self._job.close()
        self._append_log("OpenOCD 已关闭")

    @property
    def pid(self) -> Optional[int]:
        return self.proc.pid if self.proc is not None else None

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


def _quote_arg(arg: str) -> str:
    if not arg or any(c.isspace() for c in arg) or '"' in arg:
        return '"%s"' % arg.replace('"', '\\"')
    return arg


class _WindowsJob:
    """把 openocd 子进程放进 Job Object; 服务器被强杀时子进程也一起死.

    之前实机踩过: 控制台/父进程被 taskkill, openocd 还占着 H7-TOOL,
    下一次连接就是 "CMSIS-DAP command mismatch"。KILL_ON_JOB_CLOSE 兜底。
    """

    def __init__(self):
        self.handle = None
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_ulonglong),
                    ("WriteOperationCount", ctypes.c_ulonglong),
                    ("OtherOperationCount", ctypes.c_ulonglong),
                    ("ReadTransferCount", ctypes.c_ulonglong),
                    ("WriteTransferCount", ctypes.c_ulonglong),
                    ("OtherTransferCount", ctypes.c_ulonglong),
                ]

            class BASIC(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class EXT(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", BASIC),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            h = k32.CreateJobObjectW(None, None)
            if not h:
                return
            info = EXT()
            info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):
                k32.CloseHandle(h)
                return
            self.handle = h
        except Exception:
            self.handle = None

    def assign(self, proc) -> None:
        if not self.handle:
            return
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.AssignProcessToJobObject(self.handle, wintypes.HANDLE(int(proc._handle)))
        except Exception:
            pass

    def close(self) -> None:
        if not self.handle:
            return
        try:
            import ctypes
            ctypes.WinDLL("kernel32").CloseHandle(self.handle)
        except Exception:
            pass
        self.handle = None


# ---- 采样区域规划 ---------------------------------------------------
@dataclass
class Region:
    addr: int      # word aligned
    words: int
    end: int       # byte end (exclusive)


def plan_regions(spans: Iterable[Tuple[int, int]], max_words: int = 64,
                 max_gap: int = 64, region_cost: Optional[float] = None,
                 word_cost: Optional[float] = None) -> List[Region]:
    """把 (addr, size) 合并成尽量少的 word 读区间.

    合并规则: 下一个地址距当前区间末尾 <= gap_limit 字节, 且总长不超过 max_words 字.

    只按 max_gap 合并会犯一个错: 两个 3 字节的信号隔着 2 KB 时, 合并省下一次
    调试器往返(固定开销), 却要多读 500 个字. 给 region_cost / word_cost
    (ms, 同一单位) 后按代价求盈亏平衡点:
        跨 gap 合并 = 多读 gap/4 字 -> 多花 gap/4*word_cost
        不合并     = 多一次往返      -> 多花 region_cost
    于是 gap_limit = min(max_gap, 4*region_cost/word_cost).
    """
    gap_limit = max(0, int(max_gap))
    if region_cost and word_cost and word_cost > 0:
        by_cost = int(round(float(region_cost) / float(word_cost))) * 4
        gap_limit = min(gap_limit, max(0, by_cost))
    items = sorted((int(a), max(1, int(s))) for a, s in spans)
    regions: List[Region] = []
    cur_addr = cur_end = 0
    for addr, size in items:
        start = addr & ~0x3
        end = (addr + size + 3) & ~0x3
        if regions and start - cur_end <= gap_limit and (end - cur_addr) <= max_words * 4:
            cur_end = max(cur_end, end)
            regions[-1].end = cur_end
            regions[-1].words = (cur_end - cur_addr) // 4
        else:
            cur_addr, cur_end = start, end
            regions.append(Region(cur_addr, (cur_end - cur_addr) // 4, cur_end))
    return regions


def plan_cost(regions: Sequence[Region], region_cost: Optional[float],
              word_cost: Optional[float]) -> Optional[float]:
    """按代价模型估算一轮读取的耗时 (ms); 没有模型时返回 None."""
    if region_cost is None or word_cost is None:
        return None
    return len(regions) * float(region_cost) + \
        sum(r.words for r in regions) * float(word_cost)


def decode_word(word: int, addr: int, region: Region, size: int) -> int:
    off = addr - region.addr
    shift = (off & 0x3) * 8
    if size >= 4:
        return word & 0xFFFFFFFF
    mask = (1 << (size * 8)) - 1
    return (word >> shift) & mask
