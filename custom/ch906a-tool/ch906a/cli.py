"""命令行界面。"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import threading
import time
from datetime import datetime
from typing import Optional

from . import __version__
from .client import CH906, DeviceMismatch, QueryFailed
from .config import load_safety_config
from .webpanel import WebPanel
from .motorscope import (
    MotorScopeClient,
    MotorScopeError,
    RegisterWriter,
    SamplerThread,
    TclBridge,
    detect_motorscope,
)
from .protocol import (
    RANGE_LABELS,
    RANGE_NAMES,
    CurrentRange,
    OutOfRangeError,
    ProtocolError,
    ResponseError,
)
from .simulator import SimulatedCH906
from .transport import (
    IncompleteResponse,
    ResponseTimeout,
    TransportError,
    autodetect_port,
    list_ports,
    probe_baudrates,
)

# 退出码
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_COMM = 3
EXIT_INTERRUPT = 130


class CLIError(ProtocolError):
    """命令行用法错误。"""


# --------------------------------------------------------------------------
# 参数解析
# --------------------------------------------------------------------------

def _add_link_args(parser: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    def default(value):
        return argparse.SUPPRESS if suppress else value

    parser.add_argument("--port", default=default(None), metavar="PORT",
                        help="串口，如 COM21 或 /dev/ttyUSB0（默认读环境变量 CH906_PORT）")
    parser.add_argument("--baud", type=int, default=default(115200), metavar="N",
                        help="波特率（默认 115200）")
    parser.add_argument("--timeout", type=float, default=default(1.0), metavar="SEC",
                        help="单次响应超时，默认 1.0 秒")
    parser.add_argument("--config", default=default(None), metavar="PATH",
                        help="安全策略配置文件（默认查找 ch906a.conf）")
    parser.add_argument("--retries", type=int, default=default(3), metavar="N",
                        help="重试次数，默认 3")
    parser.add_argument("--settle", type=float, default=default(0.05), metavar="SEC",
                        help="设置命令后的稳定等待，默认 0.05 秒")
    parser.add_argument("--output-settle", type=float, default=default(1.5), metavar="SEC",
                        help="开输出后等待软启动的时间，默认 1.5 秒")
    parser.add_argument("--demo", action="store_true", default=default(False),
                        help="使用内置模拟器（无需硬件）")
    parser.add_argument("--demo-load", type=float, default=default(None), metavar="OHM",
                        help="模拟器负载电阻（演示电流用，如 10）")
    parser.add_argument("--json", action="store_true", default=default(False),
                        help="以 JSON 输出")
    parser.add_argument("--no-check", action="store_true", default=default(False),
                        help="跳过手册范围校验（超范围设定时使用）")
    parser.add_argument("--no-verify", action="store_true", default=default(False),
                        help="写入后不做回读校验（更快，但无法发现被钳位）")
    parser.add_argument("--quiet", action="store_true", default=default(False),
                        help="只输出结果，不输出提示")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ch906a",
        description="CH906A 电池模拟器串口控制工具（SCPI/ASCII，115200 8N1）",
        epilog="示例：ch906a --port COM21 status；ch906a --demo --demo-load 10 measure",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_link_args(parser, suppress=False)
    sub = parser.add_subparsers(dest="command", metavar="命令")

    def add(name: str, help_text: str, aliases=()) -> argparse.ArgumentParser:
        return sub.add_parser(
            name, help=help_text, aliases=list(aliases),
            parents=[_sub_common()], description=help_text,
        )

    add("ports", "列出本机串口")
    probe = add("probe", "探测 CH906A 所在串口与波特率")
    probe.add_argument("--bauds", default="115200,9600,57600,38400,19200,4800",
                       metavar="LIST", help="逗号分隔的波特率列表")
    probe.add_argument("--all", action="store_true", help="未指定 --port 时扫描全部串口")
    add("idn", "查询设备型号/版本（*IDN?）")
    add("status", "读取输出、设定值、量程、远端与实测值")
    add("output", "输出开关：on / off / toggle / ?").add_argument(
        "state", nargs="?", default="?", help="on|off|toggle|?（默认查询）")
    add("measure", "读取电压与电流（DATA?）", aliases=("data",))
    add("volt", "读取实测电压（VOLT?）")
    add("curr", "读取实测电流（CURR?）")
    add("vset", "设定电压（0~20V），省略参数则查询").add_argument(
        "value", nargs="?", metavar="V", help="电压值，省略则查询")
    add("iset", "设定电流（0~10A），省略参数则查询").add_argument(
        "value", nargs="?", metavar="A", help="电流值，省略则查询")
    add("res", "设定内阻（0~1Ω），省略参数则查询").add_argument(
        "value", nargs="?", metavar="OHM", help="内阻值，省略则查询")
    add("rang", "电流量程：low / high / auto（或 0/1/2）").add_argument(
        "mode", nargs="?", help="low|high|auto|0|1|2，省略则查询")
    add("sense", "远端测量开关：仅 off（默认安全锁定）").add_argument(
        "state", nargs="?", help="off|0（省略则查询；on 需先改配置解锁）")
    add("rmtc", "执行一次远端补偿（需已接 Sense 线并解锁远端测量）")
    monitor = add("monitor", "周期读取电压/电流")
    monitor.add_argument(
        "--interval", type=float, default=1.0, metavar="SEC", help="采样间隔，默认 1 秒")
    monitor.add_argument(
        "--count", type=int, default=None, metavar="N", help="采样次数，默认无限")
    monitor.add_argument(
        "--csv", default=None, metavar="FILE", help="同时写入 CSV 文件")
    add("shell", "进入交互模式")
    scope = add("scope", "把 CH906A 电压/电流接到 MotorScope（TCL attach 源）")
    scope.add_argument("--tcl-host", default="127.0.0.1", metavar="HOST",
                       help="TCL 桥监听地址，默认 127.0.0.1")
    scope.add_argument("--tcl-port", type=int, default=6767, metavar="PORT",
                       help="TCL 桥端口，默认 6767；0 表示自动分配")
    scope.add_argument("--rate", type=float, default=20.0, metavar="HZ",
                       help="CH906A 采样率，默认 20 Hz")
    scope.add_argument("--motorscope", default="", metavar="URL|auto",
                       help="MotorScope API 地址（如 http://127.0.0.1:8899），auto=自动探测")
    scope.add_argument("--web-host", default="127.0.0.1", metavar="HOST",
                       help="写入面板监听地址，默认 127.0.0.1")
    scope.add_argument("--web-port", type=int, default=6768, metavar="PORT",
                       help="写入面板端口，默认 6768；0 表示自动分配")
    scope.add_argument("--no-web", action="store_true",
                       help="不启动写入面板（只做 TCL 只读桥）")
    scope.add_argument("--label", default="CH906A", metavar="NAME",
                       help="MotorScope 里的源名称，默认 CH906A")
    add("raw", "发送原始命令（查询需带 ?）").add_argument(
        "text", nargs=argparse.REMAINDER, help="例如：raw VSET?")
    return parser


def _sub_common() -> argparse.ArgumentParser:
    """子命令也带全局参数，允许写在命令之后。"""
    p = argparse.ArgumentParser(add_help=False)
    _add_link_args(p, suppress=True)
    return p


# --------------------------------------------------------------------------
# 客户端与输出
# --------------------------------------------------------------------------

def _make_client(args: argparse.Namespace) -> CH906:
    retries = max(1, getattr(args, "retries", 3))
    settle = max(0.0, getattr(args, "settle", 0.05))
    check = not getattr(args, "no_check", False)
    verify = not getattr(args, "no_verify", False)
    output_settle = max(0.0, getattr(args, "output_settle", 1.5))
    policy = load_safety_config(getattr(args, "config", None))

    if getattr(args, "demo", False):
        sim = SimulatedCH906(load=getattr(args, "demo_load", None))
        return CH906(sim, retries=retries, settle=settle,
                     check_limits=check, verify=verify,
                     allow_remote_sense=policy.allow_remote_sense,
                     output_settle=output_settle)

    port = getattr(args, "port", None) or os.environ.get("CH906_PORT")
    if not port:
        port = autodetect_port()
    if not port:
        available = list_ports()
        lines = "\n".join(f"  {dev}\t{desc}" for dev, desc in available) or "  （无）"
        raise CLIError(
            "未指定串口。请加 --port，或设置环境变量 CH906_PORT。\n"
            f"本机串口：\n{lines}"
        )
    return CH906.connect(
        port,
        baudrate=getattr(args, "baud", 115200),
        timeout=getattr(args, "timeout", 1.0),
        retries=retries,
        settle=settle,
        check_limits=check,
        verify=verify,
        allow_remote_sense=policy.allow_remote_sense,
        output_settle=output_settle,
    )


def _json_dump(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _fmt_range(mode: CurrentRange) -> str:
    return f"{RANGE_LABELS[mode]}（{RANGE_NAMES[mode]}）"


def _print_status(st: dict) -> None:
    print(f"设备      : {st['idn']}")
    print(f"输出      : {'开' if st['output'] else '关'}")
    print(f"设定电压  : {st['voltage_set']:.4f} V")
    print(f"设定电流  : {st['current_set']:.4f} A")
    print(f"设定内阻  : {st['resistance']:.4f} Ω")
    print(f"电流量程  : {_fmt_range(CurrentRange(st['range_code']))}")
    locked = not st.get("allow_remote_sense", True)
    if locked:
        sense_text = ("开（警告：安全锁定，但当前为开，请立即 sense off）"
                      if st["sense"] else "关（安全锁定，仅允许关）")
    else:
        sense_text = "开" if st["sense"] else "关"
    print(f"远端测量  : {sense_text}")
    print(f"实测      : {st['measurement_raw']}")


def _measure_dict(m) -> dict:
    return {
        "voltage_v": m.voltage,
        "current_a": m.current,
        "raw": str(m),
    }


# --------------------------------------------------------------------------
# 各命令
# --------------------------------------------------------------------------

def cmd_ports(args: argparse.Namespace) -> int:
    ports = list_ports()
    if not ports:
        print("未发现串口（是否安装了 pyserial？）")
        return EXIT_COMM
    if getattr(args, "json", False):
        _json_dump([{"port": dev, "description": desc} for dev, desc in ports])
    else:
        for dev, desc in ports:
            print(f"{dev:<10} {desc}")
    return EXIT_OK


def cmd_probe(args: argparse.Namespace) -> int:
    if getattr(args, "port", None):
        ports = [args.port]
    elif getattr(args, "all", False):
        ports = [dev for dev, _ in list_ports()]
    else:
        ports = []
        for dev, desc in list_ports():
            print(f"{dev:<10} {desc}")
        raise CLIError("请用 --port 指定串口，或加 --all 扫描全部串口（会向各串口发送 *IDN?）")
    if not ports:
        print("未发现串口")
        return EXIT_COMM

    bauds = [int(x) for x in args.bauds.split(",") if x.strip()]
    found = []
    for port in ports:
        result = probe_baudrates(port, bauds, timeout=min(args.timeout, 0.6))
        if result:
            baud, idn = result
            found.append({"port": port, "baud": baud, "idn": idn})
            if not getattr(args, "json", False):
                print(f"{port}\t{baud}\t{idn}")

    if getattr(args, "json", False):
        _json_dump(found)
    if not found:
        print("未探测到 CH906A（检查接线、端口号或设备电源）", file=sys.stderr)
        return EXIT_COMM
    return EXIT_OK


def cmd_idn(args: argparse.Namespace, client: CH906) -> int:
    idn = client.idn()
    if getattr(args, "json", False):
        _json_dump({"idn": idn})
    else:
        print(idn)
    return EXIT_OK


def cmd_status(args: argparse.Namespace, client: CH906) -> int:
    st = client.status()
    if getattr(args, "json", False):
        _json_dump(st)
    else:
        _print_status(st)
    return EXIT_OK


def cmd_output(args: argparse.Namespace, client: CH906) -> int:
    state = (args.state or "?").lower()
    if state in ("?", "query"):
        on = client.get_output()
        if getattr(args, "json", False):
            _json_dump({"output": on})
        else:
            print(f"输出：{'开' if on else '关'}")
        return EXIT_OK

    if state == "toggle":
        target = not client.get_output()
    elif state in ("on", "1", "开", "打开"):
        target = True
    elif state in ("off", "0", "关", "关闭"):
        target = False
    else:
        raise CLIError(f"output 参数应为 on/off/toggle/?: {args.state!r}")

    client.set_output(target)
    if client.forced_sense_off:
        print("注意：检测到远端测量处于开启状态，已先强制关闭（安全策略）。",
              file=sys.stderr)
    if not getattr(args, "quiet", False):
        print(f"输出已{'打开' if target else '关闭'}")
    return EXIT_OK


def cmd_measure(args: argparse.Namespace, client: CH906) -> int:
    m = client.measure()
    if getattr(args, "json", False):
        _json_dump(_measure_dict(m))
    else:
        print(f"电压：{m.voltage:.4f} V    电流：{m.current:.6f} A")
        print(f"设备原始：{m}")
    return EXIT_OK


def cmd_volt(args: argparse.Namespace, client: CH906) -> int:
    value = client.measure_voltage()
    if getattr(args, "json", False):
        _json_dump({"voltage_v": value})
    else:
        print(f"{value:.4f} V")
    return EXIT_OK


def cmd_curr(args: argparse.Namespace, client: CH906) -> int:
    value = client.measure_current()
    if getattr(args, "json", False):
        _json_dump({"current_a": value})
    else:
        print(f"{value:.6f} A")
    return EXIT_OK


def _set_numeric(args, client: CH906, kind: str) -> int:
    value_text = getattr(args, "value", None)
    units = {"vset": "V", "iset": "A", "res": "Ω"}
    labels = {"vset": "电压", "iset": "电流", "res": "内阻"}
    getters = {"vset": client.get_voltage, "iset": client.get_current,
               "res": client.get_resistance}
    setters = {"vset": client.set_voltage, "iset": client.set_current,
               "res": client.set_resistance}

    if value_text is None:
        value = getters[kind]()
        if getattr(args, "json", False):
            _json_dump({f"{kind}": value})
        else:
            print(f"{labels[kind]}：{value:.4f} {units[kind]}")
        return EXIT_OK

    try:
        target = float(value_text)
    except ValueError as exc:
        raise CLIError(f"{labels[kind]}必须是数字: {value_text!r}") from exc

    actual = setters[kind](target)
    result = target if actual is None else actual
    if getattr(args, "json", False):
        _json_dump({f"{kind}": result, "target": target, "verified": actual is not None})
    elif not getattr(args, "quiet", False):
        suffix = "（已回读确认）" if actual is not None else "（未回读校验）"
        print(f"{labels[kind]}已设为 {result:.4f} {units[kind]}{suffix}")
    return EXIT_OK


def cmd_vset(args, client):
    return _set_numeric(args, client, "vset")


def cmd_iset(args, client):
    return _set_numeric(args, client, "iset")


def cmd_res(args, client):
    return _set_numeric(args, client, "res")


def cmd_rang(args, client: CH906) -> int:
    if args.mode is None:
        mode = client.get_range()
        if getattr(args, "json", False):
            _json_dump({"range": RANGE_NAMES[mode], "code": int(mode)})
        else:
            print(f"电流量程：{_fmt_range(mode)}")
        return EXIT_OK

    actual = client.set_range(args.mode)
    if actual is None:
        actual = client.get_range()
    if getattr(args, "json", False):
        _json_dump({"range": RANGE_NAMES[CurrentRange(actual)],
                    "code": int(actual)})
    elif not getattr(args, "quiet", False):
        print(f"电流量程已设为 {_fmt_range(CurrentRange(actual))}")
    return EXIT_OK


def cmd_sense(args, client: CH906) -> int:
    if args.state is None:
        on = client.get_sense()
        if getattr(args, "json", False):
            _json_dump({"sense": on,
                        "allow_remote_sense": client.allow_remote_sense})
        elif client.allow_remote_sense:
            print(f"远端测量：{'开' if on else '关'}")
        else:
            suffix = "（安全锁定，仅允许关）"
            if on:
                suffix = "（警告：安全锁定但当前为开，请立即 sense off）"
            print(f"远端测量：{'开' if on else '关'}{suffix}")
        return EXIT_OK

    actual = client.set_sense(args.state)
    on = actual if actual is not None else client.get_sense()
    if getattr(args, "json", False):
        _json_dump({"sense": on,
                    "allow_remote_sense": client.allow_remote_sense})
    elif not getattr(args, "quiet", False):
        print(f"远端测量已{'打开' if on else '关闭'}")
    return EXIT_OK


def cmd_rmtc(args, client: CH906) -> int:
    client.remote_compensate()
    if getattr(args, "json", False):
        _json_dump({"rmtc": "done"})
    elif not getattr(args, "quiet", False):
        print("已执行一次远端补偿（RMTC）")
    return EXIT_OK


def cmd_monitor(args, client: CH906) -> int:
    interval = max(0.1, float(args.interval))
    csv_file = None
    writer = None
    if args.csv:
        csv_file = open(args.csv, "w", encoding="utf-8", newline="")
        import csv as _csv
        writer = _csv.writer(csv_file)
        writer.writerow(["timestamp", "voltage_v", "current_a"])

    header = not getattr(args, "json", False)
    if header:
        print("时间\t电压(V)\t电流(A)")

    count = 0
    try:
        while args.count is None or count < args.count:
            start = time.monotonic()
            m = client.measure()
            now = datetime.now()
            stamp = now.strftime("%H:%M:%S.%f")[:-3]
            if getattr(args, "json", False):
                _json_dump({"timestamp": now.isoformat(timespec="milliseconds"),
                            "voltage_v": m.voltage, "current_a": m.current})
            else:
                print(f"{stamp}\t{m.voltage:.4f}\t{m.current:.6f}", flush=True)
            if writer:
                writer.writerow([now.isoformat(timespec="milliseconds"),
                                 f"{m.voltage:.6f}", f"{m.current:.9f}"])
                csv_file.flush()
            count += 1
            elapsed = time.monotonic() - start
            if args.count is None or count < args.count:
                time.sleep(max(0.0, interval - elapsed))
    finally:
        if csv_file:
            csv_file.close()
    return EXIT_OK


def cmd_raw(args, client: CH906) -> int:
    text = " ".join(args.text).strip()
    if not text:
        raise CLIError("raw 需要命令，例如：raw VSET?")
    response = client.raw(text)
    if getattr(args, "json", False):
        _json_dump({"command": text, "response": response})
    elif response is not None:
        print(response)
    elif not getattr(args, "quiet", False):
        print("已发送（该命令无应答）")
    return EXIT_OK


def cmd_scope(args, client: CH906) -> int:
    """启动 TCL 桥，把测量值映射给 MotorScope。只读，不改变输出状态。"""
    rate = max(0.5, min(100.0, float(args.rate)))
    client_lock = threading.Lock()
    bridge = TclBridge(args.tcl_host, args.tcl_port)
    writer = RegisterWriter(client, bridge, client_lock)
    bridge.writer = writer
    try:
        actual_port = bridge.start()
    except OSError as exc:
        raise CLIError(
            f"TCL 端口 {args.tcl_host}:{args.tcl_port} 无法监听：{exc}\n"
            "换一个 --tcl-port，或先关闭占用该端口的程序。"
        ) from exc
    # 把设备当前设定/输出状态装进寄存器，随后 MotorScope 读到的就是实际值
    writer.sync()

    sampler = SamplerThread(client, bridge, rate, lock=client_lock)
    sampler.start()
    print(f"CH906A TCL 桥：{args.tcl_host}:{actual_port}")
    print(f"采样率：{rate:g} Hz（采样只读；寄存器/面板可写）")

    web = None
    if not args.no_web:
        if args.web_host not in ("127.0.0.1", "localhost", "::1"):
            print("警告：写入面板没有鉴权，--web-host 不是本机地址会暴露到网络。",
                  file=sys.stderr)
        panel = WebPanel(client, bridge, client_lock,
                         host=args.web_host, port=args.web_port)
        try:
            web_port = panel.start()
            web = panel
            display_host = ("127.0.0.1" if args.web_host in ("0.0.0.0", "::", "")
                            else args.web_host)
            print(f"写入面板：http://{display_host}:{web_port}/")
        except OSError as exc:
            print(f"警告：写入面板 {args.web_host}:{args.web_port} 无法监听：{exc}",
                  file=sys.stderr)
            print("TCL 桥继续运行；可用 --web-port 换端口，或 --no-web 关闭面板。",
                  file=sys.stderr)

    motorscope = (args.motorscope or "").strip() or os.environ.get("MOTORSCOPE_URL", "").strip()
    if motorscope:
        url = motorscope
        if url.lower() in ("auto", "detect"):
            url = detect_motorscope()
            if not url:
                print("未发现 MotorScope（试过 8765/8899），跳过自动配置。",
                      file=sys.stderr)
        if url:
            try:
                info = MotorScopeClient(url).ensure_ch906a_source(
                    tcl_host=args.tcl_host,
                    tcl_port=actual_port,
                    label=args.label,
                    rate=rate,
                )
                prof = info.get("profile") or ""
                detail = f"型号 {prof}" if prof else "自定义信号"
                print(f"MotorScope：{url} 已接入源 {info['id']}（{detail}）")
            except MotorScopeError as exc:
                print(f"警告：自动配置 MotorScope 失败：{exc}", file=sys.stderr)
                print("桥仍在运行；可在 MotorScope 网页新增 attach 源，"
                      f"host=127.0.0.1 port={actual_port}。", file=sys.stderr)

    print("按 Ctrl-C 停止。")
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n正在停止…", file=sys.stderr)
    finally:
        sampler.stop()
        if web is not None:
            web.stop()
        bridge.stop()
    return EXIT_OK


# --------------------------------------------------------------------------
# 交互模式
# --------------------------------------------------------------------------

_SHELL_HELP = """\
可用命令：
  idn                     查询设备信息
  status                  查看全部状态
  on / off                开/关输出
  measure / data          读电压电流
  volt / curr             读电压 / 电流
  vset [值]               设定电压（省略则查询）
  iset [值]               设定电流（省略则查询）
  res [值]                设定内阻（省略则查询）
  rang [low|high|auto]    设定/查询量程
  sense [on|off]          设定/查询远端测量（默认锁定，仅允许 off）
  rmtc                    远端补偿
  raw <命令>              发送原始命令
  help                    显示本帮助
  quit / exit             退出
