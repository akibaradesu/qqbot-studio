import datetime
import hashlib
import hmac
import importlib
import json
import os
import re
import subprocess
import sys
import threading
import urllib.parse
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import bot as botmod  # noqa: E402

ENV_FILE = os.path.join(HERE, ".env")
APIS_FILE = os.path.join(HERE, "apis.json")
PERSONAS_DIR = os.path.join(HERE, "personas")
PERSONAS_INDEX = os.path.join(PERSONAS_DIR, "personas.json")
QUOTA_FILE = os.path.join(HERE, "quota.json")
CHAT_LOG_FILE = os.path.join(HERE, "chat_log.jsonl")
TZ = ZoneInfo("Asia/Shanghai")

ADMIN_PORT = int(os.environ.get("ADMIN_PORT", "6100"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
COOKIE_NAME = "qqbot_admin_sess"
SESSION_TTL = 7 * 86400

TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def read_env_map() -> dict[str, str]:
    kv: dict[str, str] = {}
    if not os.path.exists(ENV_FILE):
        return kv
    with open(ENV_FILE, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                kv[k] = v
    return kv


def get_admin_password() -> str:
    return read_env_map().get("ADMIN_PASSWORD") or ADMIN_PASSWORD


def sign_session(exp_ts: int, secret: str) -> str:
    payload = str(exp_ts)
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session(token: str, secret: str) -> bool:
    if not token or not secret or "." not in token:
        return False
    payload, sig = token.split(".", 1)
    try:
        exp_ts = int(payload)
    except ValueError:
        return False
    if exp_ts < int(datetime.datetime.now(TZ).timestamp()):
        return False
    expected = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def mask_key(k: str) -> str:
    k = (k or "").strip()
    if not k:
        return "未配置"
    if len(k) <= 12:
        return "***"
    return f"{k[:6]}...{k[-4:]}"


def run_cmd(args: list[str], timeout: int = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or p.stderr or "").strip()
    except Exception as e:
        return 1, str(e)


def read_json_safe(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json_atomic(path: str, data, mode: int | None = None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def read_chat_logs(
    log_type: str = "all", uid: str = "", q: str = "", limit: int = 150, bot_id: str = "", group_id: str = ""
) -> list[dict]:
    items: list[dict] = []
    if os.path.exists(CHAT_LOG_FILE):
        try:
            with open(CHAT_LOG_FILE, "r", encoding="utf-8") as f:
                lines = f.readlines()[-1200:]
            for ln in lines:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    items.append(json.loads(ln))
                except Exception:
                    continue
        except Exception:
            pass

    filtered = []
    q_low = q.strip().lower()
    for it in reversed(items):
        if bot_id and (it.get("bot_id") or "default") != bot_id:
            continue
        if group_id and (it.get("group_id") or "") != group_id:
            continue
        t = it.get("type", "")
        if log_type == "qa" and t not in ("mention", "bot_reply", "vision", "error"):
            continue
        if log_type == "meme" and t not in ("meme_steal", "meme_send"):
            continue
        if log_type == "error" and t != "error":
            continue
        if uid and str(it.get("uid", "")) != uid:
            continue
        if q_low:
            hay = f"{it.get('name', '')} {it.get('text', '')} {it.get('model', '')} {it.get('persona', '')}".lower()
            if q_low not in hay:
                continue
        filtered.append(it)
        if len(filtered) >= limit:
            break
    return filtered


def list_personas_with_text() -> list[dict]:
    idx = read_json_safe(PERSONAS_INDEX, {"personas": []})
    out = []
    for p in idx.get("personas", []):
        pid = p.get("id")
        if not pid:
            continue
        ppath = os.path.join(PERSONAS_DIR, f"{pid}.txt")
        text = ""
        if os.path.exists(ppath):
            with open(ppath, "r", encoding="utf-8") as f:
                text = f.read()
        profile_text = botmod.load_persona_profile_text(pid)
        out.append({**p, "text": text, "profile_text": profile_text})
    return out


def resolve_context(bot_id: str = "default", group_id: str = "") -> tuple[dict, list[dict], dict, dict, str, dict]:
    cfg = botmod.load_apis_config()
    bots = botmod.load_bots_config()
    bcfg = next((b for b in bots if b.get("id") == bot_id), bots[0])
    bid = bcfg.get("id", "default")
    sboxes = botmod.load_sandboxes_config()
    gid = str(group_id or bcfg.get("group_id") or "").strip()
    skey = f"{bid}:{gid}"
    sb = sboxes.get(skey)
    if not sb:
        sb = next((s for s in sboxes.values() if s.get("bot_id") == bid), None)
        if sb:
            gid = str(sb.get("group_id") or gid)
            skey = f"{bid}:{gid}"
        else:
            sb = botmod._sandbox_defaults(cfg, bcfg, gid)
    return cfg, bots, bcfg, sboxes, skey, sb


LOGIN_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>QQBot Studio · 登录</title>
<style>
  *{box-sizing:border-box}
  body{margin:0;min-height:100vh;display:grid;place-items:center;background:radial-gradient(circle at 20% 20%,#dbeafe 0%,#f8fafc 45%,#ede9fe 100%);color:#0f172a;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
  .card{width:min(400px,92vw);background:rgba(255,255,255,.92);backdrop-filter:blur(12px);border:1px solid #e2e8f0;border-radius:20px;padding:34px 30px;box-shadow:0 20px 50px rgba(15,23,42,.08)}
  .logo{width:46px;height:46px;border-radius:14px;background:linear-gradient(135deg,#2563eb,#7c3aed);display:grid;place-items:center;color:#fff;font-size:22px;font-weight:800;margin-bottom:16px;box-shadow:0 8px 20px rgba(37,99,235,.25)}
  h1{margin:0 0 6px;font-size:22px;font-weight:700;letter-spacing:-.3px}
  p{margin:0 0 22px;color:#64748b;font-size:13px}
  label{display:block;font-size:12px;font-weight:600;color:#475569;margin-bottom:6px}
  input{width:100%;padding:12px 14px;border-radius:11px;border:1px solid #cbd5e1;background:#f8fafc;color:#0f172a;font-size:15px;margin-bottom:16px;outline:none;transition:all .15s}
  input:focus{border-color:#2563eb;background:#fff;box-shadow:0 0 0 4px rgba(37,99,235,.12)}
  button{width:100%;padding:12px;border:0;border-radius:11px;background:linear-gradient(135deg,#2563eb,#1d4ed8);color:#fff;font-size:15px;font-weight:600;cursor:pointer;box-shadow:0 6px 16px rgba(37,99,235,.26);transition:transform .1s,box-shadow .15s}
  button:hover{box-shadow:0 8px 22px rgba(37,99,235,.34)}
  button:active{transform:translateY(1px)}
  .err{color:#b91c1c;background:#fef2f2;border:1px solid #fecaca;padding:9px 12px;border-radius:10px;font-size:13px;margin-bottom:14px}
</style>
</head>
<body>
<form class="card" method="post" action="/login">
  <div class="logo">Q</div>
  <h1>QQBot Studio</h1>
  <p>多 Bot · 多群独立沙箱管理控制台（free-e2micro）</p>
  {ERR}
  <label>管理员密码</label>
  <input type="password" name="password" placeholder="输入管理密码..." autofocus required>
  <button type="submit">进入控制台</button>
</form>
</body>
</html>"""


DASHBOARD_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>QQBot Studio · 管理后台</title>
<style>
  :root{
    --bg:#f8fafc;--card:#ffffff;--surface:#f1f5f9;--border:#e2e8f0;--border-strong:#cbd5e1;
    --text:#0f172a;--text-2:#334155;--muted:#64748b;
    --primary:#2563eb;--primary-h:#1d4ed8;--primary-soft:#eff6ff;
    --ok:#10b981;--ok-soft:#ecfdf5;--ok-text:#047857;
    --warn:#f59e0b;--warn-soft:#fffbeb;--warn-text:#b45309;
    --bad:#ef4444;--bad-soft:#fef2f2;--bad-text:#b91c1c;
    --purp:#7c3aed;--purp-soft:#f5f3ff;--purp-text:#6d28d9;
    --radius:14px;--shadow:0 1px 2px rgba(15,23,42,.04),0 4px 14px rgba(15,23,42,.03);
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;line-height:1.55;-webkit-font-smoothing:antialiased}
  .app{display:flex;min-height:100vh}

  /* Sidebar */
  .sidebar{width:252px;flex-shrink:0;background:#ffffff;border-right:1px solid var(--border);display:flex;flex-direction:column;position:sticky;top:0;height:100vh;z-index:30;transition:transform .2s}
  .sb-brand{padding:18px 18px 14px;display:flex;align-items:center;gap:11px;border-bottom:1px solid #f1f5f9}
  .sb-logo{width:34px;height:34px;border-radius:10px;background:linear-gradient(135deg,#2563eb,#7c3aed);color:#fff;display:grid;place-items:center;font-weight:800;font-size:16px;box-shadow:0 4px 12px rgba(37,99,235,.25)}
  .sb-title{font-size:15px;font-weight:700;letter-spacing:-.2px}
  .sb-sub{font-size:11px;color:var(--muted);display:flex;align-items:center;gap:5px}
  .dot{width:7px;height:7px;border-radius:50%;display:inline-block;background:#94a3b8}
  .dot.ok{background:var(--ok);box-shadow:0 0 0 3px rgba(16,185,129,.2)}
  .dot.bad{background:var(--bad);box-shadow:0 0 0 3px rgba(239,68,68,.2)}

  .sb-ctx{padding:12px 14px;background:#f8fafc;border-bottom:1px solid var(--border)}
  .sb-ctx-lbl{font-size:11px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.4px;margin-bottom:5px;display:flex;justify-content:space-between;align-items:center}
  .sb-ctx select{width:100%;padding:7px 9px;border-radius:9px;border:1px solid var(--border-strong);background:#fff;color:var(--text);font-size:12.5px;font-weight:600;margin-bottom:8px;outline:none;cursor:pointer}
  .sb-ctx select:focus{border-color:var(--primary);box-shadow:0 0 0 3px rgba(37,99,235,.1)}
  .sb-ctx select:last-child{margin-bottom:0}

  .sb-nav{flex:1;overflow-y:auto;padding:12px 10px}
  .nav-group{font-size:11px;font-weight:700;color:#94a3b8;padding:10px 10px 4px;letter-spacing:.4px}
  .nav-item{width:100%;display:flex;align-items:center;gap:10px;padding:9px 12px;border:0;border-radius:10px;background:transparent;color:var(--text-2);font-size:13.5px;font-weight:500;cursor:pointer;text-align:left;transition:all .14s;margin-bottom:2px}
  .nav-item svg{width:17px;height:17px;flex-shrink:0;opacity:.75}
  .nav-item:hover{background:#f1f5f9;color:var(--text)}
  .nav-item.active{background:var(--primary-soft);color:var(--primary);font-weight:600}
  .nav-item.active svg{opacity:1;color:var(--primary)}
  .nav-pill{margin-left:auto;font-size:11px;padding:1px 7px;border-radius:999px;background:#f1f5f9;color:var(--muted);font-weight:600}
  .nav-item.active .nav-pill{background:#dbeafe;color:var(--primary)}

  .sb-foot{padding:12px;border-top:1px solid var(--border);display:grid;grid-template-columns:1fr 1fr;gap:6px;background:#fcfdff}
  .sb-foot a,.sb-foot button{font-size:12px;padding:6px 8px;text-align:center;border-radius:8px;border:1px solid var(--border);background:#fff;color:var(--text-2);text-decoration:none;cursor:pointer;font-weight:500}
  .sb-foot a:hover,.sb-foot button:hover{background:#f1f5f9;border-color:var(--border-strong)}

  /* Main Area */
  .content{flex:1;min-width:0;display:flex;flex-direction:column}
  .topbar{height:60px;background:rgba(255,255,255,.88);backdrop-filter:blur(10px);border-bottom:1px solid var(--border);padding:0 24px;display:flex;align-items:center;justify-content:space-between;gap:12px;position:sticky;top:0;z-index:20}
  .tb-left{display:flex;align-items:center;gap:10px;min-width:0}
  .menu-btn{display:none;padding:6px 10px;border-radius:8px;border:1px solid var(--border);background:#fff;cursor:pointer}
  .page-title{font-size:16px;font-weight:700;margin:0;white-space:nowrap}
  .ctx-crumb{font-size:12px;color:var(--muted);background:#f1f5f9;padding:3px 10px;border-radius:999px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:340px}
  .tb-right{display:flex;align-items:center;gap:8px;flex-shrink:0}

  .main-wrap{max-width:1240px;width:100%;margin:0 auto;padding:22px 24px 56px}
  .panel{display:none;animation:fadeIn .18s ease}.panel.active{display:block}
  @keyframes fadeIn{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}

  /* Components */
  .card{background:var(--card);border:1px solid var(--border);border-radius:var(--radius);padding:20px;margin-bottom:18px;box-shadow:var(--shadow)}
  .card-hd{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:14px;flex-wrap:wrap}
  .card-hd h2{margin:0;font-size:15.5px;font-weight:700;color:var(--text)}
  .card-sub{font-size:12.5px;color:var(--muted);margin-top:2px}

  .kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:14px;margin-bottom:18px}
  .kpi{background:#fff;border:1px solid var(--border);border-radius:var(--radius);padding:16px 18px;box-shadow:var(--shadow)}
  .kpi-lbl{font-size:12px;font-weight:600;color:var(--muted);display:flex;justify-content:space-between;align-items:center}
  .kpi-val{font-size:24px;font-weight:800;margin:6px 0 2px;letter-spacing:-.5px;font-variant-numeric:tabular-nums}
  .kpi-sub{font-size:12px;color:var(--muted)}
  .bar-bg{height:6px;background:#e2e8f0;border-radius:999px;overflow:hidden;margin-top:8px}
  .bar-fill{height:100%;background:linear-gradient(90deg,#2563eb,#7c3aed);border-radius:999px;transition:width .3s}

  .grid-2{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:16px}
  .grid-3{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px}
  .row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
  .row > *{flex:1;min-width:120px}

  button,.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:8px 14px;border-radius:9px;border:1px solid var(--border-strong);background:#fff;color:var(--text-2);font-size:13px;font-weight:600;cursor:pointer;text-decoration:none;transition:all .14s;white-space:nowrap}
  button:hover,.btn:hover{background:#f8fafc;border-color:#94a3b8;color:var(--text)}
  button:disabled{opacity:.55;cursor:not-allowed}
  button.primary{background:var(--primary);border-color:var(--primary);color:#fff;box-shadow:0 2px 6px rgba(37,99,235,.2)}
  button.primary:hover{background:var(--primary-h);border-color:var(--primary-h);color:#fff}
  button.soft{background:var(--primary-soft);border-color:#bfdbfe;color:var(--primary)}
  button.soft:hover{background:#dbeafe}
  button.danger{background:var(--bad-soft);border-color:#fecaca;color:var(--bad-text)}
  button.danger:hover{background:#fee2e2;border-color:#fca5a5}
  button.sm{padding:5px 10px;font-size:12px;border-radius:8px}
  button.xs{padding:3px 8px;font-size:11.5px;border-radius:7px}

  .tag{display:inline-flex;align-items:center;gap:4px;padding:2px 9px;border-radius:999px;font-size:11.5px;font-weight:600;white-space:nowrap}
  .t-ok{background:var(--ok-soft);color:var(--ok-text)}
  .t-blue{background:var(--primary-soft);color:var(--primary)}
  .t-purp{background:var(--purp-soft);color:var(--purp-text)}
  .t-warn{background:var(--warn-soft);color:var(--warn-text)}
  .t-bad{background:var(--bad-soft);color:var(--bad-text)}
  .t-gray{background:#f1f5f9;color:#475569}

  label{display:block;font-size:12px;font-weight:600;color:#475569;margin:11px 0 5px}
  input,select,textarea{width:100%;padding:9px 12px;border-radius:10px;border:1px solid var(--border-strong);background:#f8fafc;color:var(--text);font-size:13px;outline:none;transition:all .15s;font-family:inherit}
  input:focus,select:focus,textarea:focus{border-color:var(--primary);background:#fff;box-shadow:0 0 0 3px rgba(37,99,235,.12)}
  textarea{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12.5px;line-height:1.6;resize:vertical}

  .table-wrap{overflow-x:auto}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{text-align:left;padding:11px 10px;border-bottom:1px solid #f1f5f9;vertical-align:middle}
  th{font-size:11.5px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.3px;background:#f8fafc;border-bottom:1px solid var(--border)}
  tr:hover td{background:#fafcff}
  code{font-family:ui-monospace,Consolas,monospace;font-size:12px;background:#f1f5f9;padding:2px 6px;border-radius:6px;color:#334155}
  .muted{color:var(--muted);font-size:12px}

  /* Toggle Switch */
  .switch{position:relative;display:inline-block;width:44px;height:24px;flex-shrink:0;margin:0}
  .switch input{opacity:0;width:0;height:0}
  .slider{position:absolute;cursor:pointer;inset:0;background:#cbd5e1;transition:.2s;border-radius:999px}
  .slider:before{position:absolute;content:"";height:18px;width:18px;left:3px;bottom:3px;background:#fff;transition:.2s;border-radius:50%;box-shadow:0 1px 3px rgba(0,0,0,.2)}
  .switch input:checked + .slider{background:var(--primary)}
  .switch input:checked + .slider:before{transform:translateX(20px)}

  /* Plugin Cards */
  .plugin-card{background:#fff;border:1px solid var(--border);border-radius:var(--radius);padding:18px;box-shadow:var(--shadow);display:flex;flex-direction:column;justify-content:space-between;gap:14px}
  .plugin-hd{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;padding-bottom:12px;border-bottom:1px solid #f1f5f9}
  .plugin-ico{width:36px;height:36px;border-radius:10px;display:grid;place-items:center;font-size:18px;background:#f1f5f9;flex-shrink:0}
  .plugin-ft{display:flex;justify-content:space-between;align-items:center;gap:8px;padding-top:12px;border-top:1px solid #f1f5f9}

  /* Persona Studio */
  .studio{display:grid;grid-template-columns:300px 1fr;gap:18px;align-items:start}
  .p-item{padding:12px;border:1px solid var(--border);border-radius:12px;background:#fff;margin-bottom:8px;cursor:pointer;transition:all .15s}
  .p-item:hover{border-color:#93c5fd;background:#fafcff}
  .p-item.sel{border-color:var(--primary);background:var(--primary-soft);box-shadow:0 0 0 2px rgba(37,99,235,.1)}
  .p-avatar{width:34px;height:34px;border-radius:10px;background:linear-gradient(135deg,#3b82f6,#8b5cf6);color:#fff;display:grid;place-items:center;font-weight:700;font-size:14px;flex-shrink:0}

  /* Memes Grid */
  .meme-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(175px,1fr));gap:14px}
  .meme-card{background:#fff;border:1px solid var(--border);border-radius:12px;padding:10px;transition:transform .15s,box-shadow .15s}
  .meme-card:hover{transform:translateY(-2px);box-shadow:0 8px 20px rgba(15,23,42,.06)}
  .meme-img{width:100%;height:132px;object-fit:contain;border-radius:8px;background:#f8fafc;border:1px solid #f1f5f9}

  /* Logs */
  .log-row{padding:12px 14px;border-bottom:1px solid #f1f5f9;display:flex;flex-direction:column;gap:5px}
  .log-row:hover{background:#fafcff}
  .log-meta{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;color:var(--muted)}
  .log-body{font-size:13.5px;color:var(--text);white-space:pre-wrap;word-break:break-word;line-height:1.55}

  /* Chips */
  .chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
  .chip{padding:3px 10px;border-radius:999px;font-size:12px;border:1px solid var(--border-strong);background:#fff;color:var(--text-2);cursor:pointer}
  .chip:hover{border-color:var(--primary);color:var(--primary);background:var(--primary-soft)}

  /* Modal Drawer */
  .modal-bg{position:fixed;inset:0;background:rgba(15,23,42,.42);backdrop-filter:blur(3px);display:none;align-items:center;justify-content:center;z-index:60;padding:16px}
  .modal-bg.open{display:flex}
  .modal{width:min(580px,96vw);max-height:90vh;overflow-y:auto;background:#fff;border-radius:16px;padding:22px 24px;box-shadow:0 24px 60px rgba(15,23,42,.2);animation:fadeIn .15s ease}
  .modal-hd{display:flex;justify-content:space-between;align-items:center;padding-bottom:12px;border-bottom:1px solid var(--border);margin-bottom:12px}
  .modal-hd h3{margin:0;font-size:16px;font-weight:700}
  .modal-ft{display:flex;justify-content:flex-end;gap:8px;margin-top:18px;padding-top:14px;border-top:1px solid var(--border)}

  /* Toast */
  #toast{position:fixed;right:22px;bottom:22px;padding:11px 18px;border-radius:11px;background:#0f172a;color:#fff;font-size:13px;font-weight:500;display:none;z-index:99;box-shadow:0 12px 30px rgba(15,23,42,.25);max-width:420px}
  #toast.ok{background:#065f46}
  #toast.bad{background:#991b1b}

  @media(max-width:900px){
    .sidebar{position:fixed;left:0;top:0;transform:translateX(-100%)}
    .sidebar.open{transform:translateX(0);box-shadow:0 0 40px rgba(15,23,42,.25)}
    .menu-btn{display:inline-flex}
    .studio{grid-template-columns:1fr}
    .ctx-crumb{display:none}
  }
</style>
</head>
<body>
<div class="app">
  <aside class="sidebar" id="sidebar">
    <div class="sb-brand">
      <div class="sb-logo">Q</div>
      <div>
        <div class="sb-title">QQBot Studio</div>
        <div class="sb-sub"><span id="svcDot" class="dot"></span><span id="svcTxt">检测中...</span></div>
      </div>
    </div>

    <div class="sb-ctx">
      <div class="sb-ctx-lbl">
        <span>当前管理沙箱</span>
        <button class="xs soft" onclick="openSandboxModal()">+ 加群</button>
      </div>
      <select id="botSel" onchange="onBotSwitch()" title="切换 Bot 实例"></select>
      <select id="groupSel" onchange="onGroupSwitch()" title="切换群聊沙箱"></select>
    </div>

    <nav class="sb-nav">
      <div class="nav-group">工作台</div>
      <button class="nav-item active" data-tab="overview" onclick="goTab('overview')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/></svg>
        仪表盘概览
      </button>

      <div class="nav-group">当前群沙箱</div>
      <button class="nav-item" data-tab="plugins" onclick="goTab('plugins')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2v4m0 12v4M4.93 4.93l2.83 2.83m8.48 8.48 2.83 2.83M2 12h4m12 0h4M4.93 19.07l2.83-2.83m8.48-8.48 2.83-2.83"/></svg>
        插件与策略
      </button>
      <button class="nav-item" data-tab="mem" onclick="goTab('mem')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2a7 7 0 0 0-7 7c0 2.5 1.3 4.7 3.3 6L9 19h6l.7-4c2-1.3 3.3-3.5 3.3-6a7 7 0 0 0-7-7z"/><path d="M9 22h6"/></svg>
        记忆与印象
        <span id="navFactsCnt" class="nav-pill">0</span>
      </button>
      <button class="nav-item" data-tab="memes" onclick="goTab('memes')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="9" cy="9" r="1.5"/><path d="m21 15-5-5L5 21"/></svg>
        表情包图库
        <span id="navMemeCnt" class="nav-pill">0</span>
      </button>
      <button class="nav-item" data-tab="logs" onclick="goTab('logs')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
        实时对话日志
      </button>

      <div class="nav-group">全局资源库</div>
      <button class="nav-item" data-tab="bots" onclick="goTab('bots')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="11" width="18" height="10" rx="2"/><circle cx="12" cy="5" r="2"/><path d="M12 7v4"/><line x1="8" y1="16" x2="8" y2="16"/><line x1="16" y1="16" x2="16" y2="16"/></svg>
        Bot 与群沙箱
        <span id="navSbCnt" class="nav-pill">0</span>
      </button>
      <button class="nav-item" data-tab="apis" onclick="goTab('apis')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m21 2-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0 3 3L22 7l-3-3m-3.5 3.5L19 4"/></svg>
        API 密钥库
        <span id="navApiCnt" class="nav-pill">0</span>
      </button>
      <button class="nav-item" data-tab="personas" onclick="goTab('personas')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>
        角色卡工坊
        <span id="navPerCnt" class="nav-pill">0</span>
      </button>
    </nav>

    <div class="sb-foot">
      <a href="#" onclick="window.open('http://'+location.hostname+':6099/webui','_blank');return false;">NapCat #1</a>
      <a href="#" onclick="window.open('http://'+location.hostname+':6098/webui','_blank');return false;">NapCat #2</a>
      <button onclick="restartService()">重启 qqbot</button>
      <a href="/logout">退出登录</a>
    </div>
  </aside>

  <div class="content">
    <header class="topbar">
      <div class="tb-left">
        <button class="menu-btn" onclick="document.getElementById('sidebar').classList.toggle('open')">☰</button>
        <h1 class="page-title" id="pageTitle">仪表盘概览</h1>
        <span class="ctx-crumb" id="ctxCrumb">加载中...</span>
      </div>
      <div class="tb-right">
        <button class="sm" onclick="refreshAll()">刷新数据</button>
        <button class="sm primary" onclick="openSandboxModal()">+ 添加群沙箱</button>
      </div>
    </header>

    <main class="main-wrap">
      <!-- 1. OVERVIEW -->
      <section id="tab-overview" class="panel active">
        <div class="kpi-grid">
          <div class="kpi">
            <div class="kpi-lbl">当前沙箱角色 <span class="tag t-purp" id="kpiPersonaId">-</span></div>
            <div class="kpi-val" id="kpiPersona" style="font-size:20px">-</div>
            <div class="kpi-sub" id="kpiMode">-</div>
          </div>
          <div class="kpi">
            <div class="kpi-lbl">当前对话模型 <span class="tag t-blue" id="kpiProv">-</span></div>
            <div class="kpi-val" id="kpiModel" style="font-size:17px;word-break:break-all">-</div>
            <div class="kpi-sub" id="kpiVision">识图: -</div>
          </div>
          <div class="kpi">
            <div class="kpi-lbl">今日请求额度 <span id="kpiQuotaPct" class="tag t-ok">0%</span></div>
            <div class="kpi-val" id="kpiQuota">0 / 500</div>
            <div class="bar-bg"><div class="bar-fill" id="kpiQuotaBar" style="width:0%"></div></div>
          </div>
          <div class="kpi">
            <div class="kpi-lbl">沙箱资产统计 <span class="tag t-gray" id="kpiBotsCnt">0 Bot</span></div>
            <div class="kpi-val" id="kpiAssets">0 图 · 0 记忆</div>
            <div class="kpi-sub" id="kpiSys">服务器状态加载中...</div>
          </div>
        </div>

        <div class="grid-2">
          <div class="card">
            <div class="card-hd">
              <div><h2>快捷操作</h2><div class="card-sub">针对当前选中的 Bot 与群沙箱快速配置</div></div>
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:8px">
              <button class="soft" onclick="openSandboxModal()">+ 新增群聊沙箱</button>
              <button class="soft" onclick="openBotModal()">+ 新增 Bot 实例</button>
              <button class="soft" onclick="openApiModal()">+ 导入新 API</button>
              <button onclick="goTab('personas')">切换 / 编辑角色卡</button>
              <button onclick="goTab('plugins')">调整巡视与斗图率</button>
              <button onclick="goTab('mem')">查看记忆与印象</button>
            </div>
            <div style="margin-top:16px;padding-top:14px;border-top:1px solid #f1f5f9">
              <div class="muted" style="margin-bottom:6px;font-weight:600">运行中的群聊沙箱</div>
              <div id="ovSandboxes" style="display:flex;flex-direction:column;gap:8px"></div>
            </div>
          </div>

          <div class="card">
            <div class="card-hd">
              <div><h2>当前沙箱最新动态</h2><div class="card-sub">最近 8 条群聊与机器人回复记录</div></div>
              <button class="sm" onclick="goTab('logs')">查看全部 →</button>
            </div>
            <div id="ovLogs"><div class="muted">加载中...</div></div>
          </div>
        </div>
      </section>

      <!-- 2. PLUGINS -->
      <section id="tab-plugins" class="panel">
        <div class="card" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px">
          <div>
            <h2 style="margin:0">插件与行为策略中心</h2>
            <div class="card-sub">下方所有插件参数均独立作用于当前选中的群沙箱（每日限额除外），保存后热重启生效</div>
          </div>
          <button class="primary" onclick="savePlugin('all')">保存全部插件配置</button>
        </div>

        <div class="grid-2">
          <div class="plugin-card">
            <div>
              <div class="plugin-hd">
                <div style="display:flex;gap:12px">
                  <div class="plugin-ico">👀</div>
                  <div>
                    <div style="font-weight:700;font-size:15px">巡视主动回复 <span id="stPatrol" class="tag"></span></div>
                    <div class="card-sub">巡视群聊并按概率主动插话；关闭后仅响应 @机器人</div>
                  </div>
                </div>
                <label class="switch"><input type="checkbox" id="plPatrolEn"><span class="slider"></span></label>
              </div>
              <div class="row">
                <div><label>巡视回复率 (0~100%)</label><input id="plPatrolProb" type="number" min="0" max="100"></div>
                <div><label>巡视冷却 (秒)</label><input id="plPatrolCd" type="number" min="0" max="120"></div>
                <div><label>最多气泡数 (1~8)</label><input id="plMaxBubbles" type="number" min="1" max="8"></div>
              </div>
            </div>
            <div class="plugin-ft">
              <span class="muted">@机器人始终 100% 必回</span>
              <button class="sm primary" onclick="savePlugin('patrol')">保存巡视设置</button>
            </div>
          </div>

          <div class="plugin-card">
            <div>
              <div class="plugin-hd">
                <div style="display:flex;gap:12px">
                  <div class="plugin-ico">🎭</div>
                  <div>
                    <div style="font-weight:700;font-size:15px">表情包小偷 &amp; 斗图 <span id="stMeme" class="tag"></span></div>
                    <div class="card-sub">自动收录群友梗图并用视觉模型打标，回复时随机配图</div>
                  </div>
                </div>
                <label class="switch"><input type="checkbox" id="plMemeEn"><span class="slider"></span></label>
              </div>
              <div class="row">
                <div><label>随机斗图率 (%)</label><input id="plMemeProb" type="number" min="0" max="100"></div>
                <div><label>偷图冷却 (秒)</label><input id="plMemeCd" type="number" min="0" max="120"></div>
                <div><label>图库上限 (张)</label><input id="plMemeMax" type="number" min="10" max="500"></div>
              </div>
              <label>必定触发斗图关键词（逗号分隔）</label>
              <input id="plMemeKws" placeholder="斗图,表情包,来张图,发张图">
            </div>
            <div class="plugin-ft">
              <span id="plMemeStat" class="muted">当前图库: -</span>
              <div style="display:flex;gap:6px">
                <button class="sm" onclick="goTab('memes')">打开图库</button>
                <button class="sm primary" onclick="savePlugin('meme')">保存斗图设置</button>
              </div>
            </div>
          </div>

          <div class="plugin-card">
            <div>
              <div class="plugin-hd">
                <div style="display:flex;gap:12px">
                  <div class="plugin-ico">🧠</div>
                  <div>
                    <div style="font-weight:700;font-size:15px">三层长期记忆插件 <span id="stMem" class="tag"></span></div>
                    <div class="card-sub">短期上下文 + 群友印象自动累计 + 长期事实库相关度召回</div>
                  </div>
                </div>
                <label class="switch"><input type="checkbox" id="plMemEn"><span class="slider"></span></label>
              </div>
              <div class="row">
                <div><label>上下文窗口 (5~50条)</label><input id="plMaxCtx" type="number" min="5" max="50"></div>
                <div><label>每次召回条数 (0~15)</label><input id="plRecallK" type="number" min="0" max="15"></div>
                <div><label>事实库上限 (20~500)</label><input id="plMaxFacts" type="number" min="20" max="500"></div>
              </div>
            </div>
            <div class="plugin-ft">
              <button class="sm" onclick="goTab('mem')">管理记忆与印象</button>
              <button class="sm primary" onclick="savePlugin('memory')">保存记忆设置</button>
            </div>
          </div>

          <div class="plugin-card">
            <div>
              <div class="plugin-hd">
                <div style="display:flex;gap:12px">
                  <div class="plugin-ico">🖼️</div>
                  <div>
                    <div style="font-weight:700;font-size:15px">多模态识图 <span id="stVision" class="tag"></span></div>
                    <div class="card-sub">识别群友图片文字与内容，同时用于表情包小偷打标</div>
                  </div>
                </div>
                <label class="switch"><input type="checkbox" id="plVisEn"><span class="slider"></span></label>
              </div>
              <label>识图专用 API</label>
              <select id="plVisApi"></select>
              <label>识图指令微调</label>
              <input id="plVisPrompt">
            </div>
            <div class="plugin-ft">
              <span class="muted">主模型不支持图片时自动兜底</span>
              <button class="sm primary" onclick="savePlugin('vision')">保存识图设置</button>
            </div>
          </div>

          <div class="plugin-card">
            <div>
              <div class="plugin-hd">
                <div style="display:flex;gap:12px">
                  <div class="plugin-ico">🌐</div>
                  <div>
                    <div style="font-weight:700;font-size:15px">实时联网搜索 <span id="stWs" class="tag"></span></div>
                    <div class="card-sub">OpenAI兼容接口走网页检索，免费层 Gemini 自动调用 DeepSeek 联网</div>
                  </div>
                </div>
              </div>
              <div class="row">
                <div><label>检索结果数 (1~8)</label><input id="plWsMax" type="number" min="1" max="8"></div>
                <div><label>触发最短字数 (1~20)</label><input id="plWsMin" type="number" min="1" max="20"></div>
              </div>
            </div>
            <div class="plugin-ft">
              <span id="plWsNote" class="muted"></span>
              <button class="sm primary" onclick="savePlugin('search')">保存联网设置</button>
            </div>
          </div>

          <div class="plugin-card">
            <div>
              <div class="plugin-hd">
                <div style="display:flex;gap:12px">
                  <div class="plugin-ico">🛡️</div>
                  <div>
                    <div style="font-weight:700;font-size:15px">全局每日额度保护 <span class="tag t-ok">运行中</span></div>
                    <div class="card-sub">限制所有 Bot 每日调用大模型总次数，防刷屏烧额度</div>
                  </div>
                </div>
              </div>
              <label>每日最大请求次数</label>
              <input id="plMaxDaily" type="number" min="1" max="100000">
            </div>
            <div class="plugin-ft">
              <span id="plQuotaStat" class="muted">今日已用: -</span>
              <div style="display:flex;gap:6px">
                <button class="sm danger" onclick="resetQuota()">清零计数</button>
                <button class="sm primary" onclick="savePlugin('quota')">保存限额</button>
              </div>
            </div>
          </div>

          <div class="plugin-card">
            <div>
              <div class="plugin-hd">
                <div style="display:flex;gap:12px">
                  <div class="plugin-ico">🏄</div>
                  <div>
                    <div style="font-weight:700;font-size:15px">贴吧 24h 冲浪 · 主动暖群 <span id="stTopic" class="tag"></span></div>
                    <div class="card-sub">从指定的若干贴吧搬运热帖（含配图）并用人设口吻转述暖群，支持冷场触发与定时发起</div>
                  </div>
                </div>
                <label class="switch"><input type="checkbox" id="plTopicEn"><span class="slider"></span></label>
              </div>
              <div class="row">
                <div><label>冷场触发 (分钟, 0=关闭冷场)</label><input id="plTopicIdle" type="number" min="0" max="1440"></div>
                <div><label>免打扰时段 (留空24h冲浪)</label><input id="plTopicQuiet" placeholder="如 02:00-07:30"></div>
              </div>
              <label>每日定时找话题 (北京时间 HH:MM，逗号分隔)</label>
              <input id="plTopicSched" placeholder="如 12:30,18:30,21:30">
              <label>冲浪联网专用 API</label>
              <select id="plTopicApi"></select>
              <label>指定搬运贴吧 (逗号分隔，自动搬运配图；留空则按下方关键词搜索)</label>
              <input id="plTopicBars" placeholder="如 英雄联盟,抗压背锅,孙笑川">
              <label>话题 / 贴吧关键词 (可选，留空自动从群聊记忆提取)</label>
              <input id="plTopicKws" placeholder="如 英雄联盟,LOL,贴吧热议">
            </div>
            <div class="plugin-ft">
              <span class="muted">不发原始链接，由人设号自然转述</span>
              <div style="display:flex;gap:6px">
                <button class="sm soft" onclick="triggerTopicNow()">立即试发一次</button>
                <button class="sm primary" onclick="savePlugin('topic')">保存冲浪设置</button>
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- 3. MEMORY & PROFILES -->
      <section id="tab-mem" class="panel">
        <div class="card">
          <div class="card-hd">
            <div>
              <h2>长期事实记忆库 <span id="factsCount" class="tag t-blue">0 条</span></h2>
              <div class="card-sub">在群里 @bot 说「记住 xxx」或在此手动添加；每次回复时按相关度自动召回</div>
            </div>
            <div style="display:flex;gap:8px;align-items:center">
              <select id="memPersonaSel" onchange="loadProfiles()" style="width:190px"></select>
              <button class="sm primary" onclick="openFactModal()">+ 手动添加记忆</button>
            </div>
          </div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>时间</th><th>来源 / 群友</th><th>记忆内容</th><th>重要度</th><th>操作</th></tr></thead>
              <tbody id="factsBody"></tbody>
            </table>
          </div>
        </div>

        <div class="card">
          <div class="card-hd">
            <div><h2>群友印象档案</h2><div class="card-sub">按「Bot × 群沙箱 × 角色卡」三重隔离存储</div></div>
            <div style="display:flex;gap:8px">
              <button class="sm" onclick="loadProfiles()">刷新</button>
              <button class="sm danger" onclick="clearContext()">清空短期群聊缓冲</button>
            </div>
          </div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>群友</th><th>关系定位</th><th>性格标签</th><th>累计印象</th><th>互动 / 发言</th><th>操作</th></tr></thead>
              <tbody id="profileBody"></tbody>
            </table>
          </div>
        </div>
      </section>

      <!-- 4. MEMES -->
      <section id="tab-memes" class="panel">
        <div class="card">
          <div class="card-hd">
            <div><h2>表情包图库（当前群沙箱独立隔离）</h2><div class="card-sub">自动识别梗图并用视觉模型打情绪标签与关键词</div></div>
            <div style="display:flex;gap:8px;align-items:center">
              <select id="memeEmoFilter" onchange="renderMemes()" style="width:130px"><option value="">全部情绪</option></select>
              <button class="sm" onclick="loadMemes()">刷新图库</button>
            </div>
          </div>
          <div id="memeGrid" class="meme-grid"></div>
        </div>
      </section>

      <!-- 5. LOGS -->
      <section id="tab-logs" class="panel">
        <div class="card">
          <div class="card-hd">
            <div><h2>实时对话日志</h2><div class="card-sub">仅展示当前选中 Bot 与群沙箱的消息流水</div></div>
            <label style="margin:0;display:flex;align-items:center;gap:6px;cursor:pointer">
              <input id="autoRefresh" type="checkbox" checked style="width:auto"> 自动刷新 (5s)
            </label>
          </div>
          <div class="row" style="margin-bottom:14px">
            <select id="logType" onchange="loadLogs()" style="max-width:170px">
              <option value="all">全部消息与回复</option>
              <option value="qa">仅问答 / 识图 / 异常</option>
              <option value="meme">仅偷图 / 斗图</option>
              <option value="error">仅异常报错</option>
            </select>
            <select id="logUid" onchange="loadLogs()" style="max-width:190px"><option value="">全部群友</option></select>
            <input id="logSearch" placeholder="搜索昵称、内容、模型..." oninput="loadLogs()">
            <button class="sm" style="flex:0 0 auto" onclick="loadLogs()">立即刷新</button>
          </div>
          <div id="logList" style="border:1px solid var(--border);border-radius:12px;overflow:hidden">加载中...</div>
        </div>
      </section>

      <!-- 6. BOTS & SANDBOXES -->
      <section id="tab-bots" class="panel">
        <div class="card">
          <div class="card-hd">
            <div><h2>群聊独立沙箱列表</h2><div class="card-sub">一个 Bot 可同时在多个 QQ 群运行，每个群拥有独立的角色、记忆、表情库与插件设置</div></div>
            <button class="sm primary" onclick="openSandboxModal()">+ 新增群聊沙箱</button>
          </div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>所属 Bot</th><th>群名称 / 群号</th><th>独立角色</th><th>独立模型</th><th>策略摘要</th><th>状态</th><th>操作</th></tr></thead>
              <tbody id="sbBody"></tbody>
            </table>
          </div>
        </div>

        <div class="card">
          <div class="card-hd">
            <div><h2>QQBot 实例列表（NapCat 接入）</h2><div class="card-sub">每个 QQ 号对应一个 NapCat WebSocket 服务端端口</div></div>
            <button class="sm primary" onclick="openBotModal()">+ 新增 Bot 实例</button>
          </div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>名称 / ID</th><th>QQ 号</th><th>主群号</th><th>NapCat WS</th><th>状态</th><th>操作</th></tr></thead>
              <tbody id="botBody"></tbody>
            </table>
          </div>
        </div>

        <details class="card" style="cursor:pointer">
          <summary style="font-weight:700;font-size:14px;color:var(--text-2)">📘 查看 NapCat 多开部署指引（添加新 QQ 号时参考）</summary>
          <div class="muted" style="margin-top:12px;line-height:1.8;cursor:default">
            <div>1. 在服务器启动新的 NapCat 容器（桥接独立 WebUI 端口与 WS 端口，避免冲突）：</div>
            <pre style="background:#f8fafc;border:1px solid var(--border);padding:12px;border-radius:10px;overflow-x:auto;font-size:12px;color:#0f172a">docker run -d --name napcat-2 --restart unless-stopped \
  -p 6098:6099 -p 127.0.0.1:3002:3002 \
  -v /root/napcat2_qq:/app/.config/QQ -v /root/napcat2_cfg:/app/napcat/config \
  -e NAPCAT_UID=0 -e NAPCAT_GID=0 ghcr.io/napneko/nodenapcat:latest</pre>
            <div>2. 登录新 QQ 后，在 NapCat WebUI → 网络配置 → 新建 <strong>WebSocket 服务端</strong>（主机 <code>0.0.0.0</code>，端口 <code>3002</code>，格式 <code>Array</code>），再点击上方「+ 新增 Bot 实例」接入即可。</div>
          </div>
        </details>
      </section>

      <!-- 7. APIS -->
      <section id="tab-apis" class="panel">
        <div class="card">
          <div class="card-hd">
            <div><h2>全局共享 API 密钥库</h2><div class="card-sub">所有 Bot 与群沙箱共享此密钥库，点击「设为对话 / 设为识图」即可分配给当前选中的群沙箱</div></div>
            <button class="sm primary" onclick="openApiModal()">+ 导入 / 新增 API</button>
          </div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>名称 / ID</th><th>提供商</th><th>模型与提示词</th><th>思考 / 联网</th><th>密钥</th><th>绑定归属（群 / Bot号 / 角色卡）</th><th>操作</th></tr></thead>
              <tbody id="apiBody"></tbody>
            </table>
          </div>
        </div>
      </section>

      <!-- 8. PERSONAS -->
      <section id="tab-personas" class="panel">
        <div class="studio">
          <div class="card" style="padding:14px">
            <div class="card-hd" style="margin-bottom:10px">
              <h2 style="font-size:14.5px">角色卡库</h2>
              <button class="xs primary" onclick="newPersona()">+ 新建</button>
            </div>
            <div id="personaList"></div>
          </div>

          <div class="card">
            <div class="card-hd">
              <div><h2 id="pFormTitle">编辑角色卡</h2><div class="card-sub">核心提示词与四维人设档案将自动合并注入系统提示词</div></div>
              <div style="display:flex;gap:8px">
                <button class="sm" onclick="savePersona(false)">仅保存</button>
                <button class="sm primary" onclick="savePersona(true)">保存并应用到当前群</button>
              </div>
            </div>
            <div class="row">
              <div><label>角色 ID（英文/数字）</label><input id="pId" placeholder="留空自动生成"></div>
              <div><label>角色名称（群聊显示名）</label><input id="pName" placeholder="例如 白川奈绪"></div>
              <div><label>一句话简介</label><input id="pDesc" placeholder="角色定位描述"></div>
            </div>
            <label>1. 核心行为提示词 <span id="pTextCnt" class="muted" style="font-weight:400"></span></label>
            <textarea id="pText" style="min-height:210px" oninput="updatePersonaCounts()"></textarea>
            <label>2. 四维结构化人设档案（整份粘贴即可，与上方提示词一起发给 AI） <span id="pProfCnt" class="muted" style="font-weight:400"></span></label>
            <textarea id="pProfile" style="min-height:250px" placeholder="粘贴完整人设档案（身份轮廓 / 性格底色 / 兴趣图谱 / 语言指纹...）" oninput="updatePersonaCounts()"></textarea>
          </div>
        </div>
      </section>
    </main>
  </div>
</div>

<!-- MODAL: SANDBOX -->
<div class="modal-bg" id="mSandbox" onclick="if(event.target===this)closeModals()">
  <div class="modal">
    <div class="modal-hd"><h3 id="sbModalTitle">新增群聊沙箱</h3><button class="xs" onclick="closeModals()">✕</button></div>
    <div class="row">
      <div><label>所属 Bot 实例</label><select id="sbBotId"></select></div>
      <div><label>QQ 群号</label><input id="sbGroupId" placeholder="纯数字群号"></div>
    </div>
    <label>群备注名称</label>
    <input id="sbName" placeholder="例如：日常水群 / 游戏群">
    <div class="row">
      <div><label>对话 API</label><select id="sbApi"></select></div>
      <div><label>识图 API</label><select id="sbVision"></select></div>
    </div>
    <label>初始角色卡</label>
    <select id="sbPersona"></select>
    <label style="display:flex;align-items:center;gap:8px;margin-top:14px;cursor:pointer">
      <input id="sbEnabled" type="checkbox" checked style="width:auto"> 启用该群沙箱（接收并回复该群消息）
    </label>
    <div class="modal-ft">
      <button onclick="closeModals()">取消</button>
      <button class="primary" onclick="saveSandbox()">保存并生效</button>
    </div>
  </div>
</div>

<!-- MODAL: BOT -->
<div class="modal-bg" id="mBot" onclick="if(event.target===this)closeModals()">
  <div class="modal">
    <div class="modal-hd"><h3 id="botModalTitle">新增 QQBot 实例</h3><button class="xs" onclick="closeModals()">✕</button></div>
    <div class="row">
      <div><label>Bot ID（留空自动生成）</label><input id="bId" placeholder="例如 bot2"></div>
      <div><label>显示名称</label><input id="bName" placeholder="例如 二号机"></div>
    </div>
    <div class="row">
      <div><label>机器人 QQ 号</label><input id="bQq" placeholder="QQ号"></div>
      <div><label>默认主群号</label><input id="bGroup" placeholder="例如 123456789"></div>
    </div>
    <div class="row">
      <div><label>NapCat WS 地址</label><input id="bWsUrl" placeholder="ws://127.0.0.1:3002"></div>
      <div><label>WS Token</label><input id="bWsToken" placeholder="与 NapCat 一致"></div>
    </div>
    <div class="row">
      <div><label>默认对话 API</label><select id="bApi"></select></div>
      <div><label>默认识图 API</label><select id="bVision"></select></div>
      <div><label>默认角色卡</label><select id="bPersona"></select></div>
    </div>
    <label style="display:flex;align-items:center;gap:8px;margin-top:14px;cursor:pointer">
      <input id="bEnabled" type="checkbox" checked style="width:auto"> 启用该 Bot 实例
    </label>
    <div class="modal-ft">
      <button onclick="closeModals()">取消</button>
      <button class="primary" onclick="saveBot()">保存并热重启</button>
    </div>
  </div>
</div>

<!-- MODAL: API -->
<div class="modal-bg" id="mApi" onclick="if(event.target===this)closeModals()">
  <div class="modal">
    <div class="modal-hd"><h3 id="apiModalTitle">导入 / 新增 API</h3><button class="xs" onclick="closeModals()">✕</button></div>
    <div class="row">
      <div><label>API ID（留空自动生成）</label><input id="fId" placeholder="例如 siliconflow-deepseek-2"></div>
      <div><label>显示名称</label><input id="fName" placeholder="例如 硅基流动 DeepSeek"></div>
    </div>
    <div class="row">
      <div>
        <label>提供商</label>
        <select id="fProv" onchange="onProvChange()">
          <option value="openai">OpenAI 兼容 (DeepSeek/硅基流动等)</option>
          <option value="gemini">Google Gemini (google-genai)</option>
          <option value="zhipu">智谱 BigModel (GLM)</option>
        </select>
      </div>
      <div><label>模型 ID</label><input id="fModel" placeholder="deepseek-ai/DeepSeek-V3.2"></div>
    </div>
    <div id="modelPresets" class="chips"></div>
    <label>Base URL（Gemini 留空；OpenAI 兼容填到 /v1）</label>
    <input id="fBase" placeholder="https://api.siliconflow.cn/v1">
    <label>API Key（编辑时留空保留原密钥）</label>
    <input id="fKey" type="password" placeholder="粘贴 API Key">
    <div class="row">
      <div>
        <label>思考强度</label>
        <select id="fThink">
          <option value="auto">auto</option><option value="off">off</option>
          <option value="minimal">minimal</option><option value="low">low</option>
          <option value="medium" selected>medium</option><option value="high">high</option>
        </select>
      </div>
      <div>
        <label>联网搜索</label>
        <select id="fSearch"><option value="true">开启</option><option value="false">关闭</option></select>
      </div>
      <div>
        <label>智谱引擎</label>
        <select id="fEngine"><option value="search_std">search_std</option><option value="search_pro">search_pro</option><option value="search_pro_sogou">search_pro_sogou</option><option value="search_pro_quark">search_pro_quark</option></select>
      </div>
    </div>
    <label>模型专属执行提示词（可选，追加在角色卡之后）</label>
    <textarea id="fExtraPrompt" style="min-height:85px" placeholder="可选：针对该模型的专属输出格式或风格指令"></textarea>
    <div class="modal-ft">
      <button onclick="closeModals()">取消</button>
      <button class="primary" onclick="saveApi()">保存 API</button>
    </div>
  </div>
</div>

<!-- MODAL: FACT -->
<div class="modal-bg" id="mFact" onclick="if(event.target===this)closeModals()">
  <div class="modal" style="width:min(480px,94vw)">
    <div class="modal-hd"><h3>手动添加长期记忆</h3><button class="xs" onclick="closeModals()">✕</button></div>
    <label>记忆内容（将在当前 Bot × 群沙箱 × 角色卡下持久保存）</label>
    <textarea id="newFactText" style="min-height:90px" placeholder="例如：群友「秋原丁一郎」真名林伟峰"></textarea>
    <label>重要度（★5 为最高优先级）</label>
    <select id="newFactImp">
      <option value="5" selected>★5 核心必记</option>
      <option value="4">★4 较重要</option>
      <option value="3">★3 普通</option>
      <option value="2">★2 次要</option>
    </select>
    <div class="modal-ft">
      <button onclick="closeModals()">取消</button>
      <button class="primary" onclick="addFact()">保存记忆</button>
    </div>
  </div>
</div>

<div id="toast"></div>
<script>
const TAB_TITLES = {
  overview:'仪表盘概览', plugins:'插件与行为策略', mem:'记忆与印象档案',
  memes:'表情包图库', logs:'实时对话日志', bots:'Bot 与群沙箱管理',
  apis:'API 密钥库', personas:'角色卡工坊'
};
let STATE = null;
let PERSONAS = [];
let MEMES_CACHE = [];
let CUR_TAB = 'overview';
let CUR_BOT_ID = localStorage.getItem('qqbot_cur_bot') || 'default';
let CUR_GROUP_ID = localStorage.getItem('qqbot_cur_group') || '';

function esc(s){return String(s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function toast(msg, kind){
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.className = kind || '';
  t.style.display = 'block';
  clearTimeout(window._tt);
  window._tt = setTimeout(()=>{ t.style.display='none'; }, 3500);
}
function closeModals(){ document.querySelectorAll('.modal-bg').forEach(m=>m.classList.remove('open')); }
function openModal(id){ closeModals(); document.getElementById(id).classList.add('open'); }
async function api(url, opt){
  const r = await fetch(url, opt);
  if(r.status===401){ location.href='/login'; throw new Error('unauthorized'); }
  return r.json();
}
function scopedQs(){ return `bot_id=${encodeURIComponent(CUR_BOT_ID)}&group_id=${encodeURIComponent(CUR_GROUP_ID)}`; }

function goTab(name){
  CUR_TAB = name;
  document.getElementById('pageTitle').textContent = TAB_TITLES[name] || name;
  document.querySelectorAll('.panel').forEach(p=>p.classList.remove('active'));
  document.querySelectorAll('.nav-item').forEach(b=>b.classList.toggle('active', b.dataset.tab===name));
  document.getElementById('tab-'+name).classList.add('active');
  document.getElementById('sidebar').classList.remove('open');
  if(name==='overview') loadOverviewLogs();
  if(name==='logs') loadLogs();
  if(name==='mem') loadProfiles();
  if(name==='personas') loadPersonas();
  if(name==='memes') loadMemes();
  if(name==='plugins' || name==='bots' || name==='apis') loadStatus();
}

function onBotSwitch(){
  CUR_BOT_ID = document.getElementById('botSel').value || 'default';
  CUR_GROUP_ID = '';
  localStorage.setItem('qqbot_cur_bot', CUR_BOT_ID);
  localStorage.setItem('qqbot_cur_group', '');
  refreshAll();
}
function onGroupSwitch(){
  CUR_GROUP_ID = document.getElementById('groupSel').value || '';
  localStorage.setItem('qqbot_cur_group', CUR_GROUP_ID);
  refreshAll();
}
async function refreshAll(){
  await loadStatus();
  await loadPersonas();
  if(CUR_TAB==='overview') loadOverviewLogs();
  if(CUR_TAB==='mem') loadProfiles();
  if(CUR_TAB==='memes') loadMemes();
  if(CUR_TAB==='logs') loadLogs();
}

function setTag(id, on, onTxt, offTxt){
  const el = document.getElementById(id); if(!el) return;
  el.className = 'tag ' + (on ? 't-ok' : 't-gray');
  el.textContent = on ? onTxt : offTxt;
}

async function loadStatus(){
  const d = await api('/api/status?' + scopedQs());
  STATE = d;
  const bots = d.bots || [];
  const sboxesAll = d.sandboxes || [];
  const bsel = document.getElementById('botSel');
  bsel.innerHTML = bots.map(b=>`<option value="${esc(b.id)}">🤖 ${esc(b.name)} (${esc(b.qq)})</option>`).join('');
  if(bots.some(b=>b.id===CUR_BOT_ID)) bsel.value = CUR_BOT_ID;
  else if(bots.length){ CUR_BOT_ID = bots[0].id; bsel.value = CUR_BOT_ID; }

  const mySbs = sboxesAll.filter(s=>s.bot_id===CUR_BOT_ID);
  const gsel = document.getElementById('groupSel');
  gsel.innerHTML = mySbs.map(s=>`<option value="${esc(s.group_id)}">💬 ${esc(s.name)} (${esc(s.group_id)})</option>`).join('');
  if(mySbs.some(s=>s.group_id===CUR_GROUP_ID)) gsel.value = CUR_GROUP_ID;
  else if(mySbs.length){ CUR_GROUP_ID = d.group_id || mySbs[0].group_id; gsel.value = CUR_GROUP_ID; localStorage.setItem('qqbot_cur_group', CUR_GROUP_ID); }

  const curBot = bots.find(b=>b.id===CUR_BOT_ID) || {};
  const curSb = mySbs.find(s=>s.group_id===CUR_GROUP_ID) || {};
  document.getElementById('ctxCrumb').textContent = `${curBot.name||CUR_BOT_ID} · ${curSb.name||CUR_GROUP_ID} (${CUR_GROUP_ID})`;

  const isOk = d.service_status === 'active';
  document.getElementById('svcDot').className = 'dot ' + (isOk ? 'ok' : 'bad');
  document.getElementById('svcTxt').textContent = isOk ? 'qqbot 运行中' : ('异常: ' + d.service_status);

  document.getElementById('navMemeCnt').textContent = d.meme_count || 0;
  document.getElementById('navFactsCnt').textContent = d.facts_count || 0;
  document.getElementById('navSbCnt').textContent = sboxesAll.length;
  document.getElementById('navApiCnt').textContent = (d.apis||[]).length;

  const act = (d.apis||[]).find(x=>x.id===d.active_api_id) || {};
  const vis = (d.apis||[]).find(x=>x.id===d.vision_api_id) || {};
  document.getElementById('kpiPersona').textContent = d.active_persona_name || d.active_persona_id;
  document.getElementById('kpiPersonaId').textContent = d.active_persona_id;
  document.getElementById('kpiMode').textContent = d.reply_mode==='patrol' ? `巡视模式 · ${d.patrol_prob??30}% 回复率 · ${d.patrol_cooldown}s 冷却` : '仅 @机器人回复';
  document.getElementById('kpiModel').textContent = act.model || d.active_api_id;
  document.getElementById('kpiProv').textContent = act.provider || '-';
  document.getElementById('kpiVision').textContent = `识图: ${vis.name || '未设'} · 联网: ${act.web_search?'开':'关'}`;

  const qPct = Math.min(100, Math.round(((d.quota_count||0) / Math.max(1, d.max_daily||500)) * 100));
  document.getElementById('kpiQuota').textContent = `${d.quota_count||0} / ${d.max_daily||500}`;
  document.getElementById('kpiQuotaPct').textContent = qPct + '%';
  document.getElementById('kpiQuotaBar').style.width = qPct + '%';
  document.getElementById('kpiBotsCnt').textContent = `${bots.length} Bot · ${sboxesAll.length} 群`;
  document.getElementById('kpiAssets').textContent = `${d.meme_count||0} 图 · ${d.facts_count||0} 记忆`;
  document.getElementById('kpiSys').textContent = d.memory_summary || '-';

  // Plugins
  document.getElementById('plPatrolEn').checked = (d.reply_mode||'patrol') === 'patrol';
  document.getElementById('plPatrolProb').value = d.patrol_prob ?? 30;
  document.getElementById('plPatrolCd').value = d.patrol_cooldown ?? 5;
  document.getElementById('plMaxBubbles').value = d.max_bubbles ?? 5;
  setTag('stPatrol', d.reply_mode==='patrol', '巡视中', '仅@');

  document.getElementById('plMemeEn').checked = d.meme_steal !== false;
  document.getElementById('plMemeProb').value = d.meme_send_prob ?? 35;
  document.getElementById('plMemeCd').value = d.meme_steal_cooldown ?? 10;
  document.getElementById('plMemeMax').value = d.meme_max_count ?? 150;
  document.getElementById('plMemeKws').value = (d.meme_keywords||[]).join(',');
  document.getElementById('plMemeStat').textContent = `当前图库: ${d.meme_count||0} / ${d.meme_max_count||150} 张`;
  setTag('stMeme', d.meme_steal!==false, '已开启', '已停用');

  document.getElementById('plMemEn').checked = d.memory_enabled !== false;
  document.getElementById('plMaxCtx').value = d.max_group_context ?? 25;
  document.getElementById('plRecallK').value = d.memory_recall_k ?? 6;
  document.getElementById('plMaxFacts').value = d.memory_max_facts ?? 200;
  setTag('stMem', d.memory_enabled!==false, '已开启', '已停用');

  document.getElementById('plVisEn').checked = d.vision_enabled !== false;
  document.getElementById('plVisPrompt').value = d.vision_prompt || '';
  const visSel = document.getElementById('plVisApi');
  visSel.innerHTML = (d.apis||[]).map(a=>`<option value="${esc(a.id)}">${esc(a.name)} (${esc(a.model)})</option>`).join('');
  visSel.value = d.vision_api_id || '';
  setTag('stVision', d.vision_enabled!==false, '已开启', '已停用');

  document.getElementById('plWsMax').value = d.web_search_max_results ?? 4;
  document.getElementById('plWsMin').value = d.web_search_min_len ?? 3;
  setTag('stWs', !!act.web_search, '当前模型已开联网', '当前模型未开联网');
  document.getElementById('plWsNote').textContent = `当前对话: ${act.name||d.active_api_id}`;

  document.getElementById('plMaxDaily').value = d.max_daily ?? 500;
  document.getElementById('plQuotaStat').textContent = `今日已用: ${d.quota_count||0} / ${d.max_daily||500}`;

  document.getElementById('plTopicEn').checked = !!d.topic_enabled;
  document.getElementById('plTopicIdle').value = d.topic_idle_minutes ?? 60;
  document.getElementById('plTopicSched').value = d.topic_schedule_times || '';
  document.getElementById('plTopicQuiet').value = d.topic_quiet_hours || '';
  document.getElementById('plTopicBars').value = d.topic_bars || '';
  document.getElementById('plTopicKws').value = d.topic_keywords || '';
  const topSel = document.getElementById('plTopicApi');
  topSel.innerHTML = '<option value="">跟随当前对话 API</option>' + (d.apis||[]).map(a=>`<option value="${esc(a.id)}">${esc(a.name)} (${esc(a.model)})</option>`).join('');
  topSel.value = d.topic_api_id || '';
  setTag('stTopic', !!d.topic_enabled, '24h 冲浪中', '已停用');

  renderApiTable(d);
  renderBotsAndSandboxes(d);
}

function renderApiTable(d){
  const tb = document.getElementById('apiBody');
  const bots = d.bots || [], sboxes = d.sandboxes || [];
  const botMap = Object.fromEntries(bots.map(b=>[b.id, b]));
  const pMap = Object.assign({}, d.personas_map || {}, Object.fromEntries((PERSONAS||[]).map(p=>[p.id, p.name||p.id])));
  tb.innerHTML = (d.apis||[]).map(a=>{
    const binds = [];
    for(const s of sboxes){
      const roles = [];
      if(s.active_api_id===a.id) roles.push('<span class="tag t-ok">对话</span>');
      if(s.vision_api_id===a.id) roles.push('<span class="tag t-purp">识图</span>');
      if(s.topic_api_id===a.id) roles.push('<span class="tag t-blue">冲浪</span>');
      if(!roles.length) continue;
      const b = botMap[s.bot_id] || {};
      const botLbl = `${b.name||s.bot_id}(${b.qq||s.bot_id})`;
      const pLbl = pMap[s.active_persona_id] || s.active_persona_id || '-';
      const isCur = s.bot_id===CUR_BOT_ID && s.group_id===CUR_GROUP_ID;
      binds.push(`<div onclick="enterSandbox('${esc(s.bot_id)}','${esc(s.group_id)}')" title="点击切换到此沙箱" style="cursor:pointer;padding:3px 6px;margin:2px 0;border-radius:6px;border:1px solid ${isCur?'#93c5fd':'#e2e8f0'};background:${isCur?'#eff6ff':'#f8fafc'};font-size:11.5px;line-height:1.45">${roles.join(' ')} <strong>${esc(s.name||s.group_id)}</strong>(<code>${esc(s.group_id)}</code>)<br><span class="muted">🤖 ${esc(botLbl)} · 🎭 ${esc(pLbl)}</span></div>`);
    }
    return `<tr>
      <td><strong>${esc(a.name)}</strong><br><span class="muted">${esc(a.id)}</span></td>
      <td><span class="tag t-gray">${esc(a.provider)}</span></td>
      <td><code>${esc(a.model)}</code>${a.extra_prompt?`<br><span class="muted" style="color:var(--primary)">专属提示词 (${a.extra_prompt.length}字)</span>`:''}</td>
      <td>思考: <strong>${esc(a.thinking)}</strong> · 联网: ${a.web_search?'<span style="color:var(--ok-text);font-weight:600">开</span>':'关'}</td>
      <td><code>${esc(a.key_mask)}</code></td>
      <td style="min-width:220px">${binds.length?binds.join(''):'<span class="muted">暂未分配给任何群</span>'}</td>
      <td style="white-space:nowrap">
        <button class="xs primary" onclick="activateApi('${esc(a.id)}','chat')">设为对话</button>
        <button class="xs" onclick="activateApi('${esc(a.id)}','vision')">设为识图</button>
        <button class="xs" onclick="testApi('${esc(a.id)}', this)">测试</button>
        <button class="xs" onclick="openApiModal('${esc(a.id)}')">编辑</button>
        <button class="xs danger" onclick="delApi('${esc(a.id)}')">删</button>
      </td>
    </tr>`;
  }).join('');
}

function renderBotsAndSandboxes(d){
  const bots = d.bots || [], sboxes = d.sandboxes || [], apis = d.apis || [];
  const apiMap = Object.fromEntries(apis.map(a=>[a.id, a.name||a.id]));
  const pMap = Object.fromEntries((PERSONAS||[]).map(p=>[p.id, p.name||p.id]));

  document.getElementById('ovSandboxes').innerHTML = sboxes.map(s=>{
    const isCur = s.bot_id===CUR_BOT_ID && s.group_id===CUR_GROUP_ID;
    return `<div style="display:flex;justify-content:space-between;align-items:center;padding:10px 12px;border:1px solid ${isCur?'#93c5fd':'#e2e8f0'};background:${isCur?'#eff6ff':'#f8fafc'};border-radius:10px;gap:8px">
      <div>
        <strong style="font-size:13px">${esc(s.name)}</strong> <code style="font-size:11px">${esc(s.group_id)}</code>
        <div class="muted">${esc(s.bot_id)} · ${esc(pMap[s.active_persona_id]||s.active_persona_id)} · ${esc(apiMap[s.active_api_id]||s.active_api_id)}</div>
      </div>
      <button class="xs ${isCur?'soft':'primary'}" onclick="enterSandbox('${esc(s.bot_id)}','${esc(s.group_id)}')">${isCur?'当前沙箱':'切换'}</button>
    </div>`;
  }).join('');

  document.getElementById('sbBody').innerHTML = sboxes.map(s=>{
    const isCur = s.bot_id===CUR_BOT_ID && s.group_id===CUR_GROUP_ID;
    return `<tr style="${isCur?'background:#eff6ff':''}">
      <td><span class="tag t-gray">${esc(s.bot_id)}</span></td>
      <td><strong>${esc(s.name)}</strong> ${isCur?'<span class="tag t-blue">当前</span>':''}<br><code>${esc(s.group_id)}</code></td>
      <td>${esc(pMap[s.active_persona_id]||s.active_persona_id)}</td>
      <td>${esc(apiMap[s.active_api_id]||s.active_api_id)}</td>
      <td class="muted">${s.reply_mode==='patrol'?`巡视 ${s.patrol_prob??30}%`:'仅@'} · 斗图 ${s.meme_send_prob??35}%</td>
      <td>${s.enabled!==false?'<span class="tag t-ok">运行中</span>':'<span class="tag t-gray">已停用</span>'}</td>
      <td style="white-space:nowrap">
        <button class="xs primary" onclick="enterSandbox('${esc(s.bot_id)}','${esc(s.group_id)}')">进入</button>
        <button class="xs" onclick="openSandboxModal('${esc(s.bot_id)}','${esc(s.group_id)}')">编辑</button>
        <button class="xs danger" onclick="delSandbox('${esc(s.bot_id)}','${esc(s.group_id)}')">删</button>
      </td>
    </tr>`;
  }).join('');

  document.getElementById('botBody').innerHTML = bots.map(b=>{
    const isCur = b.id===CUR_BOT_ID;
    return `<tr style="${isCur?'background:#eff6ff':''}">
      <td><strong>${esc(b.name)}</strong> ${isCur?'<span class="tag t-blue">当前</span>':''}<br><span class="muted">${esc(b.id)}</span></td>
      <td><code>${esc(b.qq)}</code></td>
      <td><code>${esc(b.group_id)}</code></td>
      <td><code>${esc(b.ws_url)}</code></td>
      <td>${b.enabled!==false?'<span class="tag t-ok">已启用</span>':'<span class="tag t-gray">已停用</span>'}</td>
      <td style="white-space:nowrap">
        <button class="xs primary" onclick="enterSandbox('${esc(b.id)}','')">切换</button>
        <button class="xs" onclick="openBotModal('${esc(b.id)}')">编辑</button>
        ${b.id==='default'?'':`<button class="xs danger" onclick="delBot('${esc(b.id)}')">删</button>`}
      </td>
    </tr>`;
  }).join('');
}

function enterSandbox(bid, gid){
  CUR_BOT_ID = bid || 'default';
  CUR_GROUP_ID = gid || '';
  localStorage.setItem('qqbot_cur_bot', CUR_BOT_ID);
  localStorage.setItem('qqbot_cur_group', CUR_GROUP_ID);
  toast('已切换到沙箱 ' + CUR_BOT_ID + (gid ? ':'+gid : ''), 'ok');
  refreshAll();
}

function fillSelectOptions(el, list, labelFn){
  el.innerHTML = list.map(x=>`<option value="${esc(x.id)}">${esc(labelFn(x))}</option>`).join('');
}

function openSandboxModal(bid, gid){
  const bots = (STATE&&STATE.bots)||[], apis = (STATE&&STATE.apis)||[];
  fillSelectOptions(document.getElementById('sbBotId'), bots, b=>`${b.name} (${b.qq})`);
  fillSelectOptions(document.getElementById('sbApi'), apis, a=>`${a.name} (${a.model})`);
  fillSelectOptions(document.getElementById('sbVision'), apis, a=>a.name);
  fillSelectOptions(document.getElementById('sbPersona'), PERSONAS, p=>`${p.name} (${p.id})`);
  if(bid && gid){
    const s = ((STATE&&STATE.sandboxes)||[]).find(x=>x.bot_id===bid && x.group_id===gid);
    if(s){
      document.getElementById('sbModalTitle').textContent = `编辑群沙箱: ${s.name}`;
      document.getElementById('sbBotId').value = s.bot_id;
      document.getElementById('sbGroupId').value = s.group_id;
      document.getElementById('sbName').value = s.name||'';
      document.getElementById('sbApi').value = s.active_api_id||'';
      document.getElementById('sbVision').value = s.vision_api_id||'';
      document.getElementById('sbPersona').value = s.active_persona_id||'';
      document.getElementById('sbEnabled').checked = s.enabled!==false;
    }
  } else {
    document.getElementById('sbModalTitle').textContent = '新增群聊沙箱';
    document.getElementById('sbBotId').value = CUR_BOT_ID;
    document.getElementById('sbGroupId').value = '';
    document.getElementById('sbName').value = '';
    document.getElementById('sbApi').value = (STATE&&STATE.active_api_id)||'';
    document.getElementById('sbVision').value = (STATE&&STATE.vision_api_id)||'';
    document.getElementById('sbPersona').value = (STATE&&STATE.active_persona_id)||'';
    document.getElementById('sbEnabled').checked = true;
  }
  openModal('mSandbox');
  setTimeout(()=>document.getElementById('sbGroupId').focus(), 80);
}
async function saveSandbox(){
  const payload = {
    bot_id: document.getElementById('sbBotId').value,
    group_id: document.getElementById('sbGroupId').value.trim(),
    name: document.getElementById('sbName').value.trim(),
    active_api_id: document.getElementById('sbApi').value,
    vision_api_id: document.getElementById('sbVision').value,
    active_persona_id: document.getElementById('sbPersona').value,
    enabled: document.getElementById('sbEnabled').checked,
  };
  const r = await api('/api/sandboxes/save', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  if(r.ok){
    closeModals();
    toast('群沙箱已保存并生效', 'ok');
    CUR_BOT_ID = payload.bot_id; CUR_GROUP_ID = payload.group_id;
    localStorage.setItem('qqbot_cur_bot', CUR_BOT_ID);
    localStorage.setItem('qqbot_cur_group', CUR_GROUP_ID);
    refreshAll();
  } else toast('保存失败: ' + r.error, 'bad');
}
async function delSandbox(bid, gid){
  if(!confirm(`确定删除群沙箱 ${bid}:${gid} 吗？`)) return;
  const r = await api('/api/sandboxes/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({bot_id:bid, group_id:gid})});
  toast(r.ok ? '已删除群沙箱' : ('失败: '+r.error), r.ok?'ok':'bad');
  if(CUR_GROUP_ID===gid) CUR_GROUP_ID = '';
  refreshAll();
}

function openBotModal(id){
  const apis = (STATE&&STATE.apis)||[];
  fillSelectOptions(document.getElementById('bApi'), apis, a=>`${a.name} (${a.model})`);
  fillSelectOptions(document.getElementById('bVision'), apis, a=>a.name);
  fillSelectOptions(document.getElementById('bPersona'), PERSONAS, p=>`${p.name} (${p.id})`);
  const b = id ? ((STATE&&STATE.bots)||[]).find(x=>x.id===id) : null;
  if(b){
    document.getElementById('botModalTitle').textContent = '编辑 Bot: ' + b.name;
    document.getElementById('bId').value = b.id;
    document.getElementById('bName').value = b.name||'';
    document.getElementById('bQq').value = b.qq||'';
    document.getElementById('bGroup').value = b.group_id||'';
    document.getElementById('bWsUrl').value = b.ws_url||'';
    document.getElementById('bWsToken').value = b.ws_token||'';
    document.getElementById('bApi').value = b.active_api_id||'';
    document.getElementById('bVision').value = b.vision_api_id||'';
    document.getElementById('bPersona').value = b.active_persona_id||'';
    document.getElementById('bEnabled').checked = b.enabled!==false;
  } else {
    document.getElementById('botModalTitle').textContent = '新增 QQBot 实例';
    ['bId','bName','bQq','bGroup','bWsUrl','bWsToken'].forEach(i=>document.getElementById(i).value='');
    document.getElementById('bEnabled').checked = true;
  }
  openModal('mBot');
}
async function saveBot(){
  const payload = {
    id: document.getElementById('bId').value.trim(),
    name: document.getElementById('bName').value.trim(),
    qq: document.getElementById('bQq').value.trim(),
    group_id: document.getElementById('bGroup').value.trim(),
    ws_url: document.getElementById('bWsUrl').value.trim(),
    ws_token: document.getElementById('bWsToken').value.trim(),
    active_api_id: document.getElementById('bApi').value,
    vision_api_id: document.getElementById('bVision').value,
    active_persona_id: document.getElementById('bPersona').value,
    enabled: document.getElementById('bEnabled').checked,
  };
  const r = await api('/api/bots/save', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  if(r.ok){ closeModals(); toast('Bot 已保存: ' + r.id, 'ok'); CUR_BOT_ID=r.id; CUR_GROUP_ID=''; localStorage.setItem('qqbot_cur_bot',CUR_BOT_ID); refreshAll(); }
  else toast('失败: ' + r.error, 'bad');
}
async function delBot(id){
  if(!confirm('确定删除 Bot 实例 ' + id + ' 吗？')) return;
  const r = await api('/api/bots/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({id})});
  toast(r.ok ? '已删除 Bot' : ('失败: '+r.error), r.ok?'ok':'bad');
  if(CUR_BOT_ID===id){ CUR_BOT_ID='default'; CUR_GROUP_ID=''; }
  refreshAll();
}

function onProvChange(){
  const p = document.getElementById('fProv').value;
  const map = {
    openai:['deepseek-ai/DeepSeek-V3.2','deepseek-chat','gpt-4o-mini'],
    gemini:['gemini-3.5-flash-lite','gemini-3.6-flash','gemini-4-hydrogen'],
    zhipu:['glm-5.3-flash','glm-4.5-flash']
  };
  document.getElementById('modelPresets').innerHTML = (map[p]||[]).map(m=>`<span class="chip" onclick="document.getElementById('fModel').value='${m}'">${m}</span>`).join('');
  if(p==='zhipu' && !document.getElementById('fBase').value) document.getElementById('fBase').value='https://open.bigmodel.cn/api/paas/v4/chat/completions';
  if(p==='gemini') document.getElementById('fBase').value='';
}
function openApiModal(id){
  const a = id ? ((STATE&&STATE.apis)||[]).find(x=>x.id===id) : null;
  if(a){
    document.getElementById('apiModalTitle').textContent = '编辑 API: ' + a.name;
    document.getElementById('fId').value = a.id;
    document.getElementById('fName').value = a.name;
    document.getElementById('fProv').value = a.provider;
    onProvChange();
    document.getElementById('fBase').value = a.base_url||'';
    document.getElementById('fModel').value = a.model||'';
    document.getElementById('fThink').value = a.thinking||'medium';
    document.getElementById('fSearch').value = a.web_search?'true':'false';
    document.getElementById('fEngine').value = a.search_engine||'search_std';
    document.getElementById('fExtraPrompt').value = a.extra_prompt||'';
    document.getElementById('fKey').value = '';
  } else {
    document.getElementById('apiModalTitle').textContent = '导入 / 新增 API';
    ['fId','fName','fBase','fKey','fModel','fExtraPrompt'].forEach(i=>document.getElementById(i).value='');
    document.getElementById('fProv').value = 'openai';
    document.getElementById('fThink').value = 'medium';
    document.getElementById('fSearch').value = 'true';
    onProvChange();
  }
  openModal('mApi');
}
async function saveApi(){
  const payload = {
    id: document.getElementById('fId').value.trim(),
    name: document.getElementById('fName').value.trim(),
    provider: document.getElementById('fProv').value,
    base_url: document.getElementById('fBase').value.trim(),
    api_key: document.getElementById('fKey').value.trim(),
    model: document.getElementById('fModel').value.trim(),
    thinking: document.getElementById('fThink').value,
    web_search: document.getElementById('fSearch').value === 'true',
    search_engine: document.getElementById('fEngine').value,
    extra_prompt: document.getElementById('fExtraPrompt').value.trim(),
  };
  const r = await api('/api/apis/save', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  if(r.ok){ closeModals(); toast('已保存 API: ' + r.id, 'ok'); loadStatus(); }
  else toast('失败: ' + r.error, 'bad');
}
async function activateApi(id, role){
  toast('正在应用到当前群沙箱...');
  const r = await api('/api/apis/activate', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({id, role, bot_id:CUR_BOT_ID, group_id:CUR_GROUP_ID})});
  toast(r.ok ? '已切换生效' : ('失败: ' + r.error), r.ok?'ok':'bad');
  loadStatus();
}
async function testApi(id, btn){
  if(btn){ btn.disabled=true; btn.textContent='测试中...'; }
  try{
    const r = await api('/api/apis/test', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({id})});
    toast(r.ok ? `✅ ${id} 正常 (${r.latency_ms}ms): ${r.reply}` : `❌ ${id} 失败: ${r.error}`, r.ok?'ok':'bad');
  } finally { if(btn){ btn.disabled=false; btn.textContent='测试'; } }
}
async function delApi(id){
  if(!confirm('确定删除 API ' + id + ' 吗？')) return;
  const r = await api('/api/apis/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({id})});
  toast(r.ok ? '已删除 API' : ('失败: '+r.error), r.ok?'ok':'bad');
  loadStatus();
}

function collectPluginPayload(scope){
  const p = {bot_id:CUR_BOT_ID, group_id:CUR_GROUP_ID};
  if(scope==='patrol'||scope==='all'){
    p.reply_mode = document.getElementById('plPatrolEn').checked ? 'patrol' : 'mention';
    p.patrol_prob = parseInt(document.getElementById('plPatrolProb').value||'30',10);
    p.patrol_cooldown = parseInt(document.getElementById('plPatrolCd').value||'5',10);
    p.max_bubbles = parseInt(document.getElementById('plMaxBubbles').value||'5',10);
  }
  if(scope==='meme'||scope==='all'){
    p.meme_steal = document.getElementById('plMemeEn').checked;
    p.meme_send_prob = parseInt(document.getElementById('plMemeProb').value||'35',10);
    p.meme_steal_cooldown = parseInt(document.getElementById('plMemeCd').value||'10',10);
    p.meme_max_count = parseInt(document.getElementById('plMemeMax').value||'150',10);
    p.meme_keywords = document.getElementById('plMemeKws').value.trim();
  }
  if(scope==='memory'||scope==='all'){
    p.memory_enabled = document.getElementById('plMemEn').checked;
    p.max_group_context = parseInt(document.getElementById('plMaxCtx').value||'25',10);
    p.memory_recall_k = parseInt(document.getElementById('plRecallK').value||'6',10);
    p.memory_max_facts = parseInt(document.getElementById('plMaxFacts').value||'200',10);
  }
  if(scope==='vision'||scope==='all'){
    p.vision_enabled = document.getElementById('plVisEn').checked;
    p.vision_api_id = document.getElementById('plVisApi').value;
    p.vision_prompt = document.getElementById('plVisPrompt').value.trim();
  }
  if(scope==='search'||scope==='all'){
    p.web_search_max_results = parseInt(document.getElementById('plWsMax').value||'4',10);
    p.web_search_min_len = parseInt(document.getElementById('plWsMin').value||'3',10);
  }
  if(scope==='quota'||scope==='all'){
    p.max_daily_requests = parseInt(document.getElementById('plMaxDaily').value||'500',10);
  }
  if(scope==='topic'||scope==='all'){
    p.topic_enabled = document.getElementById('plTopicEn').checked;
    p.topic_idle_minutes = parseInt(document.getElementById('plTopicIdle').value||'60',10);
    p.topic_schedule_times = document.getElementById('plTopicSched').value.trim();
    p.topic_quiet_hours = document.getElementById('plTopicQuiet').value.trim();
    p.topic_api_id = document.getElementById('plTopicApi').value;
    p.topic_bars = document.getElementById('plTopicBars').value.trim();
    p.topic_keywords = document.getElementById('plTopicKws').value.trim();
  }
  return p;
}
async function triggerTopicNow(){
  toast('已下发贴吧冲浪暖群指令，约 10 秒内发送到群...');
  const r = await api('/api/topic/trigger', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({bot_id:CUR_BOT_ID, group_id:CUR_GROUP_ID, at:'now'})});
  toast(r.ok ? '已触发，请留意群消息或日志' : ('触发失败: '+r.error), r.ok?'ok':'bad');
}
async function savePlugin(scope){
  toast('正在保存并热重启...');
  const r = await api('/api/plugins/save', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(collectPluginPayload(scope))});
  toast(r.ok ? '插件配置已保存生效' : ('失败: '+r.error), r.ok?'ok':'bad');
  loadStatus();
}
async function resetQuota(){
  if(!confirm('确定清零今日请求计数吗？')) return;
  const r = await api('/api/quota/reset', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
  toast(r.ok ? '今日额度计数已清零' : ('失败: '+r.error), r.ok?'ok':'bad');
  loadStatus();
}
async function restartService(){
  toast('正在重启 qqbot 服务...');
  const r = await api('/api/service/restart', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
  toast(r.ok ? 'qqbot 服务已重启' : ('重启失败: '+r.error), r.ok?'ok':'bad');
  loadStatus();
}

function updatePersonaCounts(){
  document.getElementById('pTextCnt').textContent = `(${document.getElementById('pText').value.length} 字)`;
  document.getElementById('pProfCnt').textContent = `(${document.getElementById('pProfile').value.length} 字)`;
}
async function loadPersonas(){
  const d = await api('/api/personas?' + scopedQs());
  PERSONAS = d.personas || [];
  document.getElementById('navPerCnt').textContent = PERSONAS.length;
  const editingId = document.getElementById('pId').value;
  document.getElementById('personaList').innerHTML = PERSONAS.map(p=>{
    const act = p.id === d.active_persona_id;
    const hasProf = !!(p.profile_text||'').trim();
    const initial = (p.name||p.id||'?').slice(0,1);
    return `<div class="p-item ${editingId===p.id?'sel':''}" onclick="editPersona('${esc(p.id)}')">
      <div style="display:flex;gap:10px;align-items:center">
        <div class="p-avatar">${esc(initial)}</div>
        <div style="flex:1;min-width:0">
          <div style="font-weight:700;font-size:13.5px;display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            ${esc(p.name)} ${act?'<span class="tag t-ok">使用中</span>':''}
          </div>
          <div class="muted" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(p.desc||p.id)}</div>
        </div>
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px">
        ${hasProf?'<span class="tag t-purp">含四维档案</span>':'<span class="tag t-gray">仅提示词</span>'}
        <div style="display:flex;gap:4px" onclick="event.stopPropagation()">
          ${act?'':`<button class="xs primary" onclick="activatePersona('${esc(p.id)}')">启用</button>`}
          ${act?'':`<button class="xs danger" onclick="delPersona('${esc(p.id)}')">删</button>`}
        </div>
      </div>
    </div>`;
  }).join('');
  const sel = document.getElementById('memPersonaSel');
  const cur = sel.value || d.active_persona_id;
  sel.innerHTML = PERSONAS.map(p=>`<option value="${esc(p.id)}">${esc(p.name)} (${esc(p.id)})</option>`).join('');
  sel.value = PERSONAS.some(p=>p.id===cur) ? cur : d.active_persona_id;
  if(!editingId && PERSONAS.length) editPersona(d.active_persona_id || PERSONAS[0].id);
  if(STATE) renderBotsAndSandboxes(STATE);
}
function newPersona(){
  document.getElementById('pFormTitle').textContent = '新建角色卡';
  ['pId','pName','pDesc','pProfile'].forEach(i=>document.getElementById(i).value='');
  document.getElementById('pText').value = '你是QQ群里的群友「角色名」。\n严格依据上方人设档案与群聊上下文自然互动，适合QQ群短气泡阅读。';
  updatePersonaCounts();
}
function editPersona(id){
  const p = PERSONAS.find(x=>x.id===id); if(!p) return;
  document.getElementById('pFormTitle').textContent = '编辑角色卡: ' + p.name;
  document.getElementById('pId').value = p.id;
  document.getElementById('pName').value = p.name;
  document.getElementById('pDesc').value = p.desc||'';
  document.getElementById('pText').value = p.text||'';
  document.getElementById('pProfile').value = p.profile_text||'';
  updatePersonaCounts();
  document.querySelectorAll('.p-item').forEach(el=>el.classList.remove('sel'));
}
async function savePersona(activate){
  const payload = {
    id: document.getElementById('pId').value.trim(),
    name: document.getElementById('pName').value.trim(),
    desc: document.getElementById('pDesc').value.trim(),
    text: document.getElementById('pText').value,
    profile_text: document.getElementById('pProfile').value.trim(),
    activate: !!activate,
    bot_id: CUR_BOT_ID,
    group_id: CUR_GROUP_ID,
  };
  const r = await api('/api/personas/save', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  toast(r.ok ? (activate?'角色卡已保存并应用':'角色卡已保存') : ('失败: '+r.error), r.ok?'ok':'bad');
  if(r.ok){ document.getElementById('pId').value = r.id; await loadStatus(); await loadPersonas(); }
}
async function activatePersona(id){
  toast('正在切换当前群沙箱角色卡...');
  const r = await api('/api/personas/activate', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({id, bot_id:CUR_BOT_ID, group_id:CUR_GROUP_ID})});
  toast(r.ok ? '角色卡已切换生效' : ('失败: '+r.error), r.ok?'ok':'bad');
  await loadStatus(); await loadPersonas();
}
async function delPersona(id){
  if(!confirm('确定删除角色卡 ' + id + ' 吗？')) return;
  const r = await api('/api/personas/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({id})});
  toast(r.ok ? '已删除角色卡' : ('失败: '+r.error), r.ok?'ok':'bad');
  await loadPersonas();
}

function openFactModal(){ document.getElementById('newFactText').value=''; openModal('mFact'); setTimeout(()=>document.getElementById('newFactText').focus(),80); }
async function loadProfiles(){
  const pid = document.getElementById('memPersonaSel').value || (STATE&&STATE.active_persona_id) || 'xuezhi';
  const d = await api('/api/profiles?persona_id=' + encodeURIComponent(pid) + '&' + scopedQs());
  const facts = d.facts || [];
  document.getElementById('factsCount').textContent = facts.length + ' 条';
  document.getElementById('factsBody').innerHTML = facts.map(f=>`<tr>
    <td class="muted">${esc(f.ts||'')}</td>
    <td>${esc(f.name||'全局')} <span class="tag t-gray">${f.source==='manual'?'手动':'自动'}</span></td>
    <td style="font-weight:500">${esc(f.content||'')}</td>
    <td><span class="tag t-warn">★${f.importance||3}</span></td>
    <td><button class="xs danger" onclick="delFact('${esc(f.id)}')">删</button></td>
  </tr>`).join('') || '<tr><td colspan="5" class="muted" style="text-align:center;padding:24px">暂无长期事实记忆，点击右上角「+ 手动添加记忆」或在群里 @bot 说「记住 xxx」</td></tr>';

  const entries = Object.entries(d.profiles || {}).sort((a,b)=>(b[1].interactions||0)-(a[1].interactions||0));
  document.getElementById('profileBody').innerHTML = entries.map(([uid,p])=>`<tr>
    <td><strong>${esc(p.name||uid)}</strong><br><span class="muted">${esc(uid)}</span></td>
    <td><span class="tag t-blue">${esc(p.relationship||'初见群友')}</span></td>
    <td>${(p.tags||[]).map(t=>`<span class="tag t-gray" style="margin:1px">${esc(t)}</span>`).join('')||'<span class="muted">-</span>'}</td>
    <td style="max-width:340px">${esc(p.impression||'暂无')}</td>
    <td><strong>${p.interactions||0}</strong> / <span class="muted">${p.messages_seen||0}</span></td>
    <td><button class="xs danger" onclick="resetProfile('${esc(uid)}')">重置</button></td>
  </tr>`).join('') || '<tr><td colspan="6" class="muted" style="text-align:center;padding:24px">该角色在此群沙箱下暂无群友印象档案</td></tr>';
}
async function addFact(){
  const pid = document.getElementById('memPersonaSel').value || (STATE&&STATE.active_persona_id) || 'xuezhi';
  const content = document.getElementById('newFactText').value.trim();
  const importance = parseInt(document.getElementById('newFactImp').value||'5',10);
  if(!content) return;
  const r = await api('/api/facts/add', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({persona_id:pid, bot_id:CUR_BOT_ID, group_id:CUR_GROUP_ID, content, importance})});
  if(r.ok){ closeModals(); toast('已添加到长期记忆', 'ok'); loadProfiles(); loadStatus(); }
  else toast('失败: ' + r.error, 'bad');
}
async function delFact(id){
  const pid = document.getElementById('memPersonaSel').value || (STATE&&STATE.active_persona_id) || 'xuezhi';
  await api('/api/facts/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({persona_id:pid, bot_id:CUR_BOT_ID, group_id:CUR_GROUP_ID, id})});
  toast('已删除该条记忆', 'ok'); loadProfiles(); loadStatus();
}
async function resetProfile(uid){
  const pid = document.getElementById('memPersonaSel').value || 'xuezhi';
  await api('/api/profiles/reset', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({persona_id:pid, bot_id:CUR_BOT_ID, group_id:CUR_GROUP_ID, uid})});
  toast('已重置该群友印象', 'ok'); loadProfiles();
}
async function clearContext(){
  if(!confirm('确定清空该角色在此群的短期聊天缓冲吗？')) return;
  const pid = document.getElementById('memPersonaSel').value || 'xuezhi';
  await api('/api/profiles/reset', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({persona_id:pid, bot_id:CUR_BOT_ID, group_id:CUR_GROUP_ID, clear_context:true})});
  toast('已清空短期群聊缓冲', 'ok');
}

async function loadMemes(){
  const d = await api('/api/memes?' + scopedQs());
  MEMES_CACHE = d.items || [];
  const emos = [...new Set(MEMES_CACHE.map(m=>m.emotion).filter(Boolean))];
  const sel = document.getElementById('memeEmoFilter');
  const cur = sel.value;
  sel.innerHTML = '<option value="">全部情绪 ('+MEMES_CACHE.length+')</option>' + emos.map(e=>`<option value="${esc(e)}">${esc(e)}</option>`).join('');
  sel.value = cur;
  renderMemes();
}
function renderMemes(){
  const emo = document.getElementById('memeEmoFilter').value;
  const list = emo ? MEMES_CACHE.filter(m=>m.emotion===emo) : MEMES_CACHE;
  const g = document.getElementById('memeGrid');
  if(!list.length){ g.innerHTML='<div class="muted" style="grid-column:1/-1;text-align:center;padding:30px">当前群沙箱暂无表情包，群里发几张梗图会自动收录并打标~</div>'; return; }
  const qs = scopedQs();
  g.innerHTML = list.map(m=>`<div class="meme-card">
    <img class="meme-img" src="/api/memes/file?name=${encodeURIComponent(m.file)}&${qs}" loading="lazy">
    <div style="margin-top:8px;display:flex;justify-content:space-between;align-items:center">
      <span class="tag t-purp">${esc(m.emotion)}</span>
      <span class="muted">用过 ${m.used||0} 次</span>
    </div>
    <div style="font-size:12.5px;font-weight:600;margin:5px 0 2px">${esc(m.desc||'')}</div>
    <div class="muted" style="font-size:11.5px">${esc((m.tags||[]).join(' · '))}</div>
    <div style="margin-top:8px;display:flex;justify-content:space-between;align-items:center;padding-top:6px;border-top:1px solid #f1f5f9">
      <span class="muted" style="font-size:11px">${esc(m.from_name||'')}</span>
      <button class="xs danger" onclick="delMeme('${esc(m.id)}')">删除</button>
    </div>
  </div>`).join('');
}
async function delMeme(id){
  await api('/api/memes/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({id, bot_id:CUR_BOT_ID, group_id:CUR_GROUP_ID})});
  toast('已删除表情包', 'ok'); loadMemes(); loadStatus();
}

function renderLogRows(items){
  if(!items.length) return '<div class="muted" style="text-align:center;padding:28px">暂无对话记录</div>';
  const clsMap = {bot_reply:'t-ok', mention:'t-blue', vision:'t-purp', error:'t-bad', meme_send:'t-warn', meme_steal:'t-warn', topic_surf:'t-blue'};
  const lblMap = {bot_reply:'机器人回复', mention:'@提问', vision:'识图', error:'异常', meme_send:'斗图', meme_steal:'偷图', topic_surf:'贴吧暖群', ambient:'群聊'};
  return items.map(it=>{
    const cls = clsMap[it.type] || 't-gray';
    const lbl = lblMap[it.type] || it.type;
    const extra = [it.model?esc(it.model):'', it.latency_ms?`${it.latency_ms}ms`:''].filter(Boolean).join(' · ');
    return `<div class="log-row">
      <div class="log-meta"><span class="tag ${cls}">${lbl}</span><strong>${esc(it.name||it.uid)}</strong><span>${esc(it.ts)}${extra?' · '+extra:''}</span></div>
      <div class="log-body">${esc(it.text)}</div>
    </div>`;
  }).join('');
}
async function loadOverviewLogs(){
  const d = await api(`/api/logs?type=all&limit=8&${scopedQs()}`);
  document.getElementById('ovLogs').innerHTML = renderLogRows(d.items||[]);
}
async function loadLogs(){
  const t = document.getElementById('logType').value;
  const u = document.getElementById('logUid').value;
  const q = encodeURIComponent(document.getElementById('logSearch').value.trim());
  const d = await api(`/api/logs?type=${t}&uid=${encodeURIComponent(u)}&q=${q}&limit=150&${scopedQs()}`);
  const sel = document.getElementById('logUid');
  const cur = sel.value;
  sel.innerHTML = '<option value="">全部群友</option>' + (d.users||[]).map(x=>`<option value="${esc(x.uid)}">${esc(x.name)} (${esc(x.uid)})</option>`).join('');
  sel.value = cur;
  document.getElementById('logList').innerHTML = renderLogRows(d.items||[]);
}

refreshAll();
setInterval(()=>{
  if(CUR_TAB==='logs' && document.getElementById('autoRefresh').checked) loadLogs();
}, 5000);
</script>
</body>
</html>"""


class AdminHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _is_authed(self) -> bool:
        secret = get_admin_password()
        hdr_pw = self.headers.get("X-Admin-Password", "")
        if hdr_pw and secret and hmac.compare_digest(hdr_pw, secret):
            return True
        raw = self.headers.get("Cookie", "")
        if not raw:
            return False
        c = cookies.SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return False
        m = c.get(COOKIE_NAME)
        return bool(m and verify_session(m.value, secret))

    def _send_html(self, code: int, body: str):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, code: int, obj: dict):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or "0")
        return self.rfile.read(min(n, 2 * 1024 * 1024)) if n > 0 else b""

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/login":
            self._send_html(200, LOGIN_HTML.replace("{ERR}", ""))
            return
        if path == "/logout":
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Set-Cookie", f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
            self.end_headers()
            return

        if not self._is_authed():
            if path.startswith("/api/"):
                self._send_json(401, {"ok": False, "error": "unauthorized"})
            else:
                self.send_response(302)
                self.send_header("Location", "/login")
                self.end_headers()
            return

        if path == "/":
            self._send_html(200, DASHBOARD_HTML)
            return

        qs = urllib.parse.parse_qs(parsed.query)
        bot_id = (qs.get("bot_id") or ["default"])[0]
        group_id = (qs.get("group_id") or [""])[0]

        if path == "/api/status":
            cfg, bots, bcfg, sboxes_map, _, sb = resolve_context(bot_id, group_id)
            bid = bcfg["id"]
            gid = str(sb.get("group_id") or "")
            apis_masked = [
                {**{k: v for k, v in a.items() if k != "api_key"}, "key_mask": mask_key(a.get("api_key", ""))}
                for a in cfg.get("apis", [])
            ]
            _, _, pid, pname, _, max_daily = botmod.get_active_settings(bid, gid)
            qdata = read_json_safe(QUOTA_FILE, {"date": "", "count": 0})
            _, svc_out = run_cmd(["sudo", "systemctl", "is-active", "qqbot"])
            _, mem_out = run_cmd(["free", "-h"])
            mem_line = " | ".join(ln.strip() for ln in mem_out.splitlines()[1:3]) if mem_out else ""
            memes_dir = botmod.memes_dir_for(bid, gid)
            mem_obj = botmod.load_memory(botmod.memory_path_for(pid, bid, gid))
            self._send_json(
                200,
                {
                    "ok": True,
                    "service_status": svc_out or "unknown",
                    "bot_id": bid,
                    "group_id": gid,
                    "bots": bots,
                    "sandboxes": list(sboxes_map.values()),
                    "active_api_id": sb.get("active_api_id") or cfg.get("active_api_id", ""),
                    "vision_api_id": sb.get("vision_api_id") or cfg.get("vision_api_id", ""),
                    "active_persona_id": pid,
                    "active_persona_name": pname,
                    "reply_mode": sb.get("reply_mode", "patrol"),
                    "patrol_prob": int(sb.get("patrol_prob", 30) if sb.get("patrol_prob") is not None else 30),
                    "patrol_cooldown": int(sb.get("patrol_cooldown", 5) if sb.get("patrol_cooldown") is not None else 5),
                    "max_bubbles": int(sb.get("max_bubbles", 5) or 5),
                    "meme_steal": bool(sb.get("meme_steal", True)),
                    "meme_send_prob": int(sb.get("meme_send_prob", 35) if sb.get("meme_send_prob") is not None else 35),
                    "meme_steal_cooldown": int(sb.get("meme_steal_cooldown", 10) if sb.get("meme_steal_cooldown") is not None else 10),
                    "meme_max_count": int(sb.get("meme_max_count", 150) or 150),
                    "meme_keywords": sb.get("meme_keywords") or ["斗图", "表情包", "来张图", "发张图"],
                    "meme_count": len(botmod.load_memes(memes_dir)),
                    "facts_count": len(mem_obj.get("facts") or []),
                    "memory_enabled": bool(sb.get("memory_enabled", True)),
                    "max_group_context": int(sb.get("max_group_context", 25) or 25),
                    "memory_recall_k": int(sb.get("memory_recall_k", 6) if sb.get("memory_recall_k") is not None else 6),
                    "memory_max_facts": int(sb.get("memory_max_facts", 200) or 200),
                    "vision_enabled": bool(sb.get("vision_enabled", True)),
                    "vision_prompt": str(sb.get("vision_prompt") or "请简洁准确地描述图片里的核心内容，如有文字请完整提取关键文字。"),
                    "web_search_max_results": int(sb.get("web_search_max_results", 4) or 4),
                    "web_search_min_len": int(sb.get("web_search_min_len", 3) or 3),
                    "topic_enabled": bool(sb.get("topic_enabled", False)),
                    "topic_idle_minutes": int(sb.get("topic_idle_minutes", 60) if sb.get("topic_idle_minutes") is not None else 60),
                    "topic_schedule_times": str(sb.get("topic_schedule_times") or ""),
                    "topic_api_id": str(sb.get("topic_api_id") or ""),
                    "topic_bars": str(sb.get("topic_bars") or ""),
                    "topic_keywords": str(sb.get("topic_keywords") or ""),
                    "topic_quiet_hours": str(sb.get("topic_quiet_hours") or ""),
                    "personas_map": {p["id"]: (p.get("name") or p["id"]) for p in list_personas_with_text()},
                    "max_daily": max_daily,
                    "quota_count": int(qdata.get("count", 0)),
                    "quota_date": qdata.get("date", "-"),
                    "apis": apis_masked,
                    "memory_summary": mem_line,
                },
            )
            return

        if path == "/api/personas":
            _, _, _, _, _, sb = resolve_context(bot_id, group_id)
            self._send_json(
                200,
                {
                    "ok": True,
                    "active_persona_id": sb.get("active_persona_id", "xuezhi"),
                    "personas": list_personas_with_text(),
                },
            )
            return

        if path == "/api/profiles":
            _, _, bcfg, _, _, sb = resolve_context(bot_id, group_id)
            gid = str(sb.get("group_id") or "")
            pid = (qs.get("persona_id") or [sb.get("active_persona_id", "xuezhi")])[0]
            mem = botmod.load_memory(botmod.memory_path_for(pid, bcfg["id"], gid))
            self._send_json(
                200,
                {
                    "ok": True,
                    "persona_id": pid,
                    "profiles": mem.get("profiles", {}),
                    "facts": list(reversed(mem.get("facts") or [])),
                },
            )
            return

        if path == "/api/memes":
            _, _, bcfg, _, _, sb = resolve_context(bot_id, group_id)
            mdir = botmod.memes_dir_for(bcfg["id"], str(sb.get("group_id") or ""))
            self._send_json(200, {"ok": True, "items": list(reversed(botmod.load_memes(mdir)))})
            return

        if path == "/api/memes/file":
            _, _, bcfg, _, _, sb = resolve_context(bot_id, group_id)
            mdir = botmod.memes_dir_for(bcfg["id"], str(sb.get("group_id") or ""))
            fname = os.path.basename((qs.get("name") or [""])[0])
            fpath = os.path.join(mdir, fname)
            if not fname or not os.path.exists(fpath):
                self._send_json(404, {"ok": False, "error": "not found"})
                return
            ext = os.path.splitext(fname)[1].lower()
            ctype = {".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}.get(ext, "image/jpeg")
            with open(fpath, "rb") as f:
                raw = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if path == "/api/logs":
            _, _, bcfg, _, _, sb = resolve_context(bot_id, group_id)
            bid = bcfg["id"]
            gid = str(sb.get("group_id") or "")
            log_type = (qs.get("type") or ["all"])[0]
            uid = (qs.get("uid") or [""])[0]
            q = (qs.get("q") or [""])[0]
            limit = min(int((qs.get("limit") or ["150"])[0] or "150"), 500)
            pid = sb.get("active_persona_id", "xuezhi")
            mem = botmod.load_memory(botmod.memory_path_for(pid, bid, gid))
            users = [{"uid": u, "name": p.get("name", u)} for u, p in mem.get("profiles", {}).items()]
            self._send_json(200, {"ok": True, "items": read_chat_logs(log_type, uid, q, limit, bot_id=bid, group_id=gid), "users": users})
            return

        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path

        if path == "/login":
            raw = self._read_body().decode("utf-8", errors="replace")
            form = urllib.parse.parse_qs(raw)
            pw = (form.get("password") or [""])[0]
            secret = get_admin_password()
            if secret and hmac.compare_digest(pw, secret):
                exp = int(datetime.datetime.now(TZ).timestamp()) + SESSION_TTL
                tok = sign_session(exp, secret)
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie", f"{COOKIE_NAME}={tok}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Lax")
                self.end_headers()
                return
            self._send_html(401, LOGIN_HTML.replace("{ERR}", '<div class="err">密码错误，请重试</div>'))
            return

        if not self._is_authed():
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return

        if path == "/api/deploy":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            fname = (qs.get("file") or [""])[0]
            if fname not in ("bot.py", "admin.py"):
                self._send_json(400, {"ok": False, "error": "invalid target file"})
                return
            raw = self._read_body()
            if not raw:
                self._send_json(400, {"ok": False, "error": "empty body"})
                return
            target = os.path.join(HERE, fname)
            tmp = target + ".deploy_tmp"
            with open(tmp, "wb") as f:
                f.write(raw)
            rc, out = run_cmd([sys.executable, "-m", "py_compile", tmp])
            if rc != 0:
                os.remove(tmp)
                self._send_json(400, {"ok": False, "error": f"compile failed: {out}"})
                return
            os.replace(tmp, target)
            if fname == "bot.py":
                importlib.reload(botmod)
                rc2, out2 = run_cmd(["sudo", "systemctl", "restart", "qqbot"])
                self._send_json(200, {"ok": rc2 == 0, "file": fname, "restarted": "qqbot", "error": out2 if rc2 != 0 else ""})
            else:
                self._send_json(200, {"ok": True, "file": fname, "restarted": "qqbot-admin(1s)"})
                threading.Timer(1.0, lambda: subprocess.Popen(["sudo", "systemctl", "restart", "qqbot-admin"])).start()
            return

        try:
            data = json.loads(self._read_body().decode("utf-8") or "{}")
        except Exception:
            self._send_json(400, {"ok": False, "error": "invalid json"})
            return

        if path == "/api/service/restart":
            rc, out = run_cmd(["sudo", "systemctl", "restart", "qqbot"])
            self._send_json(200, {"ok": rc == 0, "error": out if rc != 0 else ""})
            return

        if path == "/api/quota/reset":
            write_json_atomic(QUOTA_FILE, {"date": botmod.today_str(), "count": 0})
            self._send_json(200, {"ok": True})
            return

        if path == "/api/topic/trigger":
            _, _, _, sboxes, skey, sb = resolve_context(str(data.get("bot_id") or "default"), str(data.get("group_id") or ""))
            sb["topic_trigger_at"] = str(data.get("at") or "now").strip()
            if data.get("topic_api_id"):
                sb["topic_api_id"] = str(data["topic_api_id"]).strip()
            sboxes[skey] = sb
            write_json_atomic(botmod.SANDBOXES_FILE, sboxes, mode=0o600)
            self._send_json(200, {"ok": True, "key": skey, "at": sb["topic_trigger_at"]})
            return

        if path == "/api/sandboxes/save":
            bid = str(data.get("bot_id") or "default").strip()
            gid = re.sub(r"[^0-9]", "", str(data.get("group_id") or "").strip())
            if not gid:
                self._send_json(400, {"ok": False, "error": "QQ 群号不能为空（纯数字）"})
                return
            cfg = botmod.load_apis_config()
            bcfg = botmod.get_bot_cfg(bid)
            sboxes = botmod.load_sandboxes_config()
            key = f"{bcfg['id']}:{gid}"
            cur = sboxes.get(key) or botmod._sandbox_defaults(cfg, bcfg, gid)
            cur["bot_id"] = bcfg["id"]
            cur["group_id"] = gid
            cur["name"] = str(data.get("name") or cur.get("name") or f"群 {gid}").strip()
            if "enabled" in data:
                cur["enabled"] = bool(data["enabled"])
            if data.get("active_api_id"):
                cur["active_api_id"] = str(data["active_api_id"]).strip()
            if data.get("vision_api_id"):
                cur["vision_api_id"] = str(data["vision_api_id"]).strip()
            if data.get("active_persona_id"):
                cur["active_persona_id"] = str(data["active_persona_id"]).strip()
            sboxes[key] = cur
            write_json_atomic(botmod.SANDBOXES_FILE, sboxes, mode=0o600)
            rc, out = run_cmd(["sudo", "systemctl", "restart", "qqbot"])
            self._send_json(200, {"ok": rc == 0, "key": key, "error": out if rc != 0 else ""})
            return

        if path == "/api/sandboxes/delete":
            bid = str(data.get("bot_id") or "default").strip()
            gid = str(data.get("group_id") or "").strip()
            sboxes = botmod.load_sandboxes_config()
            same_bot = [k for k, v in sboxes.items() if v.get("bot_id") == bid]
            key = f"{bid}:{gid}"
            if len(same_bot) <= 1 and key in same_bot:
                self._send_json(400, {"ok": False, "error": "每个 Bot 至少保留一个群沙箱"})
                return
            if key in sboxes:
                del sboxes[key]
                write_json_atomic(botmod.SANDBOXES_FILE, sboxes, mode=0o600)
            run_cmd(["sudo", "systemctl", "restart", "qqbot"])
            self._send_json(200, {"ok": True})
            return

        if path == "/api/bots/save":
            bots = botmod.load_bots_config()
            cfg = botmod.load_apis_config()
            bid = re.sub(r"[^a-zA-Z0-9_-]", "", str(data.get("id") or "").strip()) or f"bot{len(bots) + 1}"
            qq = str(data.get("qq") or "").strip()
            gid = str(data.get("group_id") or "").strip()
            ws_url = str(data.get("ws_url") or "").strip()
            if not qq or not gid or not ws_url:
                self._send_json(400, {"ok": False, "error": "QQ号、主群号、WS地址不能为空"})
                return
            existing = next((b for b in bots if b.get("id") == bid), None)
            entry = {
                "id": bid,
                "name": str(data.get("name") or bid).strip(),
                "enabled": bool(data.get("enabled", True)),
                "qq": qq,
                "group_id": gid,
                "ws_url": ws_url,
                "ws_token": str(data.get("ws_token") or (existing.get("ws_token", "") if existing else "")).strip(),
                "active_api_id": str(data.get("active_api_id") or (existing.get("active_api_id") if existing else cfg.get("active_api_id", ""))).strip(),
                "vision_api_id": str(data.get("vision_api_id") or (existing.get("vision_api_id") if existing else cfg.get("vision_api_id", ""))).strip(),
                "active_persona_id": str(data.get("active_persona_id") or (existing.get("active_persona_id") if existing else cfg.get("active_persona_id", "xuezhi"))).strip(),
                "reply_mode": existing.get("reply_mode", "patrol") if existing else "patrol",
                "patrol_prob": existing.get("patrol_prob", 30) if existing else 30,
                "patrol_cooldown": existing.get("patrol_cooldown", 10) if existing else 10,
            }
            if existing:
                existing.update(entry)
            else:
                bots.append(entry)
            write_json_atomic(botmod.BOTS_FILE, bots, mode=0o600)
            botmod.load_sandboxes_config()
            rc, out = run_cmd(["sudo", "systemctl", "restart", "qqbot"])
            self._send_json(200, {"ok": rc == 0, "id": bid, "error": out if rc != 0 else ""})
            return

        if path == "/api/bots/delete":
            bid = str(data.get("id") or "").strip()
            if bid == "default":
                self._send_json(400, {"ok": False, "error": "不能删除主机器人 default"})
                return
            bots = [b for b in botmod.load_bots_config() if b.get("id") != bid]
            write_json_atomic(botmod.BOTS_FILE, bots, mode=0o600)
            sboxes = {k: v for k, v in botmod.load_sandboxes_config().items() if v.get("bot_id") != bid}
            write_json_atomic(botmod.SANDBOXES_FILE, sboxes, mode=0o600)
            run_cmd(["sudo", "systemctl", "restart", "qqbot"])
            self._send_json(200, {"ok": True})
            return

        if path == "/api/apis/save":
            cfg = botmod.load_apis_config()
            apis = cfg.setdefault("apis", [])
            aid = re.sub(r"[^a-zA-Z0-9_-]", "", str(data.get("id") or "").strip())
            prov = str(data.get("provider") or "openai").strip().lower()
            if prov not in ("gemini", "zhipu", "openai"):
                self._send_json(400, {"ok": False, "error": "invalid provider"})
                return
            if not aid:
                aid = f"{prov}-{int(datetime.datetime.now(TZ).timestamp()) % 100000}"
            existing = next((a for a in apis if a.get("id") == aid), None)
            api_key = str(data.get("api_key") or "").strip() or (existing.get("api_key", "") if existing else "")
            if not api_key:
                self._send_json(400, {"ok": False, "error": "API Key 不能为空"})
                return
            entry = {
                "id": aid,
                "name": str(data.get("name") or aid).strip(),
                "provider": prov,
                "base_url": str(data.get("base_url") or "").strip(),
                "api_key": api_key,
                "model": str(data.get("model") or "").strip() or ("glm-5.3-flash" if prov == "zhipu" else "gemini-3.5-flash-lite"),
                "thinking": str(data.get("thinking") or "medium").strip().lower(),
                "web_search": bool(data.get("web_search", False)),
                "search_engine": str(data.get("search_engine") or "search_std").strip(),
                "extra_prompt": str(data.get("extra_prompt") or "").strip(),
            }
            if existing:
                existing.update(entry)
            else:
                apis.append(entry)
            write_json_atomic(APIS_FILE, cfg, mode=0o600)
            run_cmd(["sudo", "systemctl", "restart", "qqbot"])
            self._send_json(200, {"ok": True, "id": aid})
            return

        if path == "/api/apis/delete":
            cfg = botmod.load_apis_config()
            aid = str(data.get("id") or "").strip()
            sboxes = botmod.load_sandboxes_config()
            if any(aid in (s.get("active_api_id"), s.get("vision_api_id")) for s in sboxes.values()):
                self._send_json(400, {"ok": False, "error": "有群沙箱正在使用此 API，请先切换后再删除"})
                return
            cfg["apis"] = [a for a in cfg.get("apis", []) if a.get("id") != aid]
            write_json_atomic(APIS_FILE, cfg, mode=0o600)
            self._send_json(200, {"ok": True})
            return

        if path == "/api/apis/test":
            cfg = botmod.load_apis_config()
            aid = str(data.get("id") or "").strip()
            entry = next((a for a in cfg.get("apis", []) if a.get("id") == aid), None)
            if not entry:
                self._send_json(404, {"ok": False, "error": "api not found"})
                return
            imgs = [(TINY_PNG_B64, "image/png")] if data.get("test_image") else None
            prompt = "图片是什么颜色？只回复两个字" if imgs else "只回复OK两个字"
            t0 = datetime.datetime.now(TZ).timestamp()
            try:
                reply = botmod.call_llm(prompt, "你是简洁测试助手。", entry, imgs)
                ms = int((datetime.datetime.now(TZ).timestamp() - t0) * 1000)
                self._send_json(200, {"ok": True, "reply": reply[:200], "latency_ms": ms})
            except Exception as e:
                self._send_json(200, {"ok": False, "error": f"{type(e).__name__}: {str(e)[:250]}"})
            return

        if path == "/api/apis/activate":
            cfg, _, _, sboxes, skey, sb = resolve_context(str(data.get("bot_id") or "default"), str(data.get("group_id") or ""))
            if data.get("max_daily"):
                cfg["max_daily_requests"] = max(1, int(data["max_daily"]))
            aid = str(data.get("id") or "").strip()
            role = str(data.get("role") or "chat").strip()
            if aid:
                if not any(a.get("id") == aid for a in cfg.get("apis", [])):
                    self._send_json(404, {"ok": False, "error": "api not found"})
                    return
                if role == "vision":
                    sb["vision_api_id"] = aid
                else:
                    sb["active_api_id"] = aid
            sboxes[skey] = sb
            write_json_atomic(APIS_FILE, cfg, mode=0o600)
            write_json_atomic(botmod.SANDBOXES_FILE, sboxes, mode=0o600)
            rc, out = run_cmd(["sudo", "systemctl", "restart", "qqbot"])
            self._send_json(200, {"ok": rc == 0, "error": out if rc != 0 else ""})
            return

        if path == "/api/plugins/save":
            cfg, _, _, sboxes, skey, sb = resolve_context(str(data.get("bot_id") or "default"), str(data.get("group_id") or ""))
            if data.get("reply_mode") in ("patrol", "mention"):
                sb["reply_mode"] = data["reply_mode"]
            if "patrol_prob" in data and data["patrol_prob"] is not None:
                sb["patrol_prob"] = max(0, min(100, int(data["patrol_prob"])))
            if "patrol_cooldown" in data and data["patrol_cooldown"] is not None:
                sb["patrol_cooldown"] = max(0, min(120, int(data["patrol_cooldown"])))
            if "max_bubbles" in data and data["max_bubbles"] is not None:
                sb["max_bubbles"] = max(1, min(8, int(data["max_bubbles"])))
            if "meme_steal" in data:
                sb["meme_steal"] = bool(data["meme_steal"])
            if "meme_send_prob" in data and data["meme_send_prob"] is not None:
                sb["meme_send_prob"] = max(0, min(100, int(data["meme_send_prob"])))
            if "meme_steal_cooldown" in data and data["meme_steal_cooldown"] is not None:
                sb["meme_steal_cooldown"] = max(0, min(120, int(data["meme_steal_cooldown"])))
            if "meme_max_count" in data and data["meme_max_count"] is not None:
                sb["meme_max_count"] = max(10, min(500, int(data["meme_max_count"])))
            if "meme_keywords" in data:
                raw_kws = data["meme_keywords"]
                kws = [k.strip() for k in re.split(r"[,，]+", raw_kws) if k.strip()] if isinstance(raw_kws, str) else [str(k).strip() for k in (raw_kws or []) if str(k).strip()]
                sb["meme_keywords"] = kws or ["斗图", "表情包", "来张图", "发张图"]
            if "memory_enabled" in data:
                sb["memory_enabled"] = bool(data["memory_enabled"])
            if "max_group_context" in data and data["max_group_context"] is not None:
                sb["max_group_context"] = max(5, min(50, int(data["max_group_context"])))
            if "memory_recall_k" in data and data["memory_recall_k"] is not None:
                sb["memory_recall_k"] = max(0, min(15, int(data["memory_recall_k"])))
            if "memory_max_facts" in data and data["memory_max_facts"] is not None:
                sb["memory_max_facts"] = max(20, min(500, int(data["memory_max_facts"])))
            if "vision_enabled" in data:
                sb["vision_enabled"] = bool(data["vision_enabled"])
            if "vision_api_id" in data and data["vision_api_id"]:
                vid = str(data["vision_api_id"]).strip()
                if any(a.get("id") == vid for a in cfg.get("apis", [])):
                    sb["vision_api_id"] = vid
            if "vision_prompt" in data and str(data["vision_prompt"] or "").strip():
                sb["vision_prompt"] = str(data["vision_prompt"]).strip()[:300]
            if "web_search_max_results" in data and data["web_search_max_results"] is not None:
                sb["web_search_max_results"] = max(1, min(8, int(data["web_search_max_results"])))
            if "web_search_min_len" in data and data["web_search_min_len"] is not None:
                sb["web_search_min_len"] = max(1, min(20, int(data["web_search_min_len"])))
            if "max_daily_requests" in data and data["max_daily_requests"] is not None:
                cfg["max_daily_requests"] = max(1, min(100000, int(data["max_daily_requests"])))
            if "topic_enabled" in data:
                sb["topic_enabled"] = bool(data["topic_enabled"])
            if "topic_idle_minutes" in data and data["topic_idle_minutes"] is not None:
                v = int(data["topic_idle_minutes"])
                sb["topic_idle_minutes"] = 0 if v <= 0 else max(5, min(1440, v))
            if "topic_schedule_times" in data:
                sb["topic_schedule_times"] = str(data["topic_schedule_times"] or "").strip()[:120]
            if "topic_api_id" in data:
                tid = str(data["topic_api_id"] or "").strip()
                if not tid or any(a.get("id") == tid for a in cfg.get("apis", [])):
                    sb["topic_api_id"] = tid
            if "topic_keywords" in data:
                sb["topic_keywords"] = str(data["topic_keywords"] or "").strip()[:200]
            if "topic_bars" in data:
                sb["topic_bars"] = str(data["topic_bars"] or "").strip()[:300]
            if "topic_quiet_hours" in data:
                sb["topic_quiet_hours"] = str(data["topic_quiet_hours"] or "").strip()[:20]
            sboxes[skey] = sb
            write_json_atomic(APIS_FILE, cfg, mode=0o600)
            write_json_atomic(botmod.SANDBOXES_FILE, sboxes, mode=0o600)
            rc, out = run_cmd(["sudo", "systemctl", "restart", "qqbot"])
            self._send_json(200, {"ok": rc == 0, "error": out if rc != 0 else ""})
            return

        if path == "/api/personas/save":
            pid = re.sub(r"[^a-zA-Z0-9_-]", "", str(data.get("id") or "").strip()) or f"p{int(datetime.datetime.now(TZ).timestamp()) % 100000}"
            name = str(data.get("name") or pid).strip()
            desc = str(data.get("desc") or "").strip()
            text = str(data.get("text") or "").strip()
            if not text:
                self._send_json(400, {"ok": False, "error": "角色卡核心提示词不能为空"})
                return
            idx = read_json_safe(PERSONAS_INDEX, {"personas": []})
            plist = idx.setdefault("personas", [])
            existing = next((p for p in plist if p.get("id") == pid), None)
            if existing:
                existing["name"] = name
                existing["desc"] = desc
            else:
                plist.append({"id": pid, "name": name, "desc": desc})
            write_json_atomic(PERSONAS_INDEX, idx)
            ppath = os.path.join(PERSONAS_DIR, f"{pid}.txt")
            with open(ppath + ".tmp", "w", encoding="utf-8") as f:
                f.write(text + "\n")
            os.replace(ppath + ".tmp", ppath)
            prof_txt = str(data.get("profile_text") or "").strip()
            prof_path = os.path.join(PERSONAS_DIR, f"{pid}_profile.txt")
            if prof_txt:
                with open(prof_path + ".tmp", "w", encoding="utf-8") as f:
                    f.write(prof_txt + "\n")
                os.replace(prof_path + ".tmp", prof_path)
            elif os.path.exists(prof_path):
                os.remove(prof_path)
            old_j = os.path.join(PERSONAS_DIR, f"{pid}_profile.json")
            if os.path.exists(old_j):
                os.remove(old_j)
            _, _, _, sboxes, skey, sb = resolve_context(str(data.get("bot_id") or "default"), str(data.get("group_id") or ""))
            if data.get("activate"):
                sb["active_persona_id"] = pid
                sboxes[skey] = sb
                write_json_atomic(botmod.SANDBOXES_FILE, sboxes, mode=0o600)
            if data.get("activate") or any(s.get("active_persona_id") == pid for s in sboxes.values()):
                run_cmd(["sudo", "systemctl", "restart", "qqbot"])
            self._send_json(200, {"ok": True, "id": pid})
            return

        if path == "/api/personas/activate":
            pid = str(data.get("id") or "").strip()
            if not os.path.exists(os.path.join(PERSONAS_DIR, f"{pid}.txt")):
                self._send_json(404, {"ok": False, "error": "persona not found"})
                return
            _, _, _, sboxes, skey, sb = resolve_context(str(data.get("bot_id") or "default"), str(data.get("group_id") or ""))
            sb["active_persona_id"] = pid
            sboxes[skey] = sb
            write_json_atomic(botmod.SANDBOXES_FILE, sboxes, mode=0o600)
            rc, out = run_cmd(["sudo", "systemctl", "restart", "qqbot"])
            self._send_json(200, {"ok": rc == 0, "error": out if rc != 0 else ""})
            return

        if path == "/api/personas/delete":
            pid = str(data.get("id") or "").strip()
            sboxes = botmod.load_sandboxes_config()
            if any(s.get("active_persona_id") == pid for s in sboxes.values()):
                self._send_json(400, {"ok": False, "error": "有群沙箱正在使用此角色卡，请先切换后再删除"})
                return
            idx = read_json_safe(PERSONAS_INDEX, {"personas": []})
            idx["personas"] = [p for p in idx.get("personas", []) if p.get("id") != pid]
            write_json_atomic(PERSONAS_INDEX, idx)
            for suf in (".txt", "_profile.txt", "_profile.json"):
                fp = os.path.join(PERSONAS_DIR, f"{pid}{suf}")
                if os.path.exists(fp):
                    os.remove(fp)
            self._send_json(200, {"ok": True})
            return

        if path == "/api/memes/delete":
            _, _, bcfg, _, _, sb = resolve_context(str(data.get("bot_id") or "default"), str(data.get("group_id") or ""))
            mdir = botmod.memes_dir_for(bcfg["id"], str(sb.get("group_id") or ""))
            mid = str(data.get("id") or "").strip()
            items = botmod.load_memes(mdir)
            kept = []
            for m in items:
                if m.get("id") == mid:
                    fp = os.path.join(mdir, m.get("file", ""))
                    if os.path.exists(fp):
                        os.remove(fp)
                else:
                    kept.append(m)
            botmod.save_memes(kept, mdir)
            self._send_json(200, {"ok": True})
            return

        if path == "/api/facts/add":
            _, _, bcfg, _, _, sb = resolve_context(str(data.get("bot_id") or "default"), str(data.get("group_id") or ""))
            gid = str(sb.get("group_id") or "")
            pid = str(data.get("persona_id") or sb.get("active_persona_id", "xuezhi")).strip()
            content = str(data.get("content") or "").strip()
            imp = int(data.get("importance") or 3)
            mpath = botmod.memory_path_for(pid, bcfg["id"], gid)
            mem = botmod.load_memory(mpath)
            added = botmod.add_memory_fact(mem, content, name="管理员添加", importance=imp, source="manual", max_facts=int(sb.get("memory_max_facts", 200) or 200))
            if not added:
                self._send_json(400, {"ok": False, "error": "记忆内容至少4个字"})
                return
            botmod.save_memory(mem, mpath)
            self._send_json(200, {"ok": True, "item": added})
            return

        if path == "/api/facts/delete":
            _, _, bcfg, _, _, sb = resolve_context(str(data.get("bot_id") or "default"), str(data.get("group_id") or ""))
            gid = str(sb.get("group_id") or "")
            pid = str(data.get("persona_id") or sb.get("active_persona_id", "xuezhi")).strip()
            fid = str(data.get("id") or "").strip()
            mpath = botmod.memory_path_for(pid, bcfg["id"], gid)
            mem = botmod.load_memory(mpath)
            mem["facts"] = [f for f in (mem.get("facts") or []) if f.get("id") != fid]
            botmod.save_memory(mem, mpath)
            self._send_json(200, {"ok": True})
            return

        if path == "/api/profiles/reset":
            _, _, bcfg, _, _, sb = resolve_context(str(data.get("bot_id") or "default"), str(data.get("group_id") or ""))
            gid = str(sb.get("group_id") or "")
            pid = str(data.get("persona_id") or sb.get("active_persona_id", "xuezhi")).strip()
            mpath = botmod.memory_path_for(pid, bcfg["id"], gid)
            mem = botmod.load_memory(mpath)
            if data.get("clear_context"):
                mem["group_context"] = []
            uid = str(data.get("uid") or "").strip()
            if uid and uid in mem.get("profiles", {}):
                mem["profiles"][uid]["relationship"] = "初见群友"
                mem["profiles"][uid]["impression"] = ""
                mem["profiles"][uid]["tags"] = []
                mem["profiles"][uid]["interactions"] = 0
            botmod.save_memory(mem, mpath)
            self._send_json(200, {"ok": True})
            return

        self._send_json(404, {"ok": False, "error": "not found"})


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", ADMIN_PORT), AdminHandler)
    srv.serve_forever()
