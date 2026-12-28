# -*- coding: utf-8 -*-
"""
Codex 自动触发（quota-aware auto trigger）

功能：
  1. 预先勾选若干个 Codex 对话（读取 ~/.codex/state_5.sqlite 的 threads 表）。
  2. 设定发送内容（默认“继续”）和“触发次数 N”。
  3. 后台引擎盯着 Codex 额度：一旦额度可用 / 限额重置，立即给选中的对话逐个
     发送消息（等价于在 Codex 里手动发一条消息，走 `codex exec resume`）。
  4. 每个对话最多被触发 N 次；每轮结束后继续检测：正常完成则本轮结束，撞限
     则等额度重置后立即续发下一轮，直到用完 N 次或全部正常完成。

两种节奏（mode）：
  reset ：按额度重置触发。当前受限 -> 重置后立即发第一轮；上一轮正常完成后，
          下一轮等到下一次额度窗口重置时刻再发；上一轮撞限 -> 重置后立即续发。
  asap  ：额度可用就发。上一轮结束（完成/撞限）后只要额度可用就立刻进入下一轮，
          受限时等待重置后立即发。

用法：
  python codex_auto_trigger.py                 # 启动网页控制台（127.0.0.1:8765）并打开浏览器
  python codex_auto_trigger.py --no-browser    # 只启动服务
  python codex_auto_trigger.py --port 8765
  python codex_auto_trigger.py --engine <job>  # 内部使用：后台引擎进程
"""
import base64
import ctypes
import datetime
import json
import os
import random
import re
import socket
import sqlite3
import string
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socketserver


class FastThreadingHTTPServer(ThreadingHTTPServer):
    """跳过 HTTPServer.server_bind 里的 socket.getfqdn(host) 反向解析。

    Windows 上对 127.0.0.1 做反向 DNS 经常卡 5~10 秒，导致双击后窗口迟迟不出来；
    本地服务不需要主机名，直接固定成 127.0.0.1。
    """
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = "127.0.0.1"
        self.server_port = port


ROOT = Path(__file__).resolve().parent
JOBS_DIR = ROOT / "jobs"
RUNS_DIR = ROOT / "runs"
LOGS_DIR = ROOT / "logs"
UI_FILE = ROOT / "ui.html"

CODEX_HOME = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
THREADS_DB = CODEX_HOME / "state_5.sqlite"
DEFAULT_CODEX_EXE = (
    r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1218.6710.0_x64__2p2nqsd0c76g0"
    r"\app\resources\codex.exe"
)
USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"

POLL_S = 10                # 引擎轮询间隔（秒）
POLL_TIGHT_S = 0.4         # 临近重置点时的细粒度轮询
RESET_BUFFER_S = 60        # 重置点后缓冲 60 秒（1 分钟）再发，给额度恢复/网络预检留时间
DEFAULT_MESSAGE = "继续"
MAX_TRIGGERS = 50
MAX_THREADS_PER_JOB = 30
PRECHECK_LEAD_S = 300      # 触发前 5 分钟开始检测 Codex 连通性
NET_FRESH_S = 45           # 触发时：最近 45 秒内检测通过就直接发送
NET_RETRY_SLEEP_S = 4      # 预检未通过/等待网络时的轮询间隔
NET_CHECK_TIMEOUT_S = 4.5  # 单次连通性检测超时
NET_CHECK_ATTEMPTS = 2     # 单次判定连续失败次数
BUSY_RETRY_S = 45          # 对话被其它 Codex 进程占用且队列投递也失败时，多久后重试 resume
QUEUE_TIMEOUT_S = 25       # codex queue 投递消息超时
ERR_RETRY_BASE_S = 60      # 其它非额度错误自动重试的基础间隔（60→120→240→300 封顶，不消耗次数）
ERR_RETRY_MAX_S = 300
UNKNOWN_GRACE_S = 600      # 额度接口一直不可用时，等多久就直接尝试发送（盲发兜底）
BLIND_WINDOW_S = 5 * 3600  # 拿不到额度信息且撞限时，按 5 小时窗口估算下次重试
# 说明：网络不通时不设放弃时间——持续检测并只在日本节点间循环切换，直到 Codex 连通才发送；要中止请手动点“停止”
CREATE_LOCK = threading.Lock()   # 串行化“冲突检查 + 建任务 + 起引擎”，防止并发双击/AI 并发请求建出重复任务

LIMIT_MARKERS = (
    "usage_limit_exceeded",
    "hit your usage limit",
    "usage limit reached",
    "rate_limit_exceeded",
    "rate limit reached",
    "too many requests",
    "quota exceeded",
)

TERMINAL = ("done", "done_limited", "error", "stopped")


# ============================================================ 基础工具
def now_local():
    return datetime.datetime.now().astimezone()


def ts(dt=None):
    return (dt or now_local()).strftime("%Y-%m-%d %H:%M:%S %z")


def iso_local(dt):
    return dt.astimezone().isoformat(timespec="seconds")


def epoch_to_iso(ep):
    return datetime.datetime.fromtimestamp(ep).astimezone().isoformat(timespec="seconds")


def fmt_hms(ep):
    d = datetime.datetime.fromtimestamp(ep).astimezone()
    n = now_local()
    if d.date() == n.date():
        return d.strftime("%H:%M:%S")
    return d.strftime("%m-%d %H:%M:%S")


def pid_alive(pid):
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        if k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return code.value == STILL_ACTIVE
        return False
    finally:
        k32.CloseHandle(h)


def read_text(p, limit=None):
    try:
        data = Path(p).read_bytes()
    except OSError:
        return ""
    if limit:
        data = data[-limit:]
    return data.decode("utf-8", "ignore")