"""


def cmd_shell(args, client: CH906) -> int:
    history_file = os.path.expanduser("~/.ch906a_history")
    readline = None
    try:
        import readline
        try:
            readline.read_history_file(history_file)
        except OSError:
            pass
    except ImportError:
        pass

    print("CH906A 交互模式，设备：")
    try:
        print(f"  {client.idn()}")
    except ProtocolError as exc:
        print(f"  （IDN 查询失败：{exc}）")
    print("输入 help 查看命令，quit 退出。")

    while True:
        try:
            line = input("CH906A> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        try:
            parts = shlex.split(line)
        except ValueError as exc:
            print(f"解析失败：{exc}")
            continue
        cmd, rest = parts[0].lower(), parts[1:]

        try:
            if cmd in ("quit", "exit", "q"):
                break
            if cmd in ("help", "?"):
                print(_SHELL_HELP)
            elif cmd == "idn":
                print(client.idn())
            elif cmd == "status":
                _print_status(client.status())
            elif cmd in ("on", "off", "output"):
                if cmd == "output" and rest:
                    client.set_output(rest[0])
                    on = client.get_output()
                    print(f"输出已{'打开' if on else '关闭'}")
                elif cmd == "output":
                    print(f"输出：{'开' if client.get_output() else '关'}")
                else:
                    client.set_output(cmd == "on")
                    if client.forced_sense_off:
                        print("注意：检测到远端测量开启，已先强制关闭（安全策略）")
                    print("输出已打开" if cmd == "on" else "输出已关闭")
            elif cmd in ("measure", "data"):
                m = client.measure()
                print(f"电压：{m.voltage:.4f} V    电流：{m.current:.6f} A")
            elif cmd == "volt":
                print(f"{client.measure_voltage():.4f} V")
            elif cmd == "curr":
                print(f"{client.measure_current():.6f} A")
            elif cmd in ("vset", "iset", "res"):
                label = {"vset": "电压", "iset": "电流", "res": "内阻"}[cmd]
                if rest:
                    target = float(rest[0])
                    actual = {"vset": client.set_voltage,
                              "iset": client.set_current,
                              "res": client.set_resistance}[cmd](target)
                    print(f"{label}已设为 {actual if actual is not None else target:.4f}")
                else:
                    value = {"vset": client.get_voltage,
                             "iset": client.get_current,
                             "res": client.get_resistance}[cmd]()
                    print(f"{label}：{value:.4f}")
            elif cmd == "rang":
                if rest:
                    mode = client.set_range(rest[0])
                    if mode is None:
                        mode = client.get_range()
                    print(f"量程：{_fmt_range(CurrentRange(mode))}")
                else:
                    print(f"量程：{_fmt_range(client.get_range())}")
            elif cmd == "sense":
                if rest:
                    actual = client.set_sense(rest[0])
                    on = actual if actual is not None else client.get_sense()
                else:
                    on = client.get_sense()
                suffix = ("" if client.allow_remote_sense
                          else "（安全锁定，仅允许关）")
                print(f"远端测量：{'开' if on else '关'}{suffix}")
            elif cmd == "rmtc":
                client.remote_compensate()
                print("已执行远端补偿")
            elif cmd == "raw":
                if not rest:
                    print("用法：raw VSET?")
                else:
                    response = client.raw(" ".join(rest))
                    print(response if response is not None else "已发送（无应答）")
            else:
                print(f"未知命令：{cmd}（输入 help 查看）")
        except (ProtocolError, ValueError) as exc:
            print(f"错误：{exc}")
        except (TransportError, ResponseTimeout) as exc:
            print(f"通信错误：{exc}")

    if readline is not None:
        try:
            readline.write_history_file(history_file)
        except OSError:
            pass
    return EXIT_OK


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

def _dispatch(args, client: CH906) -> int:
    command = args.command
    handlers = {
        "idn": cmd_idn,
        "status": cmd_status,
        "output": cmd_output,
        "measure": cmd_measure,
        "data": cmd_measure,
        "volt": cmd_volt,
        "curr": cmd_curr,
        "vset": cmd_vset,
        "iset": cmd_iset,
        "res": cmd_res,
        "rang": cmd_rang,
        "sense": cmd_sense,
        "rmtc": cmd_rmtc,
        "monitor": cmd_monitor,
        "shell": cmd_shell,
        "scope": cmd_scope,
        "raw": cmd_raw,
    }
    handler = handlers.get(command)
    if handler is None:
        raise CLIError(f"未知命令：{command}")
    return handler(args, client)


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return EXIT_USAGE

    try:
        if args.command == "ports":
            return cmd_ports(args)
        if args.command == "probe":
            return cmd_probe(args)

        client = _make_client(args)
        try:
            return _dispatch(args, client)
        finally:
            client.close()
    except KeyboardInterrupt:
        print("\n已取消", file=sys.stderr)
        return EXIT_INTERRUPT
    except (TransportError, ResponseTimeout, IncompleteResponse) as exc:
        print(f"通信错误：{exc}", file=sys.stderr)
        return EXIT_COMM
    except (ProtocolError, OutOfRangeError, DeviceMismatch, QueryFailed,
            ResponseError, CLIError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return EXIT_USAGE
    except OSError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return EXIT_COMM


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
