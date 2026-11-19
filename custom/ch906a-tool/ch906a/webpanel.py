"""CH906A 本地写入面板（双输入一致 + 允许写入开关）。

页面由 ``ch906a scope`` 一并启动，默认 <http://127.0.0.1:6768/>。

联锁规则（服务端强制，不依赖前端）：

1. 电压输入 A、电压输入 B 都必须提交，且数值一致（误差 ≤ 1 µV）；
2. 再翻转“允许写入”开关（服务端 arm，15 秒内有效）；
3. 才能提交写入；写入后 arm 自动清除，重新写入需再次翻转开关；
4. 任一输入被修改都会自动清除 arm。

桥本身也支持通过 TCL 寄存器读写（供 MotorScope 使用）；本面板只负责
“双输入一致 + 允许开关”的 VSET 写入，不碰输出/量程/远端测量。
"""

from __future__ import annotations

import json
import math
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

from .netutil import ensure_port_available
from .protocol import ProtocolError, VSET_RANGE
from .transport import ResponseTimeout, TransportError

ARM_TTL = 15.0
MATCH_EPS = 1e-6


class ControlError(ValueError):
    """写入面板的校验错误（HTTP 400）。"""


class WebPanel:
    def __init__(
        self,
        client,
        bridge,
        client_lock: threading.Lock,
        *,
        host: str = "127.0.0.1",
        port: int = 6768,
        arm_ttl: float = ARM_TTL,
    ) -> None:
        self.client = client
        self.bridge = bridge
        self.client_lock = client_lock
        self.host = host
        self.port = int(port)
        self.arm_ttl = max(1.0, float(arm_ttl))
        self._lock = threading.Lock()
        self._voltage_a: Optional[float] = None
        self._voltage_b: Optional[float] = None
        self._armed: Optional[float] = None
        self._armed_until = 0.0
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._stopped = False

    # -- 状态 -------------------------------------------------------------
    def _candidates(self) -> tuple[Optional[float], Optional[float], bool]:
        with self._lock:
            a, b = self._voltage_a, self._voltage_b
            match = a is not None and b is not None and abs(a - b) <= MATCH_EPS
            return a, b, match

    def status(self) -> dict:
        snapshot = self.bridge.snapshot
        setpoint: Optional[float] = None
        error = ""
        try:
            with self.client_lock:
                setpoint = self.client.get_voltage()
        except (ProtocolError, TransportError, ResponseTimeout, OSError) as exc:
            error = str(exc)

        with self._lock:
            a, b = self._voltage_a, self._voltage_b
            match = a is not None and b is not None and abs(a - b) <= MATCH_EPS
            armed = self._armed
            remaining = max(0.0, self._armed_until - time.monotonic()) if armed is not None else 0.0
            if armed is not None and remaining <= 0:
                self._armed = None
                armed = None
                remaining = 0.0

        return {
            "ok": True,
            "voltage_a": a,
            "voltage_b": b,
            "match": match,
            "armed": armed,
            "armed_remaining": remaining,
            "voltage_set": setpoint,
            "voltage": snapshot.voltage,
            "current": snapshot.current,
            "valid": snapshot.valid,
            "error": error or snapshot.error,
        }

    # -- 两个输入 ---------------------------------------------------------
    def set_candidate(self, which: str, payload: Any) -> dict:
        if not isinstance(payload, dict):
            raise ControlError("请求格式应为 JSON 对象")
        raw = payload.get("voltage", None)
        if raw is None or raw == "":
            value: Optional[float] = None
        else:
            value = self._parse_voltage(payload)
        with self._lock:
            if which == "a":
                self._voltage_a = value
            elif which == "b":
                self._voltage_b = value
            else:
                raise ControlError("未知电压输入")
            # 任一输入变化都必须重新翻开关
            self._armed = None
            self._armed_until = 0.0
            a, b = self._voltage_a, self._voltage_b
        return {"ok": True, "voltage_a": a, "voltage_b": b,
                "match": a is not None and b is not None and abs(a - b) <= MATCH_EPS}

    # -- 允许写入开关 -----------------------------------------------------
    def arm(self) -> dict:
        with self._lock:
            a, b = self._voltage_a, self._voltage_b
            if a is None or b is None:
                raise ControlError("请先提交两个电压输入（A 和 B）")
            if abs(a - b) > MATCH_EPS:
                raise ControlError(
                    f"两个电压输入不一致：A={a:g} V，B={b:g} V"
                )
            self._check_range(a)
            self._armed = a
            self._armed_until = time.monotonic() + self.arm_ttl
            return {"ok": True, "armed": a, "expires_in": self.arm_ttl}

    def disarm(self) -> dict:
        with self._lock:
            self._armed = None
            self._armed_until = 0.0
        return {"ok": True}

    # -- 提交写入 ---------------------------------------------------------
    def commit(self) -> dict:
        with self._lock:
            armed = self._armed
            if armed is None:
                raise ControlError("请先翻转“允许写入”开关")
            if time.monotonic() > self._armed_until:
                self._armed = None
                raise ControlError("允许写入已超时，请重新翻转开关")
            target = armed
            # 消费掉 arm：无论成功失败，下一次都要重新翻开关
            self._armed = None
            self._armed_until = 0.0

        try:
            with self.client_lock:
                actual = self.client.set_voltage(target)
                if actual is None:
                    actual = self.client.get_voltage()
        except (ProtocolError, TransportError, ResponseTimeout, OSError) as exc:
            raise ControlError(f"写入失败：{exc}") from exc
        self.bridge.update_state(vset=float(actual))
        return {"ok": True, "target": target, "voltage": actual}

    # -- 校验 -------------------------------------------------------------
    @staticmethod
    def _parse_voltage(payload: Any) -> float:
        if not isinstance(payload, dict):
            raise ControlError("请求格式应为 JSON 对象")
        if "voltage" not in payload:
            raise ControlError("缺少 voltage 字段")
        try:
            value = float(payload["voltage"])
        except (TypeError, ValueError) as exc:
            raise ControlError(f"电压不是数字：{payload['voltage']!r}") from exc
        if not math.isfinite(value):
            raise ControlError("电压必须是有限数字")
        WebPanel._check_range(value)
        return value

    @staticmethod
    def _check_range(value: float) -> None:
        lo, hi = VSET_RANGE
        if not (lo - 1e-12 <= value <= hi + 1e-12):
            raise ControlError(f"电压 {value:g} V 超出范围 {lo:g}~{hi:g} V")

    # -- HTTP 服务 --------------------------------------------------------
    def start(self) -> int:
        panel = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "CH906A-Web/1.0"

            def log_message(self, *args):
                pass

            def _send(self, body: bytes, status: int = 200,
                      content_type: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def _json(self, payload: dict, status: int = 200) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send(body, status, "application/json; charset=utf-8")

            def _read_json(self) -> Any:
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length <= 0:
                    return {}
                if length > 64 * 1024:
                    raise ControlError("请求过大")
                try:
                    return json.loads(self.rfile.read(length).decode("utf-8"))
                except (UnicodeError, ValueError) as exc:
                    raise ControlError("请求不是合法 JSON") from exc

            def do_GET(self) -> None:
                path = urllib.parse.urlparse(self.path).path
                try:
                    if path in ("/", "/index.html"):
                        self._send(_HTML.encode("utf-8"), 200,
                                   "text/html; charset=utf-8")
                    elif path == "/api/status":
                        self._json(panel.status())
                    else:
                        self._json({"ok": False, "error": "not found"}, 404)
                except Exception as exc:  # pragma: no cover - 兜底
                    self._json({"ok": False, "error": str(exc)}, 500)

            def do_POST(self) -> None:
                path = urllib.parse.urlparse(self.path).path
                try:
                    if path == "/api/voltage/a":
                        self._json(panel.set_candidate("a", self._read_json()))
                    elif path == "/api/voltage/b":
                        self._json(panel.set_candidate("b", self._read_json()))
                    elif path == "/api/arm":
                        self._json(panel.arm())
                    elif path == "/api/disarm":
                        self._json(panel.disarm())
                    elif path == "/api/commit":
                        self._json(panel.commit())
                    else:
                        self._json({"ok": False, "error": "not found"}, 404)
                except ControlError as exc:
                    self._json({"ok": False, "error": str(exc)}, 400)
                except Exception as exc:  # pragma: no cover - 兜底
                    self._json({"ok": False, "error": str(exc)}, 500)

        class Server(ThreadingHTTPServer):
            # 先探测活动监听，避免 Windows SO_REUSEADDR 双监听；
            # 允许复用则是为了 TIME_WAIT 后能快速重启。
            allow_reuse_address = True
            daemon_threads = True

        ensure_port_available(self.host, self.port)
        server = Server((self.host, self.port), Handler)
        server.panel = self  # type: ignore[attr-defined]
        self._server = server
        self._stopped = False
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="ch906a-web",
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

    def __enter__(self) -> "WebPanel":
        self.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.stop()


_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CH906A 电压写入</title>
<style>
  :root { color-scheme: dark; --bg:#0b1220; --card:#121c2e; --line:#233148;
          --text:#dbe7ff; --muted:#8ea4c8; --accent:#38bdf8; --warn:#f59e0b;
          --ok:#34d399; --err:#f87171; }
  * { box-sizing:border-box; }
  body { margin:0; min-height:100vh; background:radial-gradient(1000px 600px at 20% -10%, #16304f 0, var(--bg) 55%);
         color:var(--text); font:15px/1.55 system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
         display:flex; justify-content:center; padding:34px 18px; }
  main { width:min(760px,100%); }
  h1 { font-size:22px; margin:0 0 6px; letter-spacing:.3px; }
  .hint { margin:0 0 18px; color:var(--muted); }
  .card { background:linear-gradient(180deg, rgba(255,255,255,.03), transparent), var(--card);
          border:1px solid var(--line); border-radius:16px; padding:20px; box-shadow:0 18px 50px rgba(0,0,0,.28); }
  .grid { display:grid; grid-template-columns:1fr 1fr; gap:14px; }
  label.field { display:flex; flex-direction:column; gap:7px; color:var(--muted); font-size:13px; }
  input[type=number] { width:100%; padding:12px 13px; font-size:20px; font-variant-numeric:tabular-nums;
          color:var(--text); background:#0d1727; border:1px solid var(--line); border-radius:10px; outline:none; }
  input[type=number]:focus { border-color:var(--accent); box-shadow:0 0 0 3px rgba(56,189,248,.15); }
  .row { display:flex; align-items:center; gap:12px; margin-top:16px; flex-wrap:wrap; }
  .switch { position:relative; display:inline-block; width:54px; height:30px; flex:none; }
  .switch input { opacity:0; width:0; height:0; }
  .slider { position:absolute; inset:0; cursor:pointer; background:#26364f; border-radius:999px;
            transition:.18s; border:1px solid var(--line); }
  .slider:before { content:""; position:absolute; height:22px; width:22px; left:3px; top:3px;
            background:#9fb3d1; border-radius:50%; transition:.18s; }
  .switch input:checked + .slider { background:rgba(52,211,153,.25); border-color:rgba(52,211,153,.7); }
  .switch input:checked + .slider:before { transform:translateX(24px); background:var(--ok); }
  .switch input:disabled + .slider { opacity:.45; cursor:not-allowed; }
  button { padding:12px 22px; font-size:15px; font-weight:600; color:#04111f; background:var(--accent);
           border:0; border-radius:10px; cursor:pointer; }
  button:disabled { background:#22314a; color:#6f86a8; cursor:not-allowed; }
  .msg { min-height:22px; margin:14px 0 0; color:var(--ok); }
  .msg.err { color:var(--err); }
  .status { margin-top:18px; border-top:1px solid var(--line); padding-top:15px;
            display:grid; grid-template-columns:repeat(2, minmax(0,1fr)); gap:10px 24px; }
  .status div { display:flex; justify-content:space-between; gap:10px; color:var(--muted); }
  .status b { color:var(--text); font-weight:600; font-variant-numeric:tabular-nums; }
  .lock { color:var(--warn); }
  .foot { margin-top:14px; color:var(--muted); font-size:12.5px; }
  @media (max-width:560px) { .grid, .status { grid-template-columns:1fr; } }
</style>
</head>
<body>
<main>
  <h1>CH906A 电压写入</h1>
  <p class="hint">两个电压输入必须一致，再翻转“允许写入”，才允许提交；写入后开关自动复位。</p>

  <section class="card">
    <div class="grid">
      <label class="field">电压输入 A（V）
        <input id="a" type="number" step="0.001" min="0" max="20" inputmode="decimal" placeholder="例如 3.700">
      </label>
      <label class="field">电压输入 B（V）
        <input id="b" type="number" step="0.001" min="0" max="20" inputmode="decimal" placeholder="例如 3.700">
      </label>
    </div>

    <div class="row">
      <label class="switch" title="允许写入">
        <input id="arm" type="checkbox">
        <span class="slider"></span>
      </label>
      <span>允许写入（15 秒内有效）</span>
      <button id="write" disabled>写入电压</button>
    </div>

    <p id="msg" class="msg"></p>

    <div class="status">
      <div><span>当前设定</span><b id="set">—</b></div>
      <div><span>实测电压</span><b id="volt">—</b></div>
      <div><span>实测电流</span><b id="curr">—</b></div>
      <div><span>双输入</span><b id="match">未填写</b></div>
      <div><span>写入允许</span><b id="lock" class="lock">未允许</b></div>
    </div>
    <p class="foot">写入只发送 VSET；不会打开输出、改量程或远端测量。范围 0~20 V。</p>
  </section>
</main>

<script>
(function () {
  const $ = (id) => document.getElementById(id);
  const a = $('a'), b = $('b'), arm = $('arm'), btn = $('write'), msg = $('msg');
  const setEl = $('set'), voltEl = $('volt'), currEl = $('curr');
  const matchEl = $('match'), lockEl = $('lock');
  let pending = [];

  function say(text, isError) {
    msg.textContent = text || '';
    msg.className = 'msg' + (isError ? ' err' : '');
  }
  async function post(path, body) {
    const resp = await fetch(path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body || {})
    });
    let data;
    try { data = await resp.json(); } catch (e) { data = {ok:false, error:'响应解析失败'}; }
    return data;
  }
  function fmt(value, digits) {
    return (value === null || value === undefined || Number.isNaN(Number(value)))
      ? '—' : Number(value).toFixed(digits);
  }
  async function submitCandidate(which, input) {
    const empty = input.value === '';
    const promise = post('/api/voltage/' + which,
                         {voltage: empty ? null : Number(input.value)});
    pending.push(promise);
    let data;
    try {
      data = await promise;
    } finally {
      pending = pending.filter((p) => p !== promise);
    }
    if (data.ok) {
      say(empty ? ('已清空输入 ' + which.toUpperCase())
                : ('已提交输入 ' + which.toUpperCase() + '：' +
                   Number(input.value).toFixed(3) + ' V'));
    }
    if (!data.ok) { say(data.error, true); }
    refresh();
  }
  a.addEventListener('change', () => submitCandidate('a', a));
  b.addEventListener('change', () => submitCandidate('b', b));

  arm.addEventListener('change', async () => {
    if (!arm.checked) {
      await post('/api/disarm', {});
      btn.disabled = true;
      say('已撤销写入允许');
      return;
    }
    btn.disabled = true;
    try { await Promise.all(pending); } catch (e) { /* 单个提交失败由下面 arm 处理 */ }
    const data = await post('/api/arm', {});
    if (!data.ok) {
      arm.checked = false; btn.disabled = true;
      say(data.error, true);
      return;
    }
    btn.disabled = false;
    say('已允许写入 ' + Number(data.armed).toFixed(3) + ' V，15 秒内有效');
    refresh();
  });

  btn.addEventListener('click', async () => {
    btn.disabled = true; arm.checked = false;
    const data = await post('/api/commit', {});
    if (data.ok) {
      say('已写入 ' + Number(data.voltage).toFixed(3) + ' V（回读确认）');
    } else {
      say(data.error, true);
    }
    refresh();
  });

  async function refresh() {
    try {
      const resp = await fetch('/api/status');
      const data = await resp.json();
      setEl.textContent = fmt(data.voltage_set, 4) + (data.voltage_set == null ? '' : ' V');
      voltEl.textContent = fmt(data.voltage, 4) + ' V';
      currEl.textContent = fmt(data.current, 6) + ' A';
      if (data.voltage_a == null || data.voltage_b == null) {
        matchEl.textContent = '未填写'; matchEl.style.color = 'var(--muted)';
      } else if (data.match) {
        matchEl.textContent = '一致'; matchEl.style.color = 'var(--ok)';
      } else {
        matchEl.textContent = '不一致'; matchEl.style.color = 'var(--err)';
      }
      if (data.armed !== null && data.armed !== undefined) {
        if (!arm.checked) { arm.checked = true; }
        btn.disabled = false;
        lockEl.textContent = '已允许 ' + Number(data.armed).toFixed(3) + ' V，剩 ' +
          Math.max(0, Math.ceil(data.armed_remaining)) + ' s';
      } else {
        if (arm.checked) { arm.checked = false; }
        btn.disabled = true;
        lockEl.textContent = '未允许';
      }
      if (data.error) { say(data.error, true); }
    } catch (e) {
      /* 服务暂时不可达时保持静默，下一轮再试 */
    }
  }
  refresh();
  setInterval(refresh, 1000);
})();
</script>
</body>
</html>
"""