def read_json(p):
    last = None
    for _ in range(4):
        try:
            return json.loads(Path(p).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except Exception as e:  # 文件正被写入/替换时短暂重试
            last = e
            time.sleep(0.04)
    return None


def write_json_atomic(p, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    last = None
    for _ in range(10):
        try:
            os.replace(tmp, p)
            return
        except PermissionError as e:  # 读方短暂占用目标文件（Windows），重试
            last = e
            time.sleep(0.03)
    try:
        tmp.unlink(missing_ok=True)
    except Exception:
        pass
    if last:
        raise last


def codex_exe():
    env = os.environ.get("CODEX_EXE")
    if env and Path(env).exists():
        return env
    if Path(DEFAULT_CODEX_EXE).exists():
        return DEFAULT_CODEX_EXE
    # 兜底：在 WindowsApps 下搜索
    base = Path(r"C:\Program Files\WindowsApps")
    try:
        for d in base.glob("OpenAI.Codex_*"):
            c = d / "app" / "resources" / "codex.exe"
            if c.exists():
                return str(c)
    except Exception:
        pass
    return DEFAULT_CODEX_EXE


# ============================================================ 额度
def load_auth():
    return json.loads((CODEX_HOME / "auth.json").read_text(encoding="utf-8"))


def access_token_expired(auth):
    try:
        p = auth["tokens"]["access_token"].split(".")[1]
        p += "=" * (-len(p) % 4)
        exp = json.loads(base64.urlsafe_b64decode(p))["exp"]
        return time.time() > exp - 120
    except Exception:
        return False


def get_usage():
    """Return (usage_dict, error_str). usage_dict is None on failure."""
    try:
        auth = load_auth()
        tokens = auth["tokens"]
        headers = {
            "Authorization": "Bearer " + tokens["access_token"],
            "ChatGPT-Account-Id": tokens.get("account_id", ""),
            "Accept": "application/json",
            "User-Agent": "Codex/0.180.0-alpha.5.1",
        }
        req = urllib.request.Request(USAGE_URL, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            usage = json.loads(r.read().decode("utf-8", "ignore"))
        return usage, None
    except Exception as e:
        return None, repr(e)[:300]


def _frmt(epoch):
    if not epoch:
        return None
    return datetime.datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def describe_usage(usage):
    if not usage:
        return None
    rl = usage.get("rate_limit") or {}
    pw = rl.get("primary_window") or {}
    sw = rl.get("secondary_window") or {}
    out = {
        "allowed": rl.get("allowed"),
        "limit_reached": rl.get("limit_reached"),
        "primary_used_percent": pw.get("used_percent"),
        "primary_reset_at": _frmt(pw.get("reset_at")),
        "primary_reset_after_seconds": pw.get("reset_after_seconds"),
        "secondary_used_percent": sw.get("used_percent"),
        "secondary_reset_at": _frmt(sw.get("reset_at")),
    }
    mu = usage.get("model_usage") or {}
    for v in mu.values():
        out["model_available"] = v.get("available")
        out["model_available_at"] = v.get("available_at")
    return out


def quota_state(usage):
    """额度三态：ok / blocked / unknown。

    blocked 必须有明确信号（limit_reached 或某个窗口 used_percent>=100）；
    allowed=false 但窗口都没满时视为 unknown（接口抖动/临时限制），短间隔重试，
    不能误当作“限额满”去死等几小时 reset_at。
    """
    rl = (usage or {}).get("rate_limit") or {}
    pw = rl.get("primary_window") or {}
    sw = rl.get("secondary_window") or {}
    allowed = rl.get("allowed")
    if allowed is True:
        return "ok"
    if rl.get("limit_reached") or (pw.get("used_percent") or 0) >= 100 or (sw.get("used_percent") or 0) >= 100:
        return "blocked"
    if allowed is False:
        return "unknown"
    return "ok"


def quota_blocked(usage):
    return quota_state(usage) == "blocked"


def blocking_reset_epoch(usage):
    rl = (usage or {}).get("rate_limit") or {}
    pw = rl.get("primary_window") or {}
    sw = rl.get("secondary_window") or {}
    if (pw.get("used_percent") or 0) >= 100 and pw.get("reset_at"):
        return pw["reset_at"], "5小时窗口"
    if (sw.get("used_percent") or 0) >= 100 and sw.get("reset_at"):
        return sw["reset_at"], "周额度"
    if pw.get("reset_at"):
        return pw["reset_at"], "5小时窗口"
    if sw.get("reset_at"):
        return sw["reset_at"], "周额度"
    return None, "未知"


def window_reset_epoch(usage):
    """下一次额度窗口重置时刻（用于 reset 节奏的下一轮）。"""
    rl = (usage or {}).get("rate_limit") or {}
    pw = rl.get("primary_window") or {}
    sw = rl.get("secondary_window") or {}
    if pw.get("reset_at"):
        return pw["reset_at"], "5小时窗口"
    if sw.get("reset_at"):
        return sw["reset_at"], "周额度"
    return None, "未知"


def ensure_token():
    try:
        auth = load_auth()
    except Exception:
        return
    if access_token_expired(auth):
        try:
            subprocess.run([codex_exe(), "login", "status"], capture_output=True, timeout=60)
            time.sleep(1.0)
        except Exception:
            pass


# ============================================================ Codex 连通性预检 + SakuraCat 节点切换
# SakuraCat 使用 Mihomo(Clash.Meta) 内核，本地有控制接口（随机端口，无鉴权）：
#   GET  /proxies/GLOBAL  -> {"now": 当前节点, "all": [节点...]}
#   PUT  /proxies/GLOBAL  {"name": "节点名"}  -> 204，立即切换出站节点
_OPENER_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_MIHOMO = {"port": None, "at": 0.0}
NON_NODE_TYPES = ("Selector", "URLTest", "Fallback", "LoadBalance", "Direct", "Reject",
                  "RejectDrop", "Pass", "Compatible", "Dns")


def _http_json(url, method="GET", payload=None, timeout=5, opener=None, headers=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    op = opener or urllib.request.build_opener()
    with op.open(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "ignore")


def check_codex_net(attempts=NET_CHECK_ATTEMPTS, timeout=NET_CHECK_TIMEOUT_S):
    """检测 Codex 后端（chatgpt.com 用量接口）是否连通。返回 (ok, detail)。"""
    last = ""
    for _ in range(max(1, int(attempts))):
        t0 = time.time()
        try:
            auth = load_auth()
            tokens = auth["tokens"]
            headers = {
                "Authorization": "Bearer " + tokens["access_token"],
                "ChatGPT-Account-Id": tokens.get("account_id", ""),
                "Accept": "application/json",
                "User-Agent": "Codex/0.180.0-alpha.5.1",
            }
            req = urllib.request.Request(USAGE_URL, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "ignore")
                dt = (time.time() - t0) * 1000
                if r.status == 200 and "rate_limit" in raw:
                    return True, "Codex 已连通（%.0f ms）" % dt
                last = "HTTP %s 响应异常" % r.status
        except urllib.error.HTTPError as e:
            dt = (time.time() - t0) * 1000
            # 401/403 说明网络本身是通的，只是登录态问题，换节点没用
            if e.code in (401, 403):
                return True, "Codex 网络已连通（HTTP %s，登录态可能过期）" % e.code
            last = "HTTP %s（%.0f ms）" % (e.code, dt)
        except Exception as e:
            dt = (time.time() - t0) * 1000
            last = "%s（%.0f ms）" % (str(e)[:90] or type(e).__name__, dt)
        time.sleep(0.3)
    return False, last or "无法连接"


def _listening_ports_with_names():
    """返回本机正在监听的 [(port, 进程名小写)]，用于寻找 SakuraCat 控制端口。"""
    import csv
    import io as _io
    ports = []
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True,
                             timeout=8, creationflags=0x08000000).stdout
        text = out.decode("mbcs", "ignore")
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
                try:
                    port = int(parts[1].rsplit(":", 1)[1])
                    pid = int(parts[4])
                except Exception:
                    continue
                if port > 0:
                    ports.append((port, pid))
    except Exception:
        return []
    names = {}
    try:
        tl = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True,
                            timeout=8, creationflags=0x08000000).stdout.decode("mbcs", "ignore")
        for row in csv.reader(_io.StringIO(tl)):
            if len(row) >= 2:
                try:
                    names[int(row[1])] = row[0].lower()
                except Exception:
                    pass
    except Exception:
        pass
    return [(p, names.get(pid, "")) for p, pid in ports]


def _probe_mihomo(port, timeout=0.5):
    try:
        st, body = _http_json("http://127.0.0.1:%d/version" % port, timeout=timeout, opener=_OPENER_NO_PROXY)
        if st != 200:
            return False
        d = json.loads(body)
        return isinstance(d, dict) and "version" in d and ("meta" in d or "premium" in d)
    except Exception:
        return False


def find_mihomo_port(force=False):
    """找到 SakuraCat/Mihomo 的本地控制端口（缓存 20 秒）。"""
    now = time.time()
    if not force and _MIHOMO["port"] and now - _MIHOMO["at"] < 20:
        return _MIHOMO["port"]
    cand = []
    all_ports = _listening_ports_with_names()
    for port, name in all_ports:
        if any(k in name for k in ("vortex", "sakura", "mihomo", "clash", "core")):
            if port not in cand:
                cand.append(port)
    for port, _name in all_ports:
        if port not in cand and port not in (135, 139, 445, 8765):
            cand.append(port)
    for port in cand:
        if _probe_mihomo(port):
            _MIHOMO.update({"port": port, "at": now})
            return port
    _MIHOMO.update({"port": None, "at": now})
    return None


def mihomo_selector(port):
    """返回 (选择组名, 当前节点, 全部可选节点名列表)。"""
    mode = None
    try:
        st, body = _http_json("http://127.0.0.1:%d/configs" % port, timeout=3, opener=_OPENER_NO_PROXY)
        mode = (json.loads(body) or {}).get("mode")
    except Exception:
        pass
    groups = ["GLOBAL"] if mode in (None, "global", "Global") else ["节点选择", "Proxy", "代理", "GLOBAL"]
    st, body = _http_json("http://127.0.0.1:%d/proxies" % port, timeout=4, opener=_OPENER_NO_PROXY)
    allp = (json.loads(body) or {}).get("proxies") or {}
    for gname in groups:
        g = allp.get(gname)
        if not isinstance(g, dict) or g.get("type") != "Selector":
            continue
        cur = g.get("now") or ""
        names = []
        for n in (g.get("all") or []):
            t = (allp.get(n) or {}).get("type")
            if t in NON_NODE_TYPES:
                continue
            names.append(n)
        return gname, cur, names
    return None, None, []


def is_japan_node(name):
    """只有日本节点允许被自动切换选中。"""
    n = name or ""
    return ("日本" in n) or ("🇯🇵" in n)


def order_node_candidates(nodes, current):
    """可切换节点：仅日本节点（排除当前节点），按列表顺序逐个尝试。"""
    return [n for n in nodes if n != current and is_japan_node(n)]


def mihomo_switch(port, group, name):
    url = "http://127.0.0.1:%d/proxies/%s" % (port, urllib.parse.quote(group))
    try:
        st, _ = _http_json(url, method="PUT", payload={"name": name}, timeout=5, opener=_OPENER_NO_PROXY)
        return st in (200, 204)
    except urllib.error.HTTPError as e:
        return e.code in (200, 204)
    except Exception:
        return False


def _net_state(job):
    net = job.get("net")
    if not isinstance(net, dict):
        net = {}
        job["net"] = net
    return net


def _net_reset(net, target):
    net.clear()
    net.update({"for_target": target, "ok": False, "at": 0.0, "node": "", "detail": "等待检测",
                "tried": [], "attempts": 0, "msg": "准备预检", "last_event_at": 0.0})
    return net


def _net_event(job, net, level, text, force=False):
    now = time.time()
    if force or now - float(net.get("last_event_at") or 0) > 15:
        net["last_event_at"] = now
        add_event(job, level, text)


def precheck_step(job, target, now=None, at_fire=False):
    """做一轮 Codex 连通性检测；不通则通过 SakuraCat 控制接口切换节点并复测。结果写入 job['net']。"""
    now = time.time() if now is None else now
    net = _net_state(job)
    if net.get("for_target") != target:
        _net_reset(net, target)
    # 当前代理状态（拿不到也不影响连通性判断，只是没法切节点）
    port = find_mihomo_port()
    gname = cur = None
    nodes = []
    if port:
        try:
            gname, cur, nodes = mihomo_selector(port)
        except Exception:
            gname, cur, nodes = None, None, []
    ok, detail = check_codex_net()
    net["at"] = time.time()
    net["detail"] = detail
    if ok:
        if not net.get("ok"):
            _net_event(job, net, "info", "触发前预检通过：%s%s" % (
                detail, ("（当前节点：%s）" % cur) if cur else ""), force=True)
        net.update({"ok": True, "node": cur or "", "msg": "已连通", "detail": detail})
        return net
    net["ok"] = False
    if not port or not gname or not nodes:
        net["msg"] = "Codex 不通，且没找到 SakuraCat 控制接口"
        _net_event(job, net, "warn", "触发前预检失败：%s；未找到 SakuraCat 控制接口（请确认 SakuraCat 正在运行）" % detail)
        return net
    tried = list(net.get("tried") or [])
    order = order_node_candidates(nodes, cur)
    if not order:
        net["msg"] = "没有可用的日本节点可切换"
        _net_event(job, net, "warn", "触发前预检：Codex 不通（%s），且没有可切换的日本节点（只在日本节点中切换）" % detail)
        return net
    nxt = None
    for n in order:
        if n not in tried:
            nxt = n
            break
    if nxt is None:
        # 日本节点都试过一轮：清空重来，持续检测切换直到连通
        tried = []
        nxt = order[0]
    if not mihomo_switch(port, gname, nxt):
        net["msg"] = "切换节点失败（%s）" % nxt
        _net_event(job, net, "warn", "触发前预检：Codex 不通（%s），切换日本节点「%s」失败，稍后重试" % (detail, nxt))
        return net
    tried.append(nxt)
    net["tried"] = tried
    net["attempts"] = int(net.get("attempts") or 0) + 1
    net["node"] = nxt
    net["msg"] = "已切换到日本节点「%s」，复测中" % nxt
    _net_event(job, net, "warn", "触发前预检：Codex 不通（%s），当前节点「%s」→ 已切换到日本节点「%s」，复测中" % (
        detail, cur or "?", nxt), force=True)
    time.sleep(0.6)
    ok2, detail2 = check_codex_net()
    net["at"] = time.time()
    net["detail"] = detail2
    net["ok"] = ok2
    if ok2:
        net["msg"] = "已连通（日本节点：%s）" % nxt
        _net_event(job, net, "info", "触发前预检：切换到日本节点「%s」后 Codex 已连通（%s）" % (nxt, detail2), force=True)
    else:
        net["msg"] = "日本节点「%s」仍不通，继续切换" % nxt
    return net


# ============================================================ 对话列表
def clean_cwd(cwd):
    c = (cwd or "").strip()
    if c.startswith("\\\\?\\"):
        c = c[4:]
    return c


def pretty_name(row):
    name = (row.get("name") or "").strip()
    if name:
        return name
    txt = (row.get("title") or row.get("preview") or "").strip()
    lines = [l.strip("# ").strip() for l in txt.splitlines() if l.strip()]
    for l in lines:
        if l.lower().startswith("files mentioned by the user"):
            continue
        if l:
            return l
    return "(未命名对话)"


_THREAD_ROWS_CACHE = {"at": 0.0, "rows": None}


def fetch_thread_rows():
    """读取用户对话列表；Codex 正在写库时短暂重试，全部失败则退回上次成功结果。"""
    uri = "file:" + str(THREADS_DB).replace("\\", "/") + "?mode=ro"
    last_err = None
    for attempt in range(3):
        con = None
        try:
            con = sqlite3.connect(uri, uri=True, timeout=3)
            con.row_factory = sqlite3.Row
            cur = con.execute(
                "SELECT id, name, title, preview, cwd, updated_at, tokens_used, recency_at, "
                "created_at, model, reasoning_effort FROM threads "
                "WHERE archived = 0 AND thread_source = 'user' "
                "ORDER BY COALESCE(recency_at, updated_at) DESC LIMIT 500"
            )
            rows = [dict(r) for r in cur.fetchall()]
            _THREAD_ROWS_CACHE.update({"at": time.time(), "rows": rows})
            return rows
        except Exception as e:
            last_err = e
            time.sleep(0.25 * (attempt + 1))
        finally:
            try:
                if con is not None:
                    con.close()
            except Exception:
                pass
    if _THREAD_ROWS_CACHE["rows"] is not None:
        return _THREAD_ROWS_CACHE["rows"]
    raise last_err


def rel_time(epoch):
    try:
        delta = time.time() - float(epoch)
    except Exception:
        return ""
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return "%d 分钟前" % int(delta // 60)
    if delta < 86400:
        return "%d 小时前" % int(delta // 3600)
    if delta < 86400 * 30:
        return "%d 天前" % int(delta // 86400)
    return "%d 个月前" % int(delta // (86400 * 30))


def thread_view(row):
    cwd = clean_cwd(row.get("cwd"))
    prev = (row.get("preview") or "").strip().replace("\r", " ").replace("\n", " ")
    if len(prev) > 110:
        prev = prev[:110] + "…"
    return {
        "id": row["id"],
        "name": pretty_name(row),
        "preview": prev,
        "cwd": cwd,
        "cwd_short": cwd.replace("\\", "/").rstrip("/").split("/")[-1] if cwd else "",
        "updated": iso_local(datetime.datetime.fromtimestamp(int(row.get("updated_at") or 0)).astimezone()),
        "updated_rel": rel_time(row.get("updated_at")),
        "model": row.get("model") or "",
    }


# ============================================================ 日志判定
def queue_thread_message(thread_id, message):
    """把消息插入 Codex 会话的消息队列（该对话被桌面端/其它会话占用时用）。

    实测 Codex 的 queue 命令只写 ~/.codex/queue_1.sqlite 的队列，不抢线程写锁；
    占用该对话的会话（比如 Codex 桌面端）会在当前回合结束后自动消费并执行队列里的消息。
    返回 (ok, detail, queue_id)。
    """
    try:
        cmd = [codex_exe(), "queue", "--thread=" + str(thread_id), "--message=" + str(message)]
        r = subprocess.run(cmd, capture_output=True, timeout=QUEUE_TIMEOUT_S,
                           creationflags=0x08000000, cwd=str(ROOT))
        out = ((r.stdout or b"").decode("utf-8", "ignore") + "\n" +
               (r.stderr or b"").decode("utf-8", "ignore")).strip()
        m = re.search(r"Queued message (\S+) for thread", out)
        if r.returncode == 0 and m:
            return True, "已插入该对话的消息队列（消息 %s）" % m.group(1), m.group(1)
        return False, ("queue 失败(exit %s)：%s" % (r.returncode, out.replace("\n", " | ")[:200])), ""
    except Exception as e:
        return False, "queue 异常：%r" % (e,), ""


def classify_log(log_p, err_p):
    """返回 (outcome, detail): outcome in completed/limited/error。

    以最后一次出现的标记为准：中间有重连告警、最后 turn.completed 的算完成；
    额度标记出现在完成之后才算撞限；两者皆无则归为非额度异常。
    """
    txt = read_text(log_p) + "\n" + read_text(err_p)
    norm = txt.lower().replace(" ", "")
    # 同一个对话同一时刻只允许一个 Codex 进程写入：桌面端正在跑这个对话时，
    # CLI resume 会被核心直接拒绝（thread-store conflict / already has an active writer）。
    # 这不是真正的失败，等占用结束重试即可，不能当“异常”把任务停掉。
    if ("alreadyhasanactivewriter" in norm) or ("thread-storeconflict" in norm):
        return "busy", "对话正被其它 Codex 进程占用（thread-store conflict / already has an active writer，通常是 Codex 桌面端正在运行该对话）"
    pos_c = norm.rfind('"turn.completed"')
    pos_l = -1
    for m in LIMIT_MARKERS:
        pos_l = max(pos_l, norm.rfind(m.replace(" ", "")))
    failed = ('"turn.failed"' in norm) or ('"type":"error"' in norm)
    if pos_c != -1 and pos_c > pos_l:
        return "completed", "本轮 turn.completed"
    if pos_l != -1:
        return "limited", "日志出现额度上限标记"
    if pos_c != -1:
        return "completed", "本轮 turn.completed"
    if failed:
        return "error", "turn.failed / error（非额度原因）"
    tail = (txt[-300:] or "").strip().replace("\r", "").replace("\n", " | ")
    if not tail:
        return "error", "进程退出但无任何输出（可能是 codex 启动失败）"
    return "error", "进程退出但日志没有完成/额度标记；tail=" + tail[:200]


# ============================================================ 调度决策（纯函数，便于测试）
def decide_thread(t, cfg, usage, now_epoch):
    """
    返回 dict:
      {"action": "fire"}
      {"action": "wait", "target": epoch|None, "target_kind": "reset"|"window"|"retry"|None, "detail": str}
      {"action": "terminal", "status": "done"|"done_limited"|"error", "detail": str}
      {"action": "skip"}             # 正在运行、已终态或已停止
    """
    N = int(cfg.get("triggers") or 1)
    mode = cfg.get("mode") or "reset"
    wait_first = bool(cfg.get("wait_first_reset"))

    if t.get("pid") or t.get("dry_until") is not None:
        return {"action": "skip"}
    if t.get("status") in TERMINAL:
        return {"action": "skip"}

    # ---------- 已完成全部触发次数：判定终态
    if int(t.get("rounds_sent") or 0) >= N:
        le = t.get("last_exit")
        if le == "error":
            return {"action": "terminal", "status": "error",
                    "detail": t.get("last_detail") or "运行异常（非额度原因）"}
        if le == "limited":
            return {"action": "terminal", "status": "done_limited",
                    "detail": "已用完 %d 次触发；最后一次因额度上限结束" % N}
        return {"action": "terminal", "status": "done",
                "detail": "已完成，共触发 %d 次%s" % (
                    t.get("rounds_sent"), "（最后一次通过消息队列投递到占用会话）" if le == "queued" else "")}

    # 上一轮没发出去：对话被其它 Codex 进程占用（通常是 Codex 桌面端正在手动运行该对话）。
    # 不消耗触发次数，也不依赖额度接口；每隔 BUSY_RETRY_S 秒重试，直到成功发出。
    if t.get("last_exit") == "busy":
        b_tgt = t.get("target_epoch")
        b_kind = t.get("target_kind")
        if b_kind == "busy" and b_tgt:
            if now_epoch >= b_tgt:
                return {"action": "fire"}
            return {"action": "wait", "target": b_tgt, "target_kind": "busy",
                    "detail": "对话正被其它 Codex 进程占用，%s 自动重试发送（第 %s 次）" % (
                        fmt_hms(b_tgt), int(t.get("busy_retries") or 0) + 1)}
        return {"action": "wait", "target": now_epoch + BUSY_RETRY_S, "target_kind": "busy",
                "detail": "对话正被其它 Codex 进程占用（如桌面端正在运行该对话），%d 秒后自动重试（不消耗触发次数）" % BUSY_RETRY_S}

    # 上一轮异常（非额度原因）：不让任务停，退避后自动重试（不消耗触发次数）
    if t.get("last_exit") == "error":
        e_tgt = t.get("target_epoch")
        e_kind = t.get("target_kind")
        if e_kind == "error_retry" and e_tgt:
            if now_epoch >= e_tgt:
                return {"action": "fire"}
            return {"action": "wait", "target": e_tgt, "target_kind": "error_retry",
                    "detail": "上一轮异常（%s），%s 自动重试发送（第 %s 次）" % (
                        (t.get("last_detail") or "未知错误")[:60], fmt_hms(e_tgt),
                        int(t.get("error_retries") or 0))}
        n = max(1, int(t.get("error_retries") or 0))
        delay = min(ERR_RETRY_MAX_S, ERR_RETRY_BASE_S * (2 ** min(3, n - 1)))
        return {"action": "wait", "target": now_epoch + delay, "target_kind": "error_retry",
                "detail": "上一轮异常（非额度原因）：%s；%d 秒后自动重试（不消耗触发次数）" % (
                    (t.get("last_detail") or "未知错误")[:80], delay)}

    # ---------- 还没到触发次数
    tgt = t.get("target_epoch")
    kind = t.get("target_kind")
    scheduled = bool(tgt) and kind in ("window", "reset")

    if usage is None:
        # 额度接口暂时不可用（常见于代理节点不稳）：保留已排定的触发时刻，不要丢计划
        if scheduled:
            if now_epoch >= tgt:
                return {"action": "fire"}
            return {"action": "wait", "target": tgt, "target_kind": kind,
                    "detail": "额度接口暂不可用（网络/代理不稳），仍将在 %s 触发" % fmt_hms(tgt)}
        # 盲发兜底：接口一直拿不到额度，也不能永远不触发
        if t.get("last_exit") == "limited":
            base = float(t.get("finished_epoch") or now_epoch)
            fire_at = base + BLIND_WINDOW_S + RESET_BUFFER_S
            if now_epoch >= fire_at:
                return {"action": "fire"}
            return {"action": "wait", "target": fire_at, "target_kind": "reset",
                    "detail": "撞到额度上限但额度接口不可用；按 5 小时窗口估算，%s 再试" % fmt_hms(fire_at)}
        us = t.get("unknown_since")
        if us and now_epoch - float(us) >= UNKNOWN_GRACE_S:
            return {"action": "fire"}
        if us:
            return {"action": "wait", "target": None, "target_kind": None,
                    "detail": "额度接口暂不可用，已等待 %d 秒；持续 %d 分钟仍拿不到额度就直接尝试发送" % (
                        max(0, int(now_epoch - float(us))), UNKNOWN_GRACE_S // 60)}
        return {"action": "wait", "target": None, "target_kind": None,
                "detail": "额度接口暂不可用，稍后自动重试"}

    qstate = quota_state(usage)
    blocked = qstate == "blocked"

    def wait_quota():
        ep, which = blocking_reset_epoch(usage)
        if ep is None:
            return {"action": "wait", "target": None, "target_kind": None,
                    "detail": "额度受限，等待恢复"}
        fire_at = ep + RESET_BUFFER_S
        if fire_at <= now_epoch:
            # 重置点已过但接口仍显示受限：短间隔重试
            return {"action": "wait", "target": now_epoch + 3, "target_kind": "retry",
                    "detail": "已过重置点，等待额度接口恢复可用"}
        return {"action": "wait", "target": fire_at, "target_kind": "reset",
                "detail": "额度受限（%s 已满），%s 重置，1 分钟后立即触发" % (which, fmt_hms(ep))}

    # 接口说不可用，但没有任何窗口满 -> 临时抖动/限流，短间隔重试而不是死等重置
    if qstate == "unknown":
        if scheduled and now_epoch < tgt - 2:
            # 已排定未来触发时刻：保留它，避免被 now+12 的临时等待覆盖后丢失/抖动
            return {"action": "wait", "target": tgt, "target_kind": kind,
                    "detail": "额度接口临时不可用（未到上限），仍按 %s 触发" % fmt_hms(tgt)}
        return {"action": "wait", "target": now_epoch + 12, "target_kind": "retry",
                "detail": "额度接口暂不可用（未到上限，疑似临时限制），12 秒后重试"}

    rounds = int(t.get("rounds_sent") or 0)

    # 第一轮（固定规则：等到下一个额度重置点后 1 分钟触发）
    if rounds == 0:
        if blocked:
            if scheduled and now_epoch >= tgt:
                ep, _which = blocking_reset_epoch(usage)
                if ep and ep + RESET_BUFFER_S > now_epoch:
                    return {"action": "wait", "target": ep + RESET_BUFFER_S, "target_kind": "reset",
                            "detail": "额度受限，等到 %s 重置后 1 分钟触发" % fmt_hms(ep)}
                return {"action": "wait", "target": now_epoch + 3, "target_kind": "retry",
                        "detail": "已过重置点，等待额度接口恢复可用"}
            return wait_quota()
        if mode == "reset" and wait_first:
            # 已排定目标：到点就发。不能因为重置后接口的 reset_at 滚到下一个窗口而错过这一轮
            if scheduled:
                if now_epoch >= tgt:
                    return {"action": "fire"}
                return {"action": "wait", "target": tgt, "target_kind": kind,
                        "detail": "等待额度重置后 1 分钟（%s）触发第 1 次" % fmt_hms(tgt)}
            ep, _which = window_reset_epoch(usage)
            if ep and ep + RESET_BUFFER_S > now_epoch:
                return {"action": "wait", "target": ep + RESET_BUFFER_S, "target_kind": "window",
                        "detail": "等待下一次额度重置（%s）后 1 分钟触发第 1 次" % fmt_hms(ep)}
        return {"action": "fire"}

    prev = t.get("last_exit")

    # 上一轮撞限：等到重置点后 1 分钟续发（即使接口提前恢复可用，也等到点再发）
    if prev == "limited":
        if scheduled:
            if now_epoch >= tgt:
                if blocked:
                    return wait_quota()
                return {"action": "fire"}
            return {"action": "wait", "target": tgt, "target_kind": kind,
                    "detail": "上一轮撞限；等到 %s 触发下一次" % fmt_hms(tgt)}
        if blocked:
            return wait_quota()
        ep, _which = window_reset_epoch(usage)
        if ep and ep + RESET_BUFFER_S > now_epoch:
            return {"action": "wait", "target": ep + RESET_BUFFER_S, "target_kind": "window",
                    "detail": "上一轮撞限；等到重置点 %s 后 1 分钟触发下一次" % fmt_hms(ep)}
        return {"action": "fire"}

    # 旧任务的 asap 节奏（新任务不再产生）
    if mode == "asap":
        if blocked:
            return wait_quota()
        return {"action": "fire"}

    # reset 节奏：等下一次额度窗口重置后 1 分钟
    if blocked:
        return wait_quota()
    if scheduled:
        if now_epoch >= tgt:
            return {"action": "fire"}
        return {"action": "wait", "target": tgt, "target_kind": kind,
                "detail": "上一轮已完成；等到 %s 触发下一次" % fmt_hms(tgt)}
    ep, _which = window_reset_epoch(usage)
    if ep is None:
        return {"action": "fire"}
    if now_epoch >= ep + RESET_BUFFER_S:
        return {"action": "fire"}
    return {"action": "wait", "target": ep + RESET_BUFFER_S, "target_kind": "window",
            "detail": "上一轮已完成；等待下一次额度重置（%s）后 1 分钟触发" % fmt_hms(ep)}


# ============================================================ 任务（job）管理
def job_path(job_id):
    return JOBS_DIR / (job_id + ".json")


def stop_path(job_id):
    return JOBS_DIR / (job_id + ".stop")


def load_job(job_id):
    return read_json(job_path(job_id))


def save_job(job):
    write_json_atomic(job_path(job["id"]), job)


def safe_slug(s, n=24):
    keep = []
    for ch in s:
        if ch.isalnum() or ch in "-_":
            keep.append(ch)
        else:
            keep.append("_")
    out = "".join(keep)[:n].strip("_")
    return out or "thread"


def add_event(job, level, text):
    ev = {"at": ts(), "level": level, "text": text}
    job.setdefault("events", []).append(ev)
    if len(job["events"]) > 200:
        job["events"] = job["events"][-200:]
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOGS_DIR / (job["id"] + ".engine.log"), "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass


def new_job_id():
    dt = now_local().strftime("%m%d-%H%M%S")
    rnd = "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(4))
    return "job-%s-%s" % (dt, rnd)


def make_job(cfg):
    """cfg already validated: message, triggers, mode, wait_first_reset, threads[{id,name,cwd,prompt}]."""
    jid = new_job_id()
    job = {
        "id": jid,
        "created_at": ts(),
        "status": "active",
        "engine_pid": None,
        "heartbeat_at": None,
        "config": cfg,
        "usage": None,
        "usage_error": None,
        "next_wake_at": None,
        "events": [],
        "threads": {},
    }
    for th in cfg["threads"]:
        tid = th["id"]
        job["threads"][tid] = {
            "id": tid,
            "name": th.get("name") or tid,
            "short": (th.get("name") or tid)[:26],
            "cwd": th.get("cwd") or "",
            "prompt": (th.get("prompt") or cfg["message"]).strip() or cfg["message"],
            "rounds_sent": 0,
            "status": "waiting",
            "detail": "等待开始",
            "pid": None,
            "round": None,
            "log": None,
            "err": None,
            "launched_at": None,
            "finished_at": None,
            "last_exit": None,
            "last_detail": None,
            "target_at": None,
            "target_epoch": None,
            "target_kind": None,
        }
    return job


def spawn_engine(job_id):
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    logf = open(LOGS_DIR / (job_id + ".engine.log"), "ab")
    proc = subprocess.Popen(
        [sys.executable, "-u", str(Path(__file__).resolve()), "--engine", job_id],
        cwd=str(ROOT),
        stdin=subprocess.DEVNULL,
        stdout=logf,
        stderr=subprocess.STDOUT,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
        env=env,
    )
    logf.close()
    return proc.pid


def job_effectively_active(job):
    if job.get("status") != "active":
        return False
    pid = job.get("engine_pid")
    if pid:
        return pid_alive(pid)
    # 刚创建还没写入 pid：视为启动中
    return True


# ============================================================ 发送
def fire_thread(job, tid):
    cfg = job["config"]
    t = job["threads"][tid]
    k = int(t["rounds_sent"]) + 1
    run_dir = RUNS_DIR / job["id"]
    run_dir.mkdir(parents=True, exist_ok=True)
    base = "%s_%s_r%d" % (safe_slug(t["name"], 18), tid[:8], k)
    log_p = str(run_dir / (base + ".jsonl"))
    err_p = str(run_dir / (base + ".stderr.log"))
    prompt = (t.get("prompt") or cfg.get("message") or DEFAULT_MESSAGE).strip()

    if cfg.get("dry_run"):
        outcomes = job.setdefault("_dry_outcomes", list(cfg.get("dry_outcomes") or ["completed"]))
        outcome = outcomes.pop(0) if outcomes else "completed"
        t.update({
            "round": k, "rounds_sent": k, "status": "running", "pid": None,
            "dry_until": time.time() + float(cfg.get("dry_run_seconds", 2)),
            "dry_outcome": outcome, "launched_at": ts(), "finished_at": None,
            "last_exit": None, "last_detail": None,
            "target_at": None, "target_epoch": None, "target_kind": None,
            "log": log_p, "err": err_p,
        })
        add_event(job, "info", "[演练] 第 %d/%d 次触发 -> %s" % (k, cfg["triggers"], t["short"]))
        return True

    cwd = t.get("cwd") or ""
    if not cwd or not Path(cwd).exists():
        fallback = str(Path.home())
        add_event(job, "warn", "%s 的工作目录不存在（%s），改用 %s" % (t["short"], cwd, fallback))
        cwd = fallback

    # 注意：token 刷新在引擎循环里统一做（避免一批对话逐个触发时重复等待 login status）
    exe = codex_exe()
    args = [
        exe, "exec", "resume",
        "--dangerously-bypass-approvals-and-sandbox",
        "--skip-git-repo-check",
        "--json",
        tid, prompt,
    ]
    try:
        (run_dir / (base + ".cmd.txt")).write_text(
            " ".join('"%s"' % a if (" " in a or not a) else a for a in args[1:]),
            encoding="utf-8",
        )
        env = os.environ.copy()
        env["CODEX_HOME"] = str(CODEX_HOME)
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        out_f = open(log_p, "wb")
        err_f = open(err_p, "wb")
        p = subprocess.Popen(
            args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out_f, stderr=err_f,
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            close_fds=True, env=env,
        )
        out_f.close()
        err_f.close()
    except Exception as e:
        t.update({
            "round": k, "rounds_sent": k, "status": "error", "pid": None,
            "last_exit": "error", "last_detail": "启动失败: " + repr(e)[:200],
            "finished_at": ts(), "target_at": None, "target_epoch": None, "target_kind": None,
        })
        add_event(job, "error", "%s 第 %d 次触发失败：%s" % (t["short"], k, repr(e)[:160]))
        return False

    t.update({
        "round": k, "rounds_sent": k, "status": "running", "pid": p.pid,
        "launched_at": ts(), "finished_at": None, "last_exit": None, "last_detail": None,
        "target_at": None, "target_epoch": None, "target_kind": None,
        "log": log_p, "err": err_p,
    })
    add_event(job, "info", "第 %d/%d 次触发 -> %s（pid %s）" % (k, cfg["triggers"], t["short"], p.pid))
    return True


# ============================================================ 后台引擎
def interruptible_sleep(job_id, seconds):
    """长等待拆成 0.5 秒小段，用户点“停止”时几乎立刻生效。"""
    end = time.time() + max(0.0, seconds)
    while True:
        remaining = end - time.time()
        if remaining <= 0:
            return
        if stop_path(job_id).exists():
            return
        time.sleep(min(0.5, remaining))


def lock_file_path(job_id):
    return JOBS_DIR / (job_id + ".engine.lock")


def acquire_engine_lock(job_id):
    """同一任务只允许一个引擎进程（避免手动恢复/自动恢复时双发消息）。"""
    import msvcrt

    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    f = open(lock_file_path(job_id), "a+b")
    try:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        return f
    except OSError:
        try:
            f.close()
        except Exception:
            pass
        return None


def release_engine_lock(f):
    try:
        import msvcrt

        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    except Exception:
        pass
    try:
        f.close()
    except Exception:
        pass


def engine_loop(job_id):
    lock = acquire_engine_lock(job_id)
    if lock is None:
        # 已有同任务的引擎在跑：安静退出
        return 0
    try:
        return _engine_main(job_id)
    finally:
        release_engine_lock(lock)


def _engine_main(job_id):
    job = load_job(job_id)
    if not job:
        return 1
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    previous_pid = job.get("engine_pid")
    resumed = bool(previous_pid) and int(previous_pid) != os.getpid()
    job["engine_pid"] = os.getpid()
    job["heartbeat_at"] = ts()
    job["heartbeat_epoch"] = time.time()
    add_event(job, "info", "%s（pid %s），共 %d 个对话、每个触发 %d 次、节奏=%s%s" % (
        "引擎已恢复运行" if resumed else "引擎已启动",
        os.getpid(), len(job["threads"]), job["config"]["triggers"],
        "按额度重置" if job["config"].get("mode") == "reset" else "额度可用即触发",
        "（演练模式）" if job["config"].get("dry_run") else "",
    ))
    save_job(job)

    last_token_check = 0.0
    while True:
        try:
            if stop_path(job_id).exists():
                job["status"] = "stopped"
                for t in job["threads"].values():
                    if t.get("status") not in ("done", "done_limited", "error"):
                        t["status"] = "stopped"
                        t["detail"] = "已被手动停止，未完成全部触发"
                        t["target_at"] = None
                        t["target_epoch"] = None
                        t["target_kind"] = None
                job["next_wake_at"] = None
                add_event(job, "warn", "已停止自动触发（已启动的 Codex 任务不会被终止，仍会继续运行）")
                save_job(job)
                return 0

            now = time.time()
            changed = False

            # 定期检查 token 是否过期
            if now - last_token_check > 60:
                last_token_check = now
                try:
                    if access_token_expired(load_auth()):
                        ensure_token()
                except Exception:
                    pass

            # ---------- 收割已结束的进程 / 演练任务
            for tid, t in job["threads"].items():
                if t.get("dry_until") is not None:
                    if now >= float(t["dry_until"]):
                        outcome = t.pop("dry_outcome", "completed") or "completed"
                        t.pop("dry_until", None)
                        t["finished_at"] = ts()
                        t["finished_epoch"] = time.time()
                        t["last_exit"] = outcome
                        t["last_detail"] = {"completed": "演练：正常完成", "limited": "演练：撞限",
                                            "error": "演练：异常"}.get(outcome, outcome)
                        if outcome == "limited" and not job.get("usage"):
                            # 额度接口不可用时的盲发撞限：不消耗次数
                            t["rounds_sent"] = max(0, int(t.get("rounds_sent") or 0) - 1)
                        lvl = "info" if outcome == "completed" else "warn"
                        add_event(job, lvl, "%s 第 %s 轮结束：%s" % (
                            t["short"], t.get("round"),
                            {"completed": "正常完成", "limited": "撞到额度上限", "error": "异常（非额度原因）"}.get(outcome, outcome)))
                        changed = True
                    continue
                pid = t.get("pid")
                if pid and not pid_alive(pid):
                    outcome, detail = classify_log(t["log"], t["err"])
                    t["pid"] = None
                    t["finished_at"] = ts()
                    t["finished_epoch"] = time.time()
                    t["last_detail"] = detail
                    if outcome == "busy":
                        # 对话被其它 Codex 会话占用（如桌面端正在运行它）：直接把消息插进该对话的消息队列，
                        # 占用它的会话会在当前回合结束后自动消费并执行这条消息。
                        prompt = t.get("prompt") or job["config"].get("message") or DEFAULT_MESSAGE
                        q_ok, q_detail, qid = queue_thread_message(tid, prompt)
                        if q_ok:
                            t["last_exit"] = "queued"
                            t["queue_id"] = qid
                            t["queued_at"] = ts()
                            t["error_retries"] = 0
                            t["busy_retries"] = 0
                            add_event(job, "info", "%s 正被其它 Codex 进程占用（桌面端在运行）→ 已把本条消息插入该对话的消息队列 %s，占用它的会话会自动执行" % (t["short"], qid))
                        else:
                            t["last_exit"] = "busy"
                            t["rounds_sent"] = max(0, int(t.get("rounds_sent") or 0) - 1)
                            t["busy_retries"] = int(t.get("busy_retries") or 0) + 1
                            add_event(job, "warn", "%s 第 %s 轮结束：对话被其它 Codex 进程占用，队列投递也失败（%s）；不消耗次数，稍后自动重试" % (t["short"], t.get("round"), q_detail))
                    else:
                        t["last_exit"] = outcome
                        if outcome == "error":
                            # 任何非额度错误都不再让任务停下：不算一次触发，按退避间隔自动重试
                            t["rounds_sent"] = max(0, int(t.get("rounds_sent") or 0) - 1)
                            t["error_retries"] = int(t.get("error_retries") or 0) + 1
                        else:
                            t["error_retries"] = 0
                            if outcome == "limited" and not job.get("usage"):
                                # 额度接口不可用时的盲发撞限：不消耗次数，之后按 5 小时窗口估算再试
                                t["rounds_sent"] = max(0, int(t.get("rounds_sent") or 0) - 1)
                        lvl = "info" if outcome == "completed" else "warn"
                        add_event(job, lvl, "%s 第 %s 轮结束：%s" % (
                            t["short"], t.get("round"),
                            {"completed": "正常完成", "limited": "撞到额度上限",
                             "error": "异常（非额度原因，不消耗次数，稍后自动重试）"}.get(outcome, outcome)))
                    changed = True

            # ---------- 查询额度
            usage, uerr = get_usage()
            if usage is not None:
                job["usage"] = describe_usage(usage)
                job["usage_error"] = None
            else:
                job["usage_error"] = uerr

            # ---------- 逐个对话决策
            earliest_target = None
            earliest_trigger = None      # 真正要发送的触发时刻（用于提前 5 分钟预检）
            now = time.time()
            for tid, t in job["threads"].items():
                # 记录“额度接口不可用”的起始时刻（用于盲发兜底）；恢复后清空
                if usage is None:
                    if t.get("status") not in TERMINAL and not t.get("pid") and t.get("dry_until") is None:
                        if not t.get("unknown_since"):
                            t["unknown_since"] = now
                else:
                    if t.get("unknown_since"):
                        t["unknown_since"] = None
                res = decide_thread(t, job["config"], usage, now)
                act = res["action"]
                if act == "skip":
                    continue
                if act == "fire":
                    # 触发前沿：确认 Codex 连通（必要时自动切换 SakuraCat 节点），不通就先不发
                    now2 = time.time()
                    net = _net_state(job)
                    tgt = t.get("target_epoch") or round(now2, 0)
                    need = (net.get("for_target") != tgt or not net.get("ok")
                            or now2 - float(net.get("at") or 0) > NET_FRESH_S)
                    if need:
                        if net.get("for_target") != tgt:
                            _net_reset(net, tgt)
                        precheck_step(job, tgt, now2, at_fire=True)
                        changed = True
                    if net.get("ok"):
                        if fire_thread(job, tid):
                            changed = True
                    else:
                        # 网络未就绪：不发送、也不推到下一轮重置；持续检测并在日本节点间循环切换，直到连通才发
                        t["status"] = "waiting_net"
                        t["detail"] = "触发前检测：Codex 暂不可达（%s），正在仅在日本节点中自动切换并持续检测，连通后才发送…" % (
                            net.get("msg") or net.get("detail") or "")
                        t["target_at"] = None
                        retry_at = now2 + NET_RETRY_SLEEP_S
                        if earliest_target is None or retry_at < earliest_target:
                            earliest_target = retry_at
                        changed = True
                    continue
                if act == "terminal":
                    t["status"] = res["status"]
                    t["detail"] = res["detail"]
                    t["target_at"] = None
                    t["target_epoch"] = None
                    t["target_kind"] = None
                    add_event(job, "info" if res["status"] == "done" else "warn",
                              "%s %s" % (t["short"], res["detail"]))
                    changed = True
                    continue
                # wait
                tgt = res.get("target")
                kind = res.get("target_kind")
                t["target_epoch"] = tgt
                t["target_kind"] = kind
                t["target_at"] = epoch_to_iso(tgt) if tgt else None
                t["detail"] = res.get("detail") or "等待中"
                new_status = ("waiting_busy" if kind == "busy"
                              else "waiting_error" if kind == "error_retry"
                              else "waiting_reset" if kind in ("window", "reset", "retry")
                              else "waiting_quota")
                if t.get("status") != new_status:
                    changed = True
                t["status"] = new_status
                if tgt is not None:
                    earliest_target = tgt if earliest_target is None else min(earliest_target, tgt)
                    if kind in ("window", "reset") and tgt > now - 1:
                        earliest_trigger = tgt if earliest_trigger is None else min(earliest_trigger, tgt)

            # ---------- 判断是否全部结束（都已是终态）
            statuses = [t.get("status") for t in job["threads"].values()]
            if all(s in TERMINAL for s in statuses):
                job["status"] = "done"
                job["next_wake_at"] = None
                add_event(job, "info", "全部对话已结束本轮自动触发")
                save_job(job)
                return 0

            # ---------- 触发前 5 分钟：Codex 连通性预检（不通则自动切换 SakuraCat 节点）
            precheck_active = False
            now3 = time.time()
            net = _net_state(job)
            if earliest_trigger is not None and earliest_trigger - now3 <= PRECHECK_LEAD_S:
                if net.get("for_target") != earliest_trigger:
                    _net_reset(net, earliest_trigger)
                    add_event(job, "info", "进入触发前 5 分钟预检：开始检测 Codex 连通性（触发时间 %s）" % fmt_hms(earliest_trigger))
                    changed = True
                fresh_ok = bool(net.get("ok")) and (now3 - float(net.get("at") or 0) <= NET_FRESH_S)
                if not fresh_ok:
                    precheck_step(job, earliest_trigger, now3)
                    changed = True
                    precheck_active = True

            job["heartbeat_at"] = ts()
            job["heartbeat_epoch"] = time.time()
            if earliest_target is not None:
                job["next_wake_at"] = epoch_to_iso(earliest_target)
                sleep_s = earliest_target - time.time()
                if sleep_s <= 0:
                    sleep_s = POLL_TIGHT_S
                else:
                    sleep_s = min(POLL_S, max(POLL_TIGHT_S, sleep_s))
            else:
                job["next_wake_at"] = None
                sleep_s = POLL_S
            if precheck_active:
                sleep_s = min(sleep_s, NET_RETRY_SLEEP_S)
            save_job(job)
            interruptible_sleep(job_id, max(0.2, sleep_s))
        except Exception as e:  # 引擎不能因为单次异常退出
            try:
                add_event(job, "error", "引擎循环异常：%r" % (e,))
                save_job(job)
            except Exception:
                pass
            time.sleep(5)


# ============================================================ HTTP 服务
USAGE_CACHE = {"at": 0.0, "usage": None, "err": None}


def cached_usage(max_age=5.0):
    now = time.time()
    if now - USAGE_CACHE["at"] < max_age and USAGE_CACHE["usage"] is not None:
        return USAGE_CACHE["usage"], USAGE_CACHE["err"]
    usage, err = get_usage()
    if usage is not None:
        USAGE_CACHE.update({"at": now, "usage": usage, "err": None})
        return usage, None
    USAGE_CACHE.update({"at": now, "usage": None, "err": err})
    return None, err


class Handler(BaseHTTPRequestHandler):
    server_version = "CodexAutoTrigger/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ---------- helpers
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _read_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # ---------- GET
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        qs = urllib.parse.parse_qs(u.query)
        try:
            if path in ("/", "/index.html"):
                data = UI_FILE.read_bytes() if UI_FILE.exists() else b"<h1>ui.html missing</h1>"
                self._send(200, data, "text/html; charset=utf-8")
                return
            if path == "/api/ping":
                self._json({"ok": True, "app": "codex-auto-trigger", "now": ts()})
                return
            if path in ("/favicon.ico", "/icon.ico", "/icon.png", "/apple-touch-icon.png"):
                # 桌面窗口的任务栏/标题栏图标 + 页面 favicon
                f = ROOT / ("icon.png" if path in ("/icon.png", "/apple-touch-icon.png") else "icon.ico")
                if f.exists():
                    self._send(200, f.read_bytes(),
                               "image/png" if f.suffix.lower() == ".png" else "image/x-icon")
                else:
                    self._send(204, b"", "image/x-icon")
                return
            if path == "/api/threads":
                self._handle_threads(qs)
                return
            if path == "/api/usage":
                usage, err = cached_usage(2.0)
                self._json({"ok": usage is not None, "usage": describe_usage(usage), "error": err,
                            "now": ts(), "now_epoch": time.time()})
                return
            if path == "/api/jobs":
                self._json({"ok": True, "jobs": self._jobs_view(), "now": ts(), "now_epoch": time.time()})
                return
            self._json({"ok": False, "error": "not found"}, 404)
        except Exception as e:
            self._json({"ok": False, "error": repr(e)}, 500)

    def _handle_threads(self, qs):
        q = (qs.get("q") or [""])[0].strip().lower()
        limit = int((qs.get("limit") or ["120"])[0])
        rows = fetch_thread_rows()
        total = len(rows)
        out = []
        for r in rows:
            v = thread_view(r)
            if q:
                hay = (v["name"] + " " + v["preview"] + " " + v["id"] + " " + v["cwd"]).lower()
                if q not in hay:
                    continue
            out.append(v)
            if len(out) >= limit:
                break
        self._json({"ok": True, "threads": out, "total": total, "matched": len(out)})

    def _jobs_view(self):
        jobs = []
        if JOBS_DIR.exists():
            for p in sorted(JOBS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
                j = read_json(p)
                if not isinstance(j, dict) or "id" not in j:
                    continue
                j.pop("_dry_outcomes", None)
                j["stop_requested"] = stop_path(j["id"]).exists()
                alive = bool(j.get("engine_pid")) and pid_alive(j.get("engine_pid"))
                j["engine_alive"] = alive
                j["has_error"] = any((t or {}).get("status") == "error"
                                     for t in (j.get("threads") or {}).values())
                try:
                    hb = float(j.get("heartbeat_epoch") or 0)
                    j["heartbeat_age_s"] = round(max(0.0, time.time() - hb), 1) if hb else None
                except Exception:
                    j["heartbeat_age_s"] = None
                if j.get("status") == "active" and not j.get("engine_pid"):
                    j["engine_starting"] = True
                jobs.append(j)
        return jobs

    # ---------- POST
    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        body = self._read_json()
        try:
            if path == "/api/jobs":
                self._create_job(body)
                return
            if path.startswith("/api/jobs/"):
                parts = path.strip("/").split("/")
                # /api/jobs/<id>/stop | /api/jobs/<id>/delete
                if len(parts) == 4:
                    jid, action = parts[2], parts[3]
                    if action == "stop":
                        self._stop_job(jid)
                        return
                    if action == "delete":
                        self._delete_job(jid)
                        return
                    if action == "resume":
                        self._resume_job(jid)
                        return
            if path == "/api/shutdown":
                self._json({"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            self._json({"ok": False, "error": "not found"}, 404)
        except Exception as e:
            self._json({"ok": False, "error": repr(e)}, 500)

    # ---------- job actions
    def _create_job(self, body):
        message = str(body.get("message") or DEFAULT_MESSAGE).strip() or DEFAULT_MESSAGE
        if len(message) > 4000:
            self._json({"ok": False, "error": "发送内容过长（最多 4000 字）"}, 400)
            return
        try:
            triggers = int(body.get("triggers") or 1)
        except Exception:
            self._json({"ok": False, "error": "触发次数必须是 1-%d 的整数" % MAX_TRIGGERS}, 400)
            return
        if not (1 <= triggers <= MAX_TRIGGERS):
            self._json({"ok": False, "error": "触发次数必须在 1-%d 之间" % MAX_TRIGGERS}, 400)
            return
        # 规则固定为：每一轮都在额度重置点（重置后 2 秒）立即发送，共 N 轮。
        # 不再接受其他节奏（旧接口字段忽略），避免误设置；旧任务仍按其已保存的 config 运行。
        mode = "reset"
        wait_first = True
        req_threads = body.get("threads") or []
        if not isinstance(req_threads, list) or not req_threads:
            self._json({"ok": False, "error": "请至少选择一个对话"}, 400)
            return
        if len(req_threads) > MAX_THREADS_PER_JOB:
            self._json({"ok": False, "error": "一次最多选择 %d 个对话" % MAX_THREADS_PER_JOB}, 400)
            return

        rows = {r["id"]: r for r in fetch_thread_rows()}
        threads = []
        seen = set()
        for item in req_threads:
            if isinstance(item, str):
                tid, prompt = item, ""
            elif isinstance(item, dict):
                tid, prompt = item.get("id"), str(item.get("prompt") or "").strip()
            else:
                continue
            if not tid or tid in seen:
                continue
            row = rows.get(tid)
            if not row:
                self._json({"ok": False, "error": "找不到对话：%s" % tid}, 400)
                return
            seen.add(tid)
            threads.append({
                "id": tid,
                "name": pretty_name(row),
                "cwd": clean_cwd(row.get("cwd")),
                "prompt": prompt or message,
            })
        if not threads:
            self._json({"ok": False, "error": "请至少选择一个有效对话"}, 400)
            return

        cfg = {
            "message": message,
            "triggers": triggers,
            "mode": mode,
            "wait_first_reset": wait_first,
            "threads": threads,
        }
        if body.get("dry_run"):
            cfg["dry_run"] = True
            if isinstance(body.get("dry_outcomes"), list):
                cfg["dry_outcomes"] = body["dry_outcomes"]
            if body.get("dry_run_seconds"):
                cfg["dry_run_seconds"] = body["dry_run_seconds"]

        # 检查冲突 → 落盘 → 起引擎 三步放进同一把锁，避免并发请求同时通过检查
        with CREATE_LOCK:
            for j in self._jobs_view():
                if j.get("status") == "active":
                    busy = set(j.get("threads", {}).keys()) & seen
                    if busy:
                        names = "、".join((j["threads"][b].get("short") or b) for b in busy)
                        self._json({"ok": False, "error": "这些对话正在另一个任务中自动触发：%s。请先停止该任务。" % names}, 409)
                        return

            job = make_job(cfg)
            add_event(job, "info", "任务已创建：%d 个对话，每个触发 %d 次，节奏=%s%s" % (
                len(threads), triggers,
                "按额度重置" if mode == "reset" else "额度可用即触发",
                "（演练模式）" if cfg.get("dry_run") else "",
            ))
            save_job(job)
            try:
                pid = spawn_engine(job["id"])
            except Exception as e:
                job["status"] = "error"
                add_event(job, "error", "启动后台引擎失败：%r" % (e,))
                save_job(job)
                self._json({"ok": False, "error": "启动后台引擎失败：%r" % (e,)}, 500)
                return
        self._json({"ok": True, "job_id": job["id"], "engine_pid": pid})

    def _resume_job(self, jid):
        """引擎意外退出（崩溃/被杀/重启）后，从已保存的状态继续跑。"""
        with CREATE_LOCK:
            job = load_job(jid)
            if not job:
                self._json({"ok": False, "error": "任务不存在"}, 404)
                return
            if job.get("status") != "active":
                self._json({"ok": False, "error": "任务已结束（%s），无需恢复" % job.get("status")}, 409)
                return
            if stop_path(jid).exists():
                self._json({"ok": False, "error": "该任务已请求停止，请改用“停止/清除”"}, 409)
                return
            pid = job.get("engine_pid")
            if pid and pid_alive(pid):
                self._json({"ok": True, "already": True, "engine_pid": pid})
                return
            try:
                newpid = spawn_engine(jid)
            except Exception as e:
                self._json({"ok": False, "error": "启动后台引擎失败：%r" % (e,)}, 500)
                return
        self._json({"ok": True, "engine_pid": newpid})

    def _stop_job(self, jid):
        job = load_job(jid)
        if not job:
            self._json({"ok": False, "error": "任务不存在"}, 404)
            return
        alive = bool(job.get("engine_pid")) and pid_alive(job.get("engine_pid"))
        if not alive and job.get("status") == "active":
            # 引擎已不在：直接标记停止
            job["status"] = "stopped"
            for t in job.get("threads", {}).values():
                if t.get("status") not in ("done", "done_limited", "error"):
                    t["status"] = "stopped"
                    t["detail"] = "已被手动停止"
                    t["target_at"] = None
                    t["target_epoch"] = None
                    t["target_kind"] = None
            add_event(job, "warn", "已停止（引擎此前已退出）")
            save_job(job)
            self._json({"ok": True, "stopped": True})
            return
        try:
            stop_path(jid).write_text(ts(), encoding="utf-8")
        except Exception as e:
            self._json({"ok": False, "error": repr(e)}, 500)
            return
        self._json({"ok": True, "stopping": True})

    def _delete_job(self, jid):
        job = load_job(jid)
        if not job:
            self._json({"ok": False, "error": "任务不存在"}, 404)
            return
        alive = bool(job.get("engine_pid")) and pid_alive(job.get("engine_pid"))
        if alive and job.get("status") == "active":
            self._json({"ok": False, "error": "任务仍在运行，请先停止后再删除"}, 409)
            return
        try:
            job_path(jid).unlink(missing_ok=True)
            stop_path(jid).unlink(missing_ok=True)
            try:
                lock_file_path(jid).unlink(missing_ok=True)
            except Exception:
                pass  # 引擎锁文件被占用时留在原地，不影响下次创建
        except Exception as e:
            self._json({"ok": False, "error": repr(e)}, 500)
            return
        self._json({"ok": True})


# ============================================================ 入口
def port_open(port, timeout=0.12):
    """快速判断本地端口是否有程序在监听。

    Windows 上对未监听端口发 HTTP 请求（urllib）经常要等 1 秒才失败，
    启动时探测 6~8 个端口就会无谓地慢好几秒；先用短超时 TCP 连接筛一遍。
    """
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def is_our_server(port):
    if not port_open(port):
        return False
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/ping" % port, timeout=1.0) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
            return bool(d.get("ok")) and d.get("app") == "codex-auto-trigger"
    except Exception:
        return False


def auto_resume_orphans():
    """面板启动时：把“状态还是 active 但引擎已不在”的任务重新拉起来（引擎自带单实例锁，不会重复跑）。"""
    resumed = []
    try:
        if not JOBS_DIR.exists():
            return resumed
        for p in JOBS_DIR.glob("*.json"):
            j = read_json(p)
            if not isinstance(j, dict) or "id" not in j:
                continue
            if j.get("status") != "active":
                continue
            jid = j["id"]
            if stop_path(jid).exists():
                continue
            pid = j.get("engine_pid")
            if pid and pid_alive(pid):
                continue
            try:
                spawn_engine(jid)
                resumed.append(jid)
            except Exception:
                pass
    except Exception:
        pass
    return resumed


def main():
    args = sys.argv[1:]
    if "--engine" in args:
        i = args.index("--engine")
        jid = args[i + 1] if len(args) > i + 1 else ""
        if not jid:
            print("missing job id")
            return 2
        return engine_loop(jid)

    port = 8765
    if "--port" in args:
        try:
            port = int(args[args.index("--port") + 1])
        except Exception:
            pass
    no_browser = "--no-browser" in args

    # 已有服务在跑：直接打开浏览器
    for p in range(port, port + 6):
        if is_our_server(p):
            url = "http://127.0.0.1:%d/" % p
            print("控制台已在运行：" + url)
            if not no_browser:
                webbrowser.open(url)
            return 0

    httpd = None
    bound_port = None
    for p in range(port, port + 10):
        try:
            httpd = FastThreadingHTTPServer(("127.0.0.1", p), Handler)
            httpd.daemon_threads = True
            bound_port = p
            break
        except OSError:
            continue
    if httpd is None:
        print("没有可用端口（%d-%d）" % (port, port + 9))
        return 1

    url = "http://127.0.0.1:%d/" % bound_port
    print("Codex 自动触发控制台: " + url)
    resumed = auto_resume_orphans()
    if resumed:
        print("已自动恢复 %d 个未完成任务的后台引擎：%s" % (len(resumed), ", ".join(resumed)))
    print("按 Ctrl+C 停止面板服务（后台已启动的触发引擎不受影响）。")
    if not no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            httpd.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
