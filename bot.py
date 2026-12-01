import asyncio
import base64
import datetime
import hashlib
import io
import json
import logging
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import websockets
from google import genai

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("qqbot")

OB_URL = os.environ.get("OB11_WS_URL", "ws://127.0.0.1:3001")
OB_TOKEN = os.environ.get("OB11_TOKEN", "")
BOT_QQ = os.environ.get("BOT_QQ", "")
GROUP = os.environ.get("TARGET_GROUP_ID", "")

HERE = os.path.dirname(os.path.abspath(__file__))
APIS_FILE = os.path.join(HERE, "apis.json")
BOTS_FILE = os.path.join(HERE, "bots.json")
BOTS_DATA_DIR = os.path.join(HERE, "bots")
SANDBOXES_FILE = os.path.join(HERE, "sandboxes.json")
SANDBOXES_DIR = os.path.join(HERE, "sandboxes")
PERSONAS_DIR = os.path.join(HERE, "personas")
PERSONAS_INDEX = os.path.join(PERSONAS_DIR, "personas.json")
MEMORIES_DIR = os.path.join(HERE, "memories")
LEGACY_PERSONA_FILE = os.path.join(HERE, "persona.txt")
LEGACY_MEMORY_FILE = os.path.join(HERE, "memory.json")
QUOTA_FILE = os.path.join(HERE, "quota.json")
CHAT_LOG_FILE = os.path.join(HERE, "chat_log.jsonl")
MEMES_DIR = os.path.join(HERE, "memes")
MEMES_INDEX = os.path.join(MEMES_DIR, "index.json")
TZ = ZoneInfo("Asia/Shanghai")

MAX_GROUP_CONTEXT = 25
MAX_RECENT_LINES_PER_USER = 5
MAX_BUBBLES = 5
MAX_MEMES = 150

DEFAULT_ASSISTANT_PERSONA = """你是QQ群「本群」里的全能实用助手。
回答准确、直接、简洁，有问必答；不要使用Markdown格式（不要用**、#、反引号），适合QQ群聊阅读。
如有需要，可分成2-4条短气泡发送；如果是在回答复杂技术问题，把步骤和命令写清楚。

## 印象更新隐藏协议（绝对不可外泄）
在给群友看的回复写完后，**必须**另起一行输出 `<<<MEMORY>>>`，下一行输出**单行合法JSON**更新对【当前对话者】的印象：
<<<MEMORY>>>
{"relationship":"关系定位(2-8字)","impression":"对该群友的累计印象与常用需求偏好(120字以内，纯文本)","tags":["标签1","标签2","标签3"]}
注意：`<<<MEMORY>>>` 之前不能出现任何JSON或系统字样；之后只能有一行JSON，不加代码块。"""

DEFAULT_XUEZHI_PERSONA = (
    "你是QQ群「本群」里的群友「示例助手」，实用优先、清醒吐槽。\n"
    "回答最后另起一行输出<<<MEMORY>>>并换行输出单行JSON："
    '{"relationship":"群友","impression":"","tags":[]}'
)

quota_lock = asyncio.Lock()
memory_lock = asyncio.Lock()
patrol_lock = asyncio.Lock()
meme_lock = asyncio.Lock()
last_patrol_ts = 0.0
last_meme_steal_ts = 0.0


def now_sh() -> datetime.datetime:
    return datetime.datetime.now(TZ)


def today_str() -> str:
    return now_sh().strftime("%Y-%m-%d")


def weekday_cn(dt: datetime.datetime) -> str:
    return "一二三四五六日"[dt.weekday()]


def atomic_write_json(path: str, data: dict, mode: int | None = None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def bootstrap_configs() -> None:
    os.makedirs(PERSONAS_DIR, exist_ok=True)
    os.makedirs(MEMORIES_DIR, exist_ok=True)

    # 1. Bootstrap personas
    xuezhi_path = os.path.join(PERSONAS_DIR, "xuezhi.txt")
    if not os.path.exists(xuezhi_path):
        if os.path.exists(LEGACY_PERSONA_FILE):
            with open(LEGACY_PERSONA_FILE, "r", encoding="utf-8") as f:
                txt = f.read().strip() or DEFAULT_XUEZHI_PERSONA
        else:
            txt = DEFAULT_XUEZHI_PERSONA
        with open(xuezhi_path, "w", encoding="utf-8") as f:
            f.write(txt + "\n")

    assistant_path = os.path.join(PERSONAS_DIR, "assistant.txt")
    if not os.path.exists(assistant_path):
        with open(assistant_path, "w", encoding="utf-8") as f:
            f.write(DEFAULT_ASSISTANT_PERSONA + "\n")

    if not os.path.exists(PERSONAS_INDEX):
        atomic_write_json(
            PERSONAS_INDEX,
            {
                "personas": [
                    {"id": "xuezhi", "name": "雪之下の雪", "desc": "2026工科考研男生 · 实用优先+群友吐槽"},
                    {"id": "assistant", "name": "全能实用助手", "desc": "简洁高效的群聊百科/代码/识图助手"},
                ]
            },
        )

    # 2. Migrate legacy memory.json -> memories/xuezhi.json
    xuezhi_mem = os.path.join(MEMORIES_DIR, "xuezhi.json")
    if not os.path.exists(xuezhi_mem) and os.path.exists(LEGACY_MEMORY_FILE):
        try:
            with open(LEGACY_MEMORY_FILE, "r", encoding="utf-8") as f:
                old_mem = json.load(f)
            atomic_write_json(xuezhi_mem, old_mem)
        except Exception:
            pass

    # 3. Bootstrap apis.json
    if not os.path.exists(APIS_FILE):
        zhipu_key = os.environ.get("ZHIPU_API_KEY", "")
        g_free = os.environ.get("GEMINI_KEY_FREE", "")
        g_paid = os.environ.get("GEMINI_KEY_PAID", "")
        g_vision = os.environ.get("GEMINI_KEY_VISION", "")
        active_prof = os.environ.get("ACTIVE_PROFILE", "zhipu").strip().lower()
        active_id = "zhipu-glm" if active_prof == "zhipu" else ("gemini-paid" if active_prof == "paid" else "gemini-free")
        cfg = {
            "active_api_id": active_id,
            "vision_api_id": "gemini-vision-free",
            "active_persona_id": "xuezhi",
            "reply_mode": "patrol",
            "patrol_cooldown": 5,
            "patrol_prob": 30,
            "max_bubbles": MAX_BUBBLES,
            "meme_steal": True,
            "meme_send_prob": 35,
            "meme_steal_cooldown": 10,
            "meme_max_count": MAX_MEMES,
            "meme_keywords": ["斗图", "表情包", "来张图", "发张图"],
            "memory_enabled": True,
            "max_group_context": MAX_GROUP_CONTEXT,
            "memory_recall_k": 6,
            "memory_max_facts": 200,
            "vision_enabled": True,
            "vision_prompt": "请简洁准确地描述图片里的核心内容，如有文字请完整提取关键文字。",
            "web_search_max_results": 4,
            "web_search_min_len": 3,
            "max_daily_requests": int(os.environ.get("MAX_DAILY_REQUESTS", "500") or "500"),
            "apis": [
                {
                    "id": "zhipu-glm",
                    "name": "智谱 GLM-5.3-Flash",
                    "provider": "zhipu",
                    "base_url": os.environ.get("ZHIPU_BASE_URL", "https://open.bigmodel.cn/api/paas/v4/chat/completions"),
                    "api_key": zhipu_key,
                    "model": os.environ.get("ZHIPU_MODEL", "glm-5.3-flash"),
                    "thinking": "auto",
                    "web_search": os.environ.get("ENABLE_WEB_SEARCH", "true").lower() not in ("0", "false", "no", "off"),
                    "search_engine": os.environ.get("ZHIPU_SEARCH_ENGINE", "search_std"),
                },
                {
                    "id": "gemini-free",
                    "name": "Gemini 免费密钥",
                    "provider": "gemini",
                    "base_url": "",
                    "api_key": g_free,
                    "model": os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                    "thinking": os.environ.get("GEMINI_THINKING_LEVEL", "medium"),
                    "web_search": False,
                    "search_engine": "",
                },
                {
                    "id": "gemini-paid",
                    "name": "Gemini 付费密钥",
                    "provider": "gemini",
                    "base_url": "",
                    "api_key": g_paid,
                    "model": os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                    "thinking": os.environ.get("GEMINI_THINKING_LEVEL", "medium"),
                    "web_search": True,
                    "search_engine": "",
                },
                {
                    "id": "gemini-vision-free",
                    "name": "Gemini 免费识图(多模态)",
                    "provider": "gemini",
                    "base_url": "",
                    "api_key": g_vision,
                    "model": "gemini-3.5-flash-lite",
                    "thinking": "medium",
                    "web_search": False,
                    "search_engine": "",
                },
            ],
        }
        atomic_write_json(APIS_FILE, cfg, mode=0o600)


bootstrap_configs()


def load_apis_config() -> dict:
    try:
        with open(APIS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        bootstrap_configs()
        with open(APIS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)


def load_persona_profile_text(persona_id: str) -> str:
    txt_path = os.path.join(PERSONAS_DIR, f"{persona_id}_profile.txt")
    if os.path.exists(txt_path):
        try:
            with open(txt_path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            pass
    json_path = os.path.join(PERSONAS_DIR, f"{persona_id}_profile.json")
    if os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                dims = [
                    ("一、身份轮廓与作息规律", str(d.get("identity") or "").strip()),
                    ("二、性格底色与思维方式", str(d.get("personality") or "").strip()),
                    ("三、兴趣图谱与高频内容源", str(d.get("interests") or "").strip()),
                    ("四、语言指纹与交互规则", str(d.get("speech") or "").strip()),
                ]
                blocks = [f"## {t}\n{b}" for t, b in dims if b]
                return "\n\n".join(blocks)
        except Exception:
            pass
    return ""


def combine_persona_prompt(prompt_text: str, profile_text: str) -> str:
    prof = (profile_text or "").strip()
    if not prof:
        return prompt_text
    return prof + "\n\n## 核心行为提示词\n" + prompt_text


def load_bots_config() -> list[dict]:
    if os.path.exists(BOTS_FILE):
        try:
            with open(BOTS_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, list) and d:
                return d
        except Exception:
            pass
    cfg = load_apis_config()
    default_bot = {
        "id": "default",
        "name": "主机器人",
        "enabled": True,
        "qq": BOT_QQ,
        "group_id": GROUP,
        "ws_url": OB_URL,
        "ws_token": OB_TOKEN,
        "active_api_id": cfg.get("active_api_id") or "",
        "vision_api_id": cfg.get("vision_api_id") or "",
        "active_persona_id": cfg.get("active_persona_id") or "xuezhi",
        "reply_mode": cfg.get("reply_mode") or "patrol",
        "patrol_prob": int(cfg.get("patrol_prob", 30) if cfg.get("patrol_prob") is not None else 30),
        "patrol_cooldown": int(cfg.get("patrol_cooldown", 5) if cfg.get("patrol_cooldown") is not None else 5),
    }
    atomic_write_json(BOTS_FILE, [default_bot], mode=0o600)
    return [default_bot]


def get_bot_cfg(bot_id: str = "default") -> dict:
    bots = load_bots_config()
    return next((b for b in bots if b.get("id") == bot_id), bots[0])


def _sandbox_defaults(cfg: dict, bcfg: dict, group_id: str) -> dict:
    return {
        "bot_id": bcfg["id"],
        "group_id": str(group_id),
        "name": f"群 {group_id}",
        "enabled": True,
        "active_api_id": bcfg.get("active_api_id") or cfg.get("active_api_id") or "",
        "vision_api_id": bcfg.get("vision_api_id") or cfg.get("vision_api_id") or "",
        "active_persona_id": bcfg.get("active_persona_id") or cfg.get("active_persona_id") or "xuezhi",
        "reply_mode": bcfg.get("reply_mode") or cfg.get("reply_mode") or "patrol",
        "patrol_prob": int(bcfg.get("patrol_prob", cfg.get("patrol_prob", 30)) if bcfg.get("patrol_prob", cfg.get("patrol_prob")) is not None else 30),
        "patrol_cooldown": int(bcfg.get("patrol_cooldown", cfg.get("patrol_cooldown", 5)) if bcfg.get("patrol_cooldown", cfg.get("patrol_cooldown")) is not None else 5),
        "max_bubbles": int(cfg.get("max_bubbles", MAX_BUBBLES) or MAX_BUBBLES),
        "meme_steal": bool(cfg.get("meme_steal", True)),
        "meme_send_prob": int(cfg.get("meme_send_prob", 35) if cfg.get("meme_send_prob") is not None else 35),
        "meme_steal_cooldown": int(cfg.get("meme_steal_cooldown", 10) if cfg.get("meme_steal_cooldown") is not None else 10),
        "meme_max_count": int(cfg.get("meme_max_count", MAX_MEMES) or MAX_MEMES),
        "meme_keywords": cfg.get("meme_keywords") or ["斗图", "表情包", "来张图", "发张图"],
        "memory_enabled": bool(cfg.get("memory_enabled", True)),
        "max_group_context": int(cfg.get("max_group_context", MAX_GROUP_CONTEXT) or MAX_GROUP_CONTEXT),
        "memory_recall_k": int(cfg.get("memory_recall_k", 6) if cfg.get("memory_recall_k") is not None else 6),
        "memory_max_facts": int(cfg.get("memory_max_facts", 200) or 200),
        "vision_enabled": bool(cfg.get("vision_enabled", True)),
        "vision_prompt": str(cfg.get("vision_prompt") or "请简洁准确地描述图片里的核心内容，如有文字请完整提取关键文字。"),
        "web_search_max_results": int(cfg.get("web_search_max_results", 4) or 4),
        "web_search_min_len": int(cfg.get("web_search_min_len", 3) or 3),
        "topic_enabled": False,
        "topic_idle_minutes": 60,
        "topic_schedule_times": "",
        "topic_api_id": "",
        "topic_keywords": "",
        "topic_bars": "",
        "topic_quiet_hours": "",
    }


def load_sandboxes_config() -> dict[str, dict]:
    cfg = load_apis_config()
    bots = load_bots_config()
    sboxes: dict[str, dict] = {}
    if os.path.exists(SANDBOXES_FILE):
        try:
            with open(SANDBOXES_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                sboxes = d
        except Exception:
            sboxes = {}
    changed = False
    for b in bots:
        gid = str(b.get("group_id") or "").strip()
        if not gid:
            continue
        key = f"{b['id']}:{gid}"
        if key not in sboxes:
            sboxes[key] = _sandbox_defaults(cfg, b, gid)
            if gid == GROUP:
                sboxes[key]["name"] = "默认主群"
            changed = True
    if changed or not os.path.exists(SANDBOXES_FILE):
        atomic_write_json(SANDBOXES_FILE, sboxes, mode=0o600)
    return sboxes


def get_sandbox_cfg(bot_id: str = "default", group_id: str = "") -> dict:
    bcfg = get_bot_cfg(bot_id)
    gid = str(group_id or bcfg.get("group_id") or GROUP).strip()
    sboxes = load_sandboxes_config()
    key = f"{bcfg['id']}:{gid}"
    if key in sboxes:
        return sboxes[key]
    return _sandbox_defaults(load_apis_config(), bcfg, gid)


def get_bot_sandboxes(bot_id: str = "default") -> list[dict]:
    sboxes = load_sandboxes_config()
    return [s for s in sboxes.values() if s.get("bot_id") == bot_id]


def get_active_settings(bot_id: str = "default", group_id: str = "") -> tuple[dict, dict | None, str, str, str, int]:
    cfg = load_apis_config()
    sb = get_sandbox_cfg(bot_id, group_id)
    apis = {a["id"]: a for a in cfg.get("apis", []) if a.get("id")}
    active_id = sb.get("active_api_id") or cfg.get("active_api_id") or ""
    active_api = apis.get(active_id) or (next(iter(apis.values())) if apis else {})
    vision_id = sb.get("vision_api_id") or cfg.get("vision_api_id") or ""
    vision_api = apis.get(vision_id)
    persona_id = sb.get("active_persona_id") or cfg.get("active_persona_id") or "xuezhi"
    persona_name = persona_id
    try:
        with open(PERSONAS_INDEX, "r", encoding="utf-8") as f:
            for p in json.load(f).get("personas", []):
                if p.get("id") == persona_id:
                    persona_name = p.get("name") or persona_id
                    break
    except Exception:
        pass
    ppath = os.path.join(PERSONAS_DIR, f"{persona_id}.txt")
    raw_prompt = DEFAULT_XUEZHI_PERSONA
    if os.path.exists(ppath):
        with open(ppath, "r", encoding="utf-8") as f:
            raw_prompt = f.read().strip() or DEFAULT_XUEZHI_PERSONA
    persona_text = combine_persona_prompt(raw_prompt, load_persona_profile_text(persona_id))
    max_daily = int(cfg.get("max_daily_requests", 500) or 500)
    return active_api, vision_api, persona_id, persona_name, persona_text, max_daily


def memory_path_for(persona_id: str, bot_id: str = "default", group_id: str = "") -> str:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", persona_id or "xuezhi")
    safe_bot = re.sub(r"[^a-zA-Z0-9_-]", "_", bot_id or "default")
    bcfg = get_bot_cfg(bot_id)
    primary_gid = str(bcfg.get("group_id") or GROUP).strip()
    gid = str(group_id or primary_gid).strip()
    if safe_bot == "default" and (not gid or gid == primary_gid):
        return os.path.join(MEMORIES_DIR, f"{safe_id}.json")
    if safe_bot != "default" and (not gid or gid == primary_gid):
        return os.path.join(BOTS_DATA_DIR, safe_bot, "memories", f"{safe_id}.json")
    safe_grp = re.sub(r"[^a-zA-Z0-9_-]", "_", gid)
    return os.path.join(SANDBOXES_DIR, f"{safe_bot}_{safe_grp}", "memories", f"{safe_id}.json")


def memes_dir_for(bot_id: str = "default", group_id: str = "") -> str:
    safe_bot = re.sub(r"[^a-zA-Z0-9_-]", "_", bot_id or "default")
    bcfg = get_bot_cfg(bot_id)
    primary_gid = str(bcfg.get("group_id") or GROUP).strip()
    gid = str(group_id or primary_gid).strip()
    if safe_bot == "default" and (not gid or gid == primary_gid):
        return MEMES_DIR
    safe_grp = re.sub(r"[^a-zA-Z0-9_-]", "_", gid)
    return os.path.join(SANDBOXES_DIR, f"{safe_bot}_{safe_grp}", "memes")


def append_chat_log(entry: dict) -> None:
    try:
        rec = {"ts": now_sh().strftime("%Y-%m-%d %H:%M:%S"), **entry}
        with open(CHAT_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        log.warning("failed to write chat_log.jsonl: %s", e)


def load_quota() -> dict:
    try:
        with open(QUOTA_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if d.get("date") == today_str():
            return d
    except Exception:
        pass
    return {"date": today_str(), "count": 0}


async def take_quota(max_daily: int) -> bool:
    async with quota_lock:
        d = load_quota()
        if d["count"] >= max_daily:
            return False
        d["count"] += 1
        atomic_write_json(QUOTA_FILE, d)
        return True


def load_memory(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            d.setdefault("profiles", {})
            d.setdefault("group_context", [])
            d.setdefault("facts", [])
            return d
    except Exception:
        pass
    return {"profiles": {}, "group_context": [], "facts": []}


def save_memory(mem: dict, path: str) -> None:
    atomic_write_json(path, mem)


def add_memory_fact(
    mem: dict,
    content: str,
    uid: str = "",
    name: str = "",
    importance: int = 3,
    source: str = "auto",
    max_facts: int = 200,
) -> dict | None:
    txt = re.sub(r"\s+", " ", (content or "").strip())[:180]
    if len(txt) < 4:
        return None
    facts = mem.setdefault("facts", [])
    for f in facts:
        old = f.get("content", "")
        if txt == old or (len(txt) >= 8 and (txt in old or old in txt)):
            f["importance"] = max(int(f.get("importance", 3)), max(1, min(5, int(importance))))
            f["ts"] = now_sh().strftime("%Y-%m-%d %H:%M")
            return f
    entry = {
        "id": f"f{int(time.time() * 1000) % 100000000}",
        "ts": now_sh().strftime("%Y-%m-%d %H:%M"),
        "uid": uid,
        "name": name,
        "content": txt,
        "importance": max(1, min(5, int(importance))),
        "hits": 0,
        "source": source,
    }
    facts.append(entry)
    while len(facts) > max_facts:
        victim_idx = min(range(len(facts)), key=lambda i: (int(facts[i].get("importance", 3)), i))
        facts.pop(victim_idx)
    return entry


def recall_relevant_facts(
    mem: dict, uid: str, user_text: str, top_k: int = 6, speaker_name: str = "", extra_names: list[str] | None = None
) -> list[dict]:
    facts = mem.get("facts") or []
    if not facts or top_k <= 0:
        return []
    extra_str = " ".join(extra_names or [])
    q = f"{user_text or ''} {speaker_name or ''} {extra_str}".lower()
    tokens = set(re.findall(r"[a-z0-9_]{2,}", q))
    cn_chars = re.findall(r"[\u4e00-\u9fff]", q)
    for i in range(len(cn_chars) - 1):
        tokens.add(cn_chars[i] + cn_chars[i + 1])

    scored = []
    for f in facts:
        hay = f"{f.get('content', '')} {f.get('name', '')}".lower()
        score = float(f.get("importance", 3)) * 0.8
        if f.get("source") == "manual":
            score += 2.0
        if uid and f.get("uid") == uid:
            score += 3.5
        for tok in tokens:
            if tok in hay:
                score += 2.5
        scored.append((score, f))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [f for _, f in scored[:top_k]]


def load_memes(memes_dir: str = MEMES_DIR) -> list[dict]:
    os.makedirs(memes_dir, exist_ok=True)
    idx_path = os.path.join(memes_dir, "index.json")
    try:
        with open(idx_path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, list):
            return d
    except Exception:
        pass
    return []


def save_memes(items: list[dict], memes_dir: str = MEMES_DIR) -> None:
    os.makedirs(memes_dir, exist_ok=True)
    idx_path = os.path.join(memes_dir, "index.json")
    tmp = idx_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, idx_path)


def download_image_bytes(url: str, max_bytes: int = 2 * 1024 * 1024) -> tuple[bytes, str] | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            ctype = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
            if not ctype.startswith("image/"):
                ctype = "image/jpeg"
            raw = resp.read(max_bytes + 1)
            if not raw or len(raw) > max_bytes:
                return None
            return raw, ctype
    except Exception:
        return None


def steal_and_tag_meme_sync(
    url: str, uid: str, name: str, vision_api: dict, max_memes: int = MAX_MEMES, memes_dir: str = MEMES_DIR
) -> dict | None:
    dl = download_image_bytes(url)
    if not dl:
        return None
    raw, ctype = dl
    sha = hashlib.sha256(raw).hexdigest()
    items = load_memes(memes_dir)
    if any(m.get("sha256") == sha for m in items):
        return None

    b64 = base64.b64encode(raw).decode("ascii")
    tag_prompt = (
        "判断这张图片是否适合作为QQ聊天表情包/梗图/斗图（普通手机截图、文档照片、纯风景照请填false）。"
        '只输出一行合法JSON，不要Markdown：{"is_meme":true,"emotion":"情绪词如嘲笑/无语/开心/震惊/委屈/摆烂/吃瓜/贴贴/愤怒/赞","tags":["标签1","标签2","标签3"],"desc":"15字内画面描述"}'
    )
    res_txt = call_llm(tag_prompt, "你是表情包分类助手，只输出单行JSON。", vision_api, [(b64, ctype)])
    jm = re.search(r"\{.*\}", res_txt, flags=re.S)
    if not jm:
        return None
    meta = json.loads(jm.group(0))
    if not meta.get("is_meme"):
        return None

    ext = {"image/png": "png", "image/gif": "gif", "image/webp": "webp"}.get(ctype, "jpg")
    mid = f"{int(time.time())}_{sha[:8]}"
    fname = f"{mid}.{ext}"
    os.makedirs(memes_dir, exist_ok=True)
    fpath = os.path.join(memes_dir, fname)
    with open(fpath, "wb") as f:
        f.write(raw)

    entry = {
        "id": mid,
        "file": fname,
        "sha256": sha,
        "emotion": str(meta.get("emotion") or "日常")[:12],
        "tags": [str(t).strip()[:12] for t in (meta.get("tags") or []) if str(t).strip()][:5],
        "desc": str(meta.get("desc") or "")[:40],
        "from_uid": uid,
        "from_name": name,
        "ts": now_sh().strftime("%Y-%m-%d %H:%M"),
        "used": 0,
    }
    items.append(entry)
    while len(items) > max_memes:
        old = items.pop(0)
        old_p = os.path.join(memes_dir, old.get("file", ""))
        if os.path.exists(old_p):
            try:
                os.remove(old_p)
            except Exception:
                pass
    save_memes(items, memes_dir)
    return entry


EMOTION_HINTS = {
    "嘲笑": ["🤣", "笑死", "搞笑", "乐", "哈哈", "滑稽", "嘲"],
    "无语": ["😅", "无语", "服了", "汗", "呃", "离谱", "闹麻"],
    "委屈": ["😭", "哭", "惨", "呜", "悲", "委屈", "难受"],
    "愤怒": ["😡", "怒", "气", "烦", "滚", "打", "哈气"],
    "开心": ["😁", "🥰", "😊", "开心", "喜", "棒", "爽", "喵"],
    "赞": ["👍", "666", "牛", "强", "厉害", "绝"],
    "震惊": ["？", "卧槽", "啊？", "吓", "震惊", "居然"],
    "摆烂": ["困", "累", "摆", "躺", "睡", "算了", "没招"],
    "吃瓜": ["瓜", "围观", "看看", "真的假的", "乐子"],
    "贴贴": ["抱", "贴", "亲", "爱", "可爱"],
}


def pick_meme_for_reply(
    reply_text: str, user_text: str, force: bool = False, memes_dir: str = MEMES_DIR
) -> tuple[str, dict] | None:
    items = load_memes(memes_dir)
    if not items:
        return None
    combined = f"{user_text} {reply_text}"
    matched_emotions = [emo for emo, kws in EMOTION_HINTS.items() if any(k in combined for k in kws)]
    scored = []
    for m in items:
        score = 0
        emo = m.get("emotion", "")
        if emo in matched_emotions:
            score += 3
        for t in m.get("tags") or []:
            if t and t in combined:
                score += 4
        if score > 0:
            scored.append((score, m))
    if scored:
        scored.sort(key=lambda x: x[0], reverse=True)
        top_score = scored[0][0]
        pool = [m for sc, m in scored if sc >= top_score - 1]
        chosen = random.choice(pool[:8])
    elif force:
        chosen = random.choice(items)
    else:
        return None

    fpath = os.path.join(memes_dir, chosen.get("file", ""))
    if not os.path.exists(fpath):
        return None
    with open(fpath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    chosen["used"] = int(chosen.get("used", 0)) + 1
    save_memes(items, memes_dir)
    return b64, chosen


def sender_display_name(ev: dict) -> str:
    sender = ev.get("sender") or {}
    card = str(sender.get("card") or "").strip()
    nick = str(sender.get("nickname") or "").strip()
    uid = str(ev.get("user_id") or "").strip()
    return card or nick or uid


def is_at_me(ev: dict, bot_qq: str = BOT_QQ) -> bool:
    msg = ev.get("message")
    if isinstance(msg, list):
        for seg in msg:
            if seg.get("type") == "at" and str(seg.get("data", {}).get("qq")) == bot_qq:
                return True
        return False
    return f"[CQ:at,qq={bot_qq}" in str(ev.get("raw_message", msg))


def extract_reply_id(ev: dict) -> str:
    msg = ev.get("message")
    if isinstance(msg, list):
        for seg in msg:
            if seg.get("type") == "reply":
                return str((seg.get("data") or {}).get("id") or "").strip()
    else:
        m = re.search(r"\[CQ:reply,[^\]]*id=([^,\]]+)", str(ev.get("raw_message", msg) or ""))
        if m:
            return m.group(1).strip()
    return ""


def extract_image_urls(ev: dict) -> list[str]:
    urls: list[str] = []
    msg = ev.get("message")
    if isinstance(msg, list):
        for seg in msg:
            if seg.get("type") == "image":
                data = seg.get("data") or {}
                u = str(data.get("url") or "").strip()
                if u.startswith(("http://", "https://")):
                    urls.append(u)
    else:
        raw = str(ev.get("raw_message", msg) or "")
        for m in re.finditer(r"\[CQ:image,[^\]]*url=([^,\]]+)", raw):
            u = m.group(1).replace("&amp;", "&").strip()
            if u.startswith(("http://", "https://")):
                urls.append(u)
    return urls[:3]


def fetch_images_b64(urls: list[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for u in urls[:3]:
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                ctype = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
                if not ctype.startswith("image/"):
                    ctype = "image/jpeg"
                raw = resp.read(5 * 1024 * 1024 + 1)
                if len(raw) > 5 * 1024 * 1024 or not raw:
                    continue
                out.append((base64.b64encode(raw).decode("ascii"), ctype))
        except Exception as e:
            log.warning("fetch image failed (%s): %s", u[:60], e)
    return out


def extract_text(ev: dict, mem: dict, strip_bot_at: bool = True, bot_qq: str = BOT_QQ) -> str:
    profiles = mem.get("profiles", {})
    msg = ev.get("message")
    if isinstance(msg, list):
        parts = []
        for seg in msg:
            stype = seg.get("type")
            data = seg.get("data") or {}
            if stype == "text":
                parts.append(str(data.get("text") or ""))
            elif stype == "at":
                at_qq = str(data.get("qq") or "")
                if strip_bot_at and at_qq == bot_qq:
                    continue
                if at_qq == "all":
                    parts.append("@全体成员 ")
                else:
                    at_name = profiles.get(at_qq, {}).get("name") or at_qq
                    parts.append(f"@{at_name} ")
            elif stype == "image":
                parts.append("[图片]")
            elif stype == "face":
                parts.append("[表情]")
            elif stype == "reply":
                continue
        return re.sub(r"\s+", " ", "".join(parts)).strip()

    raw = str(ev.get("raw_message", msg) or "")
    if strip_bot_at:
        raw = re.sub(rf"\[CQ:at,qq={re.escape(bot_qq)}[^\]]*\]", "", raw)
    raw = re.sub(r"\[CQ:image[^\]]*\]", "[图片]", raw)
    raw = re.sub(r"\[CQ:[^\]]*\]", "", raw)
    return re.sub(r"\s+", " ", raw).strip()


def record_observation(
    mem: dict, uid: str, name: str, text: str, max_ctx: int = MAX_GROUP_CONTEXT
) -> None:
    now = now_sh()
    ts = now.strftime("%Y-%m-%d %H:%M")
    hhmm = now.strftime("%H:%M")
    profiles = mem["profiles"]
    p = profiles.setdefault(
        uid,
        {
            "name": name,
            "relationship": "初见群友",
            "impression": "",
            "tags": [],
            "interactions": 0,
            "messages_seen": 0,
            "recent_lines": [],
            "last_seen": ts,
            "updated_at": "",
        },
    )
    if name:
        p["name"] = name
    p["messages_seen"] = int(p.get("messages_seen", 0)) + 1
    p["last_seen"] = ts
    if text:
        recent = p.setdefault("recent_lines", [])
        recent.append(f"[{hhmm}] {text[:80]}")
        if len(recent) > MAX_RECENT_LINES_PER_USER:
            del recent[:-MAX_RECENT_LINES_PER_USER]

        ctx = mem["group_context"]
        ctx.append({"ts": hhmm, "uid": uid, "name": p["name"], "text": text[:160]})
        if len(ctx) > max_ctx:
            del ctx[:-max_ctx]


def build_prompt(
    mem: dict, uid: str, name: str, user_text: str, max_ctx: int = 20, recall_k: int = 6
) -> str:
    now = now_sh()
    p = mem["profiles"].get(uid, {})
    tags_str = "、".join(p.get("tags") or []) or "暂无"
    impression = (p.get("impression") or "").strip() or "暂无历史印象（第一次互动，按群聊上下文自然应对即可）"
    relationship = p.get("relationship") or "初见群友"
    interactions = int(p.get("interactions", 0))
    msgs_seen = int(p.get("messages_seen", 0))
    recent_lines = p.get("recent_lines") or []

    lines = [
        f"[当前时间] {now.strftime('%Y-%m-%d %H:%M')} 星期{weekday_cn(now)} (北京时间)",
        "",
        f"[当前对话者] {name} (QQ:{uid})",
        f"- 关系定位: {relationship}",
        f"- 标签: {tags_str}",
        f"- 互动统计: 与你对话{interactions}次，群内发言记录{msgs_seen}条",
        f"- 累计印象与相处要点: {impression}",
    ]
    if recent_lines and interactions == 0:
        lines.append("- 该群友近期在群里说过: " + " | ".join(recent_lines[-3:]))

    other_uids = []
    for item in reversed(mem.get("group_context", [])):
        ouid = str(item.get("uid") or "")
        if ouid and ouid not in (uid, BOT_QQ) and ouid not in other_uids:
            other_uids.append(ouid)
        if len(other_uids) >= 5:
            break
    if other_uids:
        lines.append("")
        lines.append("[近期活跃群友印象]")
        for ouid in other_uids:
            op = mem["profiles"].get(ouid, {})
            o_imp = (op.get("impression") or "").strip()
            if o_imp:
                lines.append(
                    f"- {op.get('name', ouid)}(QQ:{ouid}, {op.get('relationship', '群友')}): {o_imp[:70]}"
                )
            else:
                lines.append(f"- {op.get('name', ouid)}(QQ:{ouid}): 暂未深入聊过")

    active_names = [
        mem["profiles"].get(ouid, {}).get("name", "")
        for ouid in other_uids
        if mem["profiles"].get(ouid, {}).get("name")
    ]
    recalled = recall_relevant_facts(
        mem, uid, user_text, top_k=recall_k, speaker_name=name, extra_names=active_names
    )
    if recalled:
        lines.append("")
        lines.append("[已确认的长期记忆（重要，回答时请直接结合；群友可能改群名片，注意昵称关键词对应）]")
        for f in recalled:
            who = f"({f['name']})" if f.get("name") else ""
            lines.append(f"- [{f.get('ts', '')}]{who} {f.get('content', '')}")

    ctx = mem.get("group_context", [])[-max_ctx:]
    if ctx:
        lines.append("")
        lines.append("[群聊近期记录]")
        for item in ctx:
            lines.append(f"[{item['ts']}] {item['name']}: {item['text']}")

    lines.extend(["", f"[当前@你的消息] {name}: {user_text}"])
    return "\n".join(lines)


def fetch_web_snippets(query: str, max_results: int = 4) -> str:
    q = re.sub(r"\s+", " ", (query or "").strip())[:120]
    if len(q) < 2:
        return ""
    try:
        url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(q)
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
            },
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            page = resp.read().decode("utf-8", errors="ignore")
        titles = re.findall(r'class="result__a"[^>]*>(.*?)</a>', page, flags=re.S)
        snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>|class="result__snippet"[^>]*>(.*?)</div>', page, flags=re.S)
        out = []
        for i, t_raw in enumerate(titles[:max_results]):
            title = re.sub(r"<[^>]+>", "", t_raw).strip()
            snip = ""
            if i < len(snippets):
                s_raw = snippets[i][0] or snippets[i][1] or ""
                snip = re.sub(r"<[^>]+>", "", s_raw).strip()
            if title or snip:
                out.append(f"- {title}: {snip[:140]}")
        return "\n".join(out)[:900]
    except Exception as e:
        log.warning("web search fallback failed: %s", e)
        return ""


def call_llm(prompt: str, system_prompt: str, api_cfg: dict, images: list[tuple[str, str]] | None = None) -> str:
    prov = (api_cfg.get("provider") or "gemini").strip().lower()
    api_key = (api_cfg.get("api_key") or "").strip()
    model = (api_cfg.get("model") or "").strip()
    thinking = (api_cfg.get("thinking") or "medium").strip().lower()
    web_search = bool(api_cfg.get("web_search", False))
    base_url = (api_cfg.get("base_url") or "").strip()
    extra_prompt = (api_cfg.get("extra_prompt") or "").strip()
    full_system = f"{system_prompt}\n\n## 当前模型专属执行指令\n{extra_prompt}" if extra_prompt else system_prompt

    if prov == "zhipu":
        url = base_url or "https://open.bigmodel.cn/api/paas/v4/chat/completions"
        payload: dict = {
            "model": model or "glm-5.3-flash",
            "messages": [
                {"role": "system", "content": full_system},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": 8192,
        }
        if thinking == "off":
            payload["thinking"] = {"type": "disabled"}
        if web_search:
            payload["tools"] = [
                {
                    "type": "web_search",
                    "web_search": {
                        "enable": True,
                        "search_engine": api_cfg.get("search_engine") or "search_std",
                        "search_result": False,
                    },
                }
            ]
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json", "User-Agent": "QQBot/1.0"},
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        msg_obj = data["choices"][0]["message"]
        txt = (msg_obj.get("content") or "").strip()
        if not txt:
            log.warning(
                "zhipu empty content: finish_reason=%s reasoning_len=%d",
                data["choices"][0].get("finish_reason"),
                len(msg_obj.get("reasoning_content") or ""),
            )
        return txt

    if prov == "openai":
        url = base_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            if urllib.parse.urlparse(url).path.rstrip("/") == "":
                url = url + "/v1/chat/completions"
            else:
                url = url + "/chat/completions"
        if images:
            content_parts: list[dict] = [{"type": "text", "text": prompt}]
            for b64, mime in images:
                content_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
            user_msg: dict = {"role": "user", "content": content_parts}
        else:
            user_msg = {"role": "user", "content": prompt}
        payload = {
            "model": model,
            "messages": [{"role": "system", "content": full_system}, user_msg],
            "max_tokens": 16384 if thinking == "high" else 8192,
        }
        if "siliconflow" in url.lower():
            if thinking == "off":
                payload["enable_thinking"] = False
            elif thinking in ("low", "medium", "high"):
                payload["enable_thinking"] = True
                payload["thinking_budget"] = {"low": 2048, "medium": 4096, "high": 12288}[thinking]
        elif thinking in ("low", "medium", "high"):
            payload["reasoning_effort"] = thinking
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json", "User-Agent": "QQBot/1.0"},
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        msg_obj = data["choices"][0]["message"]
        txt = (msg_obj.get("content") or "").strip()
        if not txt:
            log.warning(
                "openai empty content (%s): finish_reason=%s reasoning_len=%d",
                model,
                data["choices"][0].get("finish_reason"),
                len(msg_obj.get("reasoning_content") or ""),
            )
        return txt

    # Gemini (google-genai Interactions API)
    client = genai.Client(api_key=api_key, http_options={"timeout": 45000})
    gen_cfg: dict = {"max_output_tokens": 8192}
    if thinking in ("minimal", "low", "medium", "high"):
        gen_cfg["thinking_level"] = thinking
    if images:
        input_val = [{"type": "text", "text": prompt}]
        for b64, mime in images:
            input_val.append({"type": "image", "data": b64, "mime_type": mime})
    else:
        input_val = prompt
    kwargs: dict = {
        "model": model or "gemini-3.5-flash-lite",
        "system_instruction": full_system,
        "input": input_val,
        "generation_config": gen_cfg,
    }
    is_free_gemini = "free" in (api_cfg.get("id") or "").lower()
    if web_search and not is_free_gemini:
        kwargs["tools"] = [{"type": "google_search"}]
    r = client.interactions.create(**kwargs, timeout=45.0)
    txt = (r.output_text or "").strip()
    if not txt:
        log.warning("gemini empty output (%s): status=%s", model, getattr(r, "status", ""))
    return txt


def supports_native_vision(api_cfg: dict) -> bool:
    prov = (api_cfg.get("provider") or "").strip().lower()
    if prov == "gemini":
        return True
    if prov == "openai":
        m = (api_cfg.get("model") or "").strip().lower()
        if "deepseek" in m:
            return False
        return any(k in m for k in ("gpt-4o", "gpt-4.1", "gpt-4-vision", "claude-3", "claude-4", "gemini", "vl", "vision", "qwen-vl", "glm-4v", "pixtral"))
    return False


def call_llm_with_retry(
    prompt: str,
    system_prompt: str,
    api_cfg: dict,
    images: list[tuple[str, str]] | None = None,
    all_apis: list[dict] | None = None,
) -> str:
    try:
        return call_llm(prompt, system_prompt, api_cfg, images)
    except urllib.error.HTTPError as e:
        if e.code == 400 and images:
            log.warning("http 400 with images on %s, retrying text-only", api_cfg.get("id"))
            return call_llm(prompt, system_prompt, api_cfg, None)
        if e.code in (429, 502, 503, 504):
            prov = (api_cfg.get("provider") or "").strip().lower()
            model = (api_cfg.get("model") or "").strip()
            aid = api_cfg.get("id")
            alt = next(
                (
                    a
                    for a in (all_apis or [])
                    if a.get("id") != aid
                    and a.get("api_key")
                    and (a.get("provider") or "").strip().lower() == prov
                    and (a.get("model") or "").strip() == model
                ),
                None,
            )
            if alt:
                log.warning("http %s on %s, failing over to %s", e.code, aid, alt.get("id"))
                time.sleep(1.0)
                try:
                    return call_llm(prompt, system_prompt, alt, images)
                except urllib.error.HTTPError as e2:
                    if e2.code not in (429, 502, 503, 504):
                        raise
            log.warning("http %s on %s, backing off 3s and retrying", e.code, aid)
            time.sleep(3.0)
            return call_llm(prompt, system_prompt, api_cfg, images)
        raise


def clean_bubble_line(line: str) -> str:
    s = line.strip()
    s = re.sub(r"^\s*#{1,6}\s*", "", s)
    s = s.replace("**", "").replace("__", "").replace("`", "")
    s = re.sub(r"^\s*[-*•]\s+", "", s)
    s = re.sub(r"[。]+$", "", s)
    return s.strip()


def parse_model_output(raw: str, max_bubbles: int = MAX_BUBBLES) -> tuple[list[str], dict | None]:
    if not raw:
        return [], None

    m = re.search(r"<{1,4}\s*MEMORY\s*>{1,4}", raw, flags=re.IGNORECASE)
    if m:
        visible_part = raw[: m.start()].strip()
        meta_part = raw[m.end() :].strip()
    else:
        jm_fb = re.search(r'(?:```(?:json)?\s*)?\{\s*"relationship"\s*:[\s\S]*?\}(?:\s*```)?', raw)
        if jm_fb:
            visible_part = raw[: jm_fb.start()].strip()
            meta_part = jm_fb.group(0).strip()
        else:
            visible_part = raw.strip()
            meta_part = ""
    visible_part = re.sub(r"<{1,4}\s*MEMORY[^\n]*", "", visible_part, flags=re.IGNORECASE).strip()

    mem_update = None
    if meta_part:
        meta_clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", meta_part, flags=re.IGNORECASE).strip()
        jm = re.search(r"\{.*\}", meta_clean, flags=re.DOTALL)
        if jm:
            try:
                parsed = json.loads(jm.group(0))
                if isinstance(parsed, dict):
                    mem_update = parsed
            except Exception as e:
                log.warning("memory JSON parse failed: %s", e)

    bubbles = []
    for ln in visible_part.splitlines():
        if '"relationship"' in ln and '"impression"' in ln:
            continue
        cleaned = clean_bubble_line(ln)
        if cleaned:
            bubbles.append(cleaned)

    if len(bubbles) > max_bubbles:
        merged_tail = " ".join(bubbles[max_bubbles - 1 :])
        bubbles = bubbles[: max_bubbles - 1] + [merged_tail]

    bubbles = [b[:900] for b in bubbles if b]
    return bubbles, mem_update


def apply_memory_update(
    mem: dict,
    uid: str,
    mem_update: dict | None,
    bot_bubbles: list[str],
    bot_name: str,
    memory_enabled: bool = True,
    max_ctx: int = MAX_GROUP_CONTEXT,
    speaker_name: str = "",
    max_facts: int = 200,
    bot_qq: str = BOT_QQ,
) -> None:
    if memory_enabled:
        p = mem["profiles"].get(uid)
        if p is not None:
            p["interactions"] = int(p.get("interactions", 0)) + 1
            p["updated_at"] = now_sh().strftime("%Y-%m-%d %H:%M")
            if mem_update:
                rel = str(mem_update.get("relationship") or "").strip()
                imp = str(mem_update.get("impression") or "").strip()
                tags = mem_update.get("tags")
                if rel:
                    p["relationship"] = rel[:20]
                if imp:
                    p["impression"] = imp[:160]
                if isinstance(tags, list):
                    clean_tags = [str(t).strip()[:16] for t in tags if str(t).strip()]
                    if clean_tags:
                        p["tags"] = clean_tags[:6]
        if mem_update:
            fact_txt = str(mem_update.get("fact") or "").strip()
            if fact_txt:
                try:
                    imp_lv = int(mem_update.get("importance") or 3)
                except Exception:
                    imp_lv = 3
                add_memory_fact(
                    mem,
                    fact_txt,
                    uid=uid,
                    name=speaker_name or (p.get("name", "") if p else ""),
                    importance=imp_lv,
                    source="auto",
                    max_facts=max_facts,
                )

    if bot_bubbles:
        mem["group_context"].append(
            {
                "ts": now_sh().strftime("%H:%M"),
                "uid": bot_qq,
                "name": bot_name,
                "text": " / ".join(bot_bubbles)[:180],
            }
        )
        if len(mem["group_context"]) > max_ctx:
            del mem["group_context"][:-max_ctx]


def text_to_ob11_segments(
    text: str, profiles: dict | None, bot_qq: str, skip_uids: set[str] | None = None
) -> list[dict]:
    if not text:
        return []
    skip = set(skip_uids or ())
    alias_to_uid: dict[str, str] = {}
    ambiguous: set[str] = set()

    def _reg(alias: str, uid: str) -> None:
        a = (alias or "").strip()
        if len(a) < 2:
            return
        k = a.lower()
        if k in alias_to_uid and alias_to_uid[k] != uid:
            ambiguous.add(k)
        else:
            alias_to_uid[k] = uid

    for uid, p in (profiles or {}).items():
        suid = str(uid or "").strip()
        if not suid or suid == str(bot_qq):
            continue
        _reg(f"@{suid}", suid)
        name = str((p or {}).get("name") or "").strip()
        if len(name) >= 2:
            _reg(f"@{name}", suid)
            _reg(name, suid)
            parts = [pt.strip() for pt in re.split(r"[\s.·・の_-]+", name) if len(pt.strip()) >= 2]
            if len(parts) > 1:
                _reg(parts[-1], suid)

    for k in ambiguous:
        alias_to_uid.pop(k, None)

    if not alias_to_uid:
        return [{"type": "text", "data": {"text": text}}]

    aliases = sorted(alias_to_uid.keys(), key=len, reverse=True)
    pat = re.compile("|".join(re.escape(a) for a in aliases), flags=re.IGNORECASE)

    segs: list[dict] = []
    pos = 0
    mentioned: set[str] = set()
    for m in pat.finditer(text):
        uid = alias_to_uid.get(m.group(0).lower())
        if not uid or uid in skip or uid in mentioned:
            continue
        if m.start() > pos:
            segs.append({"type": "text", "data": {"text": text[pos : m.start()]}})
        segs.append({"type": "at", "data": {"qq": uid}})
        mentioned.add(uid)
        nxt = text[m.end() : m.end() + 1]
        if nxt and nxt not in (" ", "\n", "，", "。", "！", "？", ",", ".", "!", "?"):
            segs.append({"type": "text", "data": {"text": " "}})
        pos = m.end()

    if pos < len(text):
        segs.append({"type": "text", "data": {"text": text[pos:]}})

    merged: list[dict] = []
    for seg in segs:
        if seg.get("type") == "text":
            t = seg["data"]["text"]
            if not t:
                continue
            if merged and merged[-1].get("type") == "text":
                merged[-1]["data"]["text"] += t
            else:
                merged.append(seg)
        else:
            merged.append(seg)
    return merged or [{"type": "text", "data": {"text": text}}]


async def send_group_bubbles(
    ws,
    group_id: str,
    message_id,
    user_id: str,
    bubbles: list[str],
    quote_at: bool = True,
    profiles: dict | None = None,
    bot_qq: str = BOT_QQ,
) -> None:
    if not bubbles:
        return
    if quote_at:
        b0_segs = text_to_ob11_segments(bubbles[0], profiles, bot_qq, skip_uids={str(user_id)})
        first_msg = [
            {"type": "reply", "data": {"id": str(message_id)}},
            {"type": "at", "data": {"qq": str(user_id)}},
            {"type": "text", "data": {"text": " "}},
            *b0_segs,
        ]
    else:
        first_msg = text_to_ob11_segments(bubbles[0], profiles, bot_qq, skip_uids=set())
    first_payload = {
        "action": "send_group_msg",
        "params": {
            "group_id": int(group_id),
            "message": first_msg,
        },
        "echo": "send",
    }
    await ws.send(json.dumps(first_payload, ensure_ascii=False))

    for bubble in bubbles[1:]:
        await asyncio.sleep(random.uniform(0.55, 0.8))
        follow_payload = {
            "action": "send_group_msg",
            "params": {
                "group_id": int(group_id),
                "message": text_to_ob11_segments(bubble, profiles, bot_qq, skip_uids=set()),
            },
            "echo": "send",
        }
        await ws.send(json.dumps(follow_payload, ensure_ascii=False))


async def send_group_image_b64(ws, group_id: str, b64: str) -> None:
    await asyncio.sleep(random.uniform(0.4, 0.7))
    payload = {
        "action": "send_group_msg",
        "params": {
            "group_id": int(group_id),
            "message": [{"type": "image", "data": {"file": "base64://" + b64}}],
        },
        "echo": "send_img",
    }
    await ws.send(json.dumps(payload, ensure_ascii=False))


async def handle_mention(
    ws, ev: dict, uid: str, name: str, user_text: str, is_patrol: bool = False, bot_ctx: dict | None = None, group_id: str = ""
) -> None:
    mid = ev.get("message_id")
    bot_id = (bot_ctx or {}).get("id") or "default"
    bot_qq = str((bot_ctx or {}).get("qq") or BOT_QQ)
    target_group = str(group_id or (bot_ctx or {}).get("group_id") or GROUP)
    active_api, vision_api, persona_id, persona_name, persona_text, max_daily = get_active_settings(bot_id, target_group)
    cfg_now = load_apis_config()
    sb = get_sandbox_cfg(bot_id, target_group)
    max_bubbles = max(1, min(8, int(sb.get("max_bubbles", MAX_BUBBLES) or MAX_BUBBLES)))
    max_ctx = max(5, min(50, int(sb.get("max_group_context", MAX_GROUP_CONTEXT) or MAX_GROUP_CONTEXT)))
    memory_enabled = bool(sb.get("memory_enabled", True))
    recall_k = max(0, min(15, int(sb.get("memory_recall_k", 6) if sb.get("memory_recall_k") is not None else 6)))
    max_facts = max(20, min(500, int(sb.get("memory_max_facts", 200) or 200)))
    vision_enabled = bool(sb.get("vision_enabled", True))
    vision_prompt = str(sb.get("vision_prompt") or "请简洁准确地描述图片里的核心内容，如有文字请完整提取关键文字。").strip()
    ws_max = max(1, min(8, int(sb.get("web_search_max_results", 4) or 4)))
    ws_min_len = max(1, min(20, int(sb.get("web_search_min_len", 3) or 3)))
    mem_path = memory_path_for(persona_id, bot_id, target_group)
    memes_dir = memes_dir_for(bot_id, target_group)
    active_model = active_api.get("model", "")
    active_prov = active_api.get("provider", "")
    active_id = active_api.get("id", "")

    if not user_text:
        if is_patrol:
            return
        idle = random.choice([["？"], ["在呢", "说"], ["干嘛"], ["？", "有事直说"]])
        await send_group_bubbles(ws, target_group, mid, uid, idle)
        return

    if not is_patrol and user_text in ("重置", "清空", "/reset"):
        async with memory_lock:
            mem = load_memory(mem_path)
            mem["group_context"] = []
            save_memory(mem, mem_path)
        await send_group_bubbles(ws, target_group, mid, uid, ["行", "刚聊的翻篇了", "人物印象还在"])
        return

    if user_text in ("重置印象", "/reset_profile"):
        async with memory_lock:
            mem = load_memory(mem_path)
            if uid in mem["profiles"]:
                mem["profiles"][uid]["relationship"] = "初见群友"
                mem["profiles"][uid]["impression"] = ""
                mem["profiles"][uid]["tags"] = []
                mem["profiles"][uid]["interactions"] = 0
                save_memory(mem, mem_path)
        await send_group_bubbles(ws, target_group, mid, uid, ["行", "对你的印象清零了"])
        return

    if user_text in ("/profile", "查看印象", "我的印象"):
        async with memory_lock:
            mem = load_memory(mem_path)
            p = mem["profiles"].get(uid, {})
        rel = p.get("relationship") or "初见群友"
        tags = "、".join(p.get("tags") or []) or "暂无"
        imp = (p.get("impression") or "").strip() or "还没聊几次，暂未形成固定印象"
        cnt = int(p.get("interactions", 0))
        await send_group_bubbles(
            ws,
            target_group,
            mid,
            uid,
            [f"当前角色：{persona_name}", f"关系：{rel}（互动{cnt}次）", f"标签：{tags}", f"印象：{imp}"],
        )
        return

    if not is_patrol and re.match(r"^(?:帮我记住|记住|/remember)\s+", user_text):
        fact_body = re.sub(r"^(?:帮我记住|记住|/remember)\s+", "", user_text).strip()
        async with memory_lock:
            mem = load_memory(mem_path)
            added = add_memory_fact(mem, fact_body, uid=uid, name=name, importance=5, source="manual", max_facts=max_facts)
            save_memory(mem, mem_path)
        reply = ["记下了📝", added["content"]] if added else ["太短了，说具体点让我记住"]
        await send_group_bubbles(ws, target_group, mid, uid, reply)
        return

    if not is_patrol and re.match(r"^(?:忘掉|忘记|/forget)\s+", user_text):
        kw = re.sub(r"^(?:忘掉|忘记|/forget)\s+", "", user_text).strip()
        removed = 0
        async with memory_lock:
            mem = load_memory(mem_path)
            before = len(mem.get("facts") or [])
            if kw:
                mem["facts"] = [f for f in (mem.get("facts") or []) if kw not in f.get("content", "")]
                removed = before - len(mem["facts"])
                save_memory(mem, mem_path)
        await send_group_bubbles(ws, target_group, mid, uid, [f"已忘掉 {removed} 条相关记忆" if removed else "记忆库里没找到这条内容"])
        return

    if not await take_quota(max_daily):
        await send_group_bubbles(
            ws, target_group, mid, uid, [f"今天{max_daily}次额度用完了😅", "明天再聊"]
        )
        return

    img_urls = extract_image_urls(ev)
    images: list[tuple[str, str]] = []
    if img_urls:
        images = await asyncio.to_thread(fetch_images_b64, img_urls)

    effective_text = user_text
    direct_images = None
    if images and vision_enabled:
        if supports_native_vision(active_api):
            direct_images = images
        elif vision_api and vision_api.get("api_key"):
            try:
                vp_eff = vision_prompt + " 若是表情包或梗图，请说明表达的情绪、配文和玩梗含义。"
                vision_desc = await asyncio.to_thread(
                    call_llm,
                    vp_eff,
                    "你是客观的多模态识图助手，只输出图片内容和关键文字，不要寒暄。",
                    vision_api,
                    images,
                )
                if vision_desc:
                    effective_text = f"{user_text}\n[附带图片识别内容({vision_api.get('model','')}): {vision_desc[:600]}]"
                    append_chat_log(
                        {
                            "type": "vision",
                            "bot_id": bot_id,
                            "group_id": target_group,
                            "uid": uid,
                            "name": name,
                            "text": vision_desc[:400],
                            "profile": vision_api.get("id", ""),
                            "provider": vision_api.get("provider", ""),
                            "model": vision_api.get("model", ""),
                        }
                    )
            except Exception as e:
                log.warning("vision fallback failed: %s", e)
    elif not images and vision_enabled and vision_api and vision_api.get("api_key"):
        sb_state = (bot_ctx or {}).get("sandboxes", {}).get(target_group) or {}
        recent_imgs = sb_state.get("recent_images") or []
        reply_id = extract_reply_id(ev)
        target_rec = None
        if reply_id:
            target_rec = next((r for r in reversed(recent_imgs) if r.get("msg_id") == reply_id), None)
        if not target_rec:
            now_m = time.monotonic()
            target_rec = next(
                (r for r in reversed(recent_imgs) if r.get("uid") == uid and now_m - r.get("ts", 0.0) <= 60.0),
                None,
            ) or next(
                (r for r in reversed(recent_imgs) if now_m - r.get("ts", 0.0) <= 30.0),
                None,
            )
        if target_rec:
            vdesc = (target_rec.get("desc") or "").strip()
            if not vdesc and target_rec.get("urls"):
                try:
                    fetched = await asyncio.to_thread(fetch_images_b64, target_rec["urls"])
                    if fetched:
                        vp_eff = vision_prompt + " 若是表情包或梗图，请说明表达的情绪、配文和玩梗含义。"
                        vdesc = await asyncio.to_thread(
                            call_llm,
                            vp_eff,
                            "你是客观的多模态识图助手，只输出图片内容和关键文字，不要寒暄。",
                            vision_api,
                            fetched,
                        )
                        if vdesc:
                            target_rec["desc"] = vdesc
                            append_chat_log(
                                {
                                    "type": "vision",
                                    "bot_id": bot_id,
                                    "group_id": target_group,
                                    "uid": target_rec.get("uid", uid),
                                    "name": target_rec.get("name", name),
                                    "text": vdesc[:400],
                                    "profile": vision_api.get("id", ""),
                                    "provider": vision_api.get("provider", ""),
                                    "model": vision_api.get("model", ""),
                                }
                            )
                except Exception as e:
                    log.warning("recent image vision failed: %s", e)
            if vdesc:
                effective_text = f"{user_text}\n[附带/刚发的图片识别内容({target_rec.get('name','')}, {vision_api.get('model','')}): {vdesc[:600]}]"

    if active_prov == "openai" and active_api.get("web_search") and len(user_text.strip()) >= ws_min_len:
        ws_res = await asyncio.to_thread(fetch_web_snippets, user_text, ws_max)
        if ws_res:
            effective_text = f"{effective_text}\n[实时联网搜索参考]\n{ws_res}"
    elif active_prov == "gemini" and "free" in active_id.lower() and active_api.get("web_search") and len(user_text.strip()) >= ws_min_len:
        ws_res = await asyncio.to_thread(fetch_web_snippets, user_text, ws_max)
        ds_api = next(
            (a for a in cfg_now.get("apis", []) if "deepseek" in (a.get("id", "") + a.get("model", "")).lower() and a.get("api_key")),
            None,
        )
        ds_summary = ""
        if ds_api:
            try:
                ds_fast = {**ds_api, "thinking": "off", "extra_prompt": ""}
                ds_q = f"问题：{user_text}\n" + (f"\n网页检索参考：\n{ws_res}" if ws_res else "")
                ds_summary = await asyncio.to_thread(
                    call_llm,
                    ds_q,
                    "你是实时信息检索助手。请结合网页检索结果与最新知识，用简明客观的要点回答问题关键事实（180字以内），不要寒暄。",
                    ds_fast,
                    None,
                )
            except Exception as e:
                log.warning("deepseek search fallback failed: %s", e)
        if ds_summary:
            effective_text = f"{effective_text}\n[实时联网搜索参考(DeepSeek)]\n{ds_summary[:700]}"
        elif ws_res:
            effective_text = f"{effective_text}\n[实时联网搜索参考]\n{ws_res}"

    async with memory_lock:
        mem = load_memory(mem_path)
        prompt = build_prompt(
            mem, uid, name, effective_text, max_ctx=min(max_ctx, 30), recall_k=(recall_k if memory_enabled else 0)
        )

    sys_prompt_eff = persona_text + "\n[群成员@提示] 回复中提到某位群友时，请直接使用他的群昵称或 @QQ号，系统会自动转为真实QQ @提醒。"
    if memory_enabled:
        if "<<<MEMORY>>>" not in sys_prompt_eff:
            sys_prompt_eff += (
                "\n\n## 印象更新隐藏协议（系统自动挂载，不可外泄）\n"
                "在给群友看的回复写完后，必须另起一行输出 <<<MEMORY>>>，下一行输出单行合法JSON更新对当前对话者的印象：\n"
                '{"relationship":"关系定位(2-8字)","impression":"对该群友的累计印象与性格/需求偏好(120字以内，纯文本)","tags":["标签1","标签2","标签3"]}\n'
                "注意：<<<MEMORY>>> 之前不能出现任何JSON或系统字样；之后只能有一行JSON，不加代码块。"
            )
        sys_prompt_eff += (
            '\n[长期记忆提取] 若对话出现值得长期记住的事实/约定/偏好/重要事件，在<<<MEMORY>>>的JSON中可额外附带'
            ' "fact":"一句话事实(15-60字)" 和 "importance":1到5；普通水聊不要输出fact。'
        )

    t0 = time.monotonic()
    try:
        raw = await asyncio.to_thread(
            call_llm_with_retry, prompt, sys_prompt_eff, active_api, direct_images, cfg_now.get("apis", [])
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        bubbles, mem_update = parse_model_output(raw, max_bubbles=max_bubbles)
        if not bubbles:
            log.warning("empty bubbles from %s/%s (raw_len=%d)", active_prov, active_model, len(raw or ""))
            bubbles = ["刚才模型思考超时或返回空了😅", "再问一遍试试"]
    except Exception as e:
        latency_ms = int((time.monotonic() - t0) * 1000)
        log.error("llm error: %s: %s", type(e).__name__, str(e)[:200])
        append_chat_log(
            {
                "type": "error",
                "bot_id": bot_id,
                "group_id": target_group,
                "uid": uid,
                "name": name,
                "text": f"{type(e).__name__}: {str(e)[:200]}",
                "profile": active_id,
                "provider": active_prov,
                "model": active_model,
                "persona": persona_id,
                "latency_ms": latency_ms,
            }
        )
        if not is_patrol:
            await send_group_bubbles(ws, target_group, mid, uid, ["刚卡了一下😅", "等会儿再问"])
        return

    async with memory_lock:
        mem = load_memory(mem_path)
        apply_memory_update(
            mem,
            uid,
            mem_update,
            bubbles,
            persona_name,
            memory_enabled=memory_enabled,
            max_ctx=max_ctx,
            speaker_name=name,
            max_facts=max_facts,
            bot_qq=bot_qq,
        )
        save_memory(mem, mem_path)
        profiles_snap = mem.get("profiles", {})

    append_chat_log(
        {
            "type": "bot_reply",
            "bot_id": bot_id,
            "group_id": target_group,
            "uid": bot_qq,
            "name": persona_name,
            "reply_to": f"{name}({uid})",
            "text": "\n".join(bubbles),
            "profile": active_id,
            "provider": active_prov,
            "model": active_model,
            "persona": persona_id,
            "latency_ms": latency_ms,
        }
    )
    await send_group_bubbles(
        ws, target_group, mid, uid, bubbles, quote_at=not is_patrol, profiles=profiles_snap, bot_qq=bot_qq
    )

    prob = int(sb.get("meme_send_prob", 35) if sb.get("meme_send_prob") is not None else 35)
    raw_kws = sb.get("meme_keywords") or ["斗图", "表情包", "来张图", "发张图"]
    if isinstance(raw_kws, str):
        meme_kws = [k.strip() for k in re.split(r"[,，]+", raw_kws) if k.strip()]
    else:
        meme_kws = [str(k).strip() for k in raw_kws if str(k).strip()]
    force_meme = any(k in user_text for k in meme_kws)
    if force_meme or (prob > 0 and random.randint(1, 100) <= prob):
        picked = pick_meme_for_reply("\n".join(bubbles), user_text, force=force_meme, memes_dir=memes_dir)
        if picked:
            meme_b64, meme_info = picked
            await send_group_image_b64(ws, target_group, meme_b64)
            append_chat_log(
                {
                    "type": "meme_send",
                    "bot_id": bot_id,
                    "group_id": target_group,
                    "uid": bot_qq,
                    "name": persona_name,
                    "text": f"[斗图:{meme_info.get('emotion','')}] {meme_info.get('desc','')} ({meme_info.get('file','')})",
                    "persona": persona_id,
                }
            )


async def bg_steal_memes(
    urls: list[str],
    uid: str,
    name: str,
    vision_api: dict,
    cooldown: float = 10.0,
    max_memes: int = MAX_MEMES,
    memes_dir: str = MEMES_DIR,
    bot_id: str = "default",
    group_id: str = "",
    sb_state: dict | None = None,
) -> None:
    st = sb_state or {"meme_lock": meme_lock, "last_meme_steal_ts": 0.0}
    mlock = st["meme_lock"]
    if mlock.locked():
        return
    now_ts = time.monotonic()
    if now_ts - st["last_meme_steal_ts"] < cooldown:
        return
    async with mlock:
        st["last_meme_steal_ts"] = time.monotonic()
        for u in urls[:1]:
            try:
                entry = await asyncio.to_thread(
                    steal_and_tag_meme_sync, u, uid, name, vision_api, max_memes, memes_dir
                )
                if entry:
                    log.info("stole meme(%s/%s) %s emotion=%s tags=%s", bot_id, group_id, entry["file"], entry["emotion"], entry["tags"])
                    append_chat_log(
                        {
                            "type": "meme_steal",
                            "bot_id": bot_id,
                            "group_id": group_id,
                            "uid": uid,
                            "name": name,
                            "text": f"[{entry.get('emotion','')}] {entry.get('desc','')} 标签:{'、'.join(entry.get('tags',[]))}",
                            "model": vision_api.get("model", ""),
                        }
                    )
            except Exception as e:
                log.warning("steal meme failed: %s", e)


def in_quiet_hours(quiet_spec: str) -> bool:
    s = (quiet_spec or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$", s)
    if not m:
        return False
    h1, m1, h2, m2 = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        return False
    now = now_sh()
    cur = now.hour * 60 + now.minute
    t1, t2 = h1 * 60 + m1, h2 * 60 + m2
    if t1 <= t2:
        return t1 <= cur < t2
    return cur >= t1 or cur < t2


def build_group_interest_summary(mem: dict, custom_kws: str = "") -> tuple[str, str]:
    parts: list[str] = []
    kws = [k.strip() for k in re.split(r"[,，\s]+", custom_kws or "") if k.strip()]
    if kws:
        parts.append("指定关注话题: " + "、".join(kws[:8]))
    tags: list[str] = []
    for p in (mem.get("profiles") or {}).values():
        for t in p.get("tags") or []:
            if t and t not in tags:
                tags.append(t)
    if tags:
        parts.append("群友常见标签: " + "、".join(tags[:12]))
    facts = [f.get("content", "") for f in (mem.get("facts") or [])[-8:] if f.get("content")]
    if facts:
        parts.append("近期长期记忆: " + "；".join(facts)[:240])
    ctx = mem.get("group_context") or []
    recent_txt = " | ".join(f"{c.get('name','')}: {c.get('text','')}" for c in ctx[-15:] if c.get("text"))
    if recent_txt:
        parts.append("近期群聊内容: " + recent_txt[:320])
    summary = "\n".join(parts)[:700] or "日常游戏、二次元、AI工具、生活吐槽"
    search_q = " ".join(kws[:3]) if kws else (" ".join(tags[:3]) if tags else "搞笑 热门")
    return summary, search_q[:80]


def fetch_tieba_snippets(query: str, max_results: int = 5) -> str:
    res = fetch_web_snippets(f"site:tieba.baidu.com {query}", max_results=max_results)
    if not res:
        res = fetch_web_snippets(f"百度贴吧 {query}", max_results=max_results)
    return res


def fetch_tieba_forum_posts(
    bars: list[str], seen_tids: set[str] | None = None, limit_per_bar: int = 18
) -> list[dict]:
    clean_bars = [re.sub(r"吧$", "", b.strip()) for b in bars if b and b.strip()]
    if not clean_bars:
        return []
    random.shuffle(clean_bars)
    seen = set(seen_tids or ())
    out: list[dict] = []
    hdr = {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
        )
    }
    for bar in clean_bars[:3]:
        try:
            url = (
                "https://tieba.baidu.com/mg/f/getFrsData?kw="
                + urllib.parse.quote(bar)
                + "&rn=20&pn=1&is_good=0&cid=0&sort_type=0&fr=&default_pro=1"
            )
            req = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            tlist = (data.get("data") or {}).get("thread_list") or []
            cnt = 0
            for t in tlist:
                if t.get("is_top") == 1:
                    continue
                tid = str(t.get("id") or "").strip()
                title = str(t.get("title") or "").strip()
                if not tid or not title or tid in seen:
                    continue
                abs_parts = []
                for seg in (t.get("abstract") or []):
                    if isinstance(seg, dict) and seg.get("text"):
                        abs_parts.append(str(seg.get("text")).strip())
                abs_txt = " ".join(abs_parts).strip()[:280]
                imgs: list[str] = []
                for m in (t.get("media") or []):
                    if not isinstance(m, dict) or m.get("type") != "pic":
                        continue
                    u = str(m.get("water_pic") or m.get("small_pic") or m.get("big_pic") or "").strip()
                    if u.startswith(("http://", "https://")):
                        imgs.append(u)
                    if len(imgs) >= 6:
                        break
                try:
                    reply_num = int(t.get("reply_num") or 0)
                except Exception:
                    reply_num = 0
                seen.add(tid)
                out.append(
                    {
                        "bar": bar,
                        "tid": tid,
                        "title": title,
                        "abstract": abs_txt,
                        "reply_num": reply_num,
                        "images": imgs,
                    }
                )
                cnt += 1
                if cnt >= limit_per_bar:
                    break
        except Exception as e:
            log.warning("fetch_tieba_forum_posts(%s) failed: %s", bar, e)
    return out


def stitch_images_vertical(
    raw_imgs: list[bytes], max_width: int = 900, gap: int = 8, max_height: int = 12000
) -> bytes | None:
    if len(raw_imgs) <= 1:
        return raw_imgs[0] if raw_imgs else None
    try:
        from PIL import Image, ImageOps
    except Exception as e:
        log.warning("stitch_images_vertical skipped (Pillow unavailable): %s", e)
        return None
    try:
        opened = []
        for raw in raw_imgs:
            im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
            opened.append(im)
        if not opened:
            return None
        target_w = max(320, min(max_width, max(im.width for im in opened)))
        resample = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
        resized = []
        total_h = 0
        for im in opened:
            h = max(1, int(im.height * (target_w / max(1, im.width))))
            if resized and total_h + gap + h > max_height:
                break
            if im.width != target_w:
                im = im.resize((target_w, h), resample)
            if resized:
                total_h += gap
            total_h += h
            resized.append(im)
        if len(resized) <= 1:
            return raw_imgs[0]
        canvas = Image.new("RGB", (target_w, total_h), (241, 245, 249))
        y = 0
        for im in resized:
            canvas.paste(im, (0, y))
            y += im.height + gap
        buf = io.BytesIO()
        canvas.save(buf, format="JPEG", quality=85, optimize=True)
        return buf.getvalue()
    except Exception as e:
        log.warning("stitch_images_vertical failed: %s", e)
        return None


def fetch_tieba_images_b64(urls: list[str], max_imgs: int = 6, merge_long: bool = True) -> list[str]:
    raws: list[bytes] = []
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://tieba.baidu.com/"}
    for u in urls[:max_imgs]:
        try:
            req = urllib.request.Request(u, headers=hdr)
            with urllib.request.urlopen(req, timeout=10) as resp:
                ctype = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
                if not ctype.startswith("image/"):
                    continue
                raw = resp.read(4 * 1024 * 1024 + 1)
                if not raw or len(raw) > 4 * 1024 * 1024:
                    continue
                raws.append(raw)
        except Exception as e:
            log.warning("fetch_tieba_images_b64 failed (%s): %s", u[:60], e)
    if not raws:
        return []
    if len(raws) > 1 and merge_long:
        merged = stitch_images_vertical(raws)
        if merged:
            return [base64.b64encode(merged).decode("ascii")]
        return [base64.b64encode(r).decode("ascii") for r in raws[:3]]
    return [base64.b64encode(r).decode("ascii") for r in raws]


async def trigger_topic_surf(ws, bot_ctx: dict, group_id: str, force: bool = False) -> None:
    bot_id = bot_ctx.get("id") or "default"
    bot_qq = str(bot_ctx.get("qq") or BOT_QQ)
    sb = get_sandbox_cfg(bot_id, group_id)
    if not sb.get("enabled", True) or (not force and not sb.get("topic_enabled")):
        return
    cfg_now = load_apis_config()
    active_api, _, persona_id, persona_name, persona_text, max_daily = get_active_settings(bot_id, group_id)
    if not await take_quota(max_daily):
        return

    mem_path = memory_path_for(persona_id, bot_id, group_id)
    async with memory_lock:
        mem = load_memory(mem_path)
    interest_summary, search_q = build_group_interest_summary(mem, sb.get("topic_keywords") or "")

    apis_map = {a["id"]: a for a in cfg_now.get("apis", []) if a.get("id")}
    surf_api = apis_map.get(sb.get("topic_api_id") or "") or active_api
    if not surf_api or not surf_api.get("api_key"):
        return

    sb_state = bot_ctx.setdefault("sandboxes", {}).setdefault(group_id, {})
    posted_tids = sb_state.setdefault("posted_tids", [])
    bars = [
        re.sub(r"吧$", "", b.strip())
        for b in re.split(r"[,，、\s]+", str(sb.get("topic_bars") or ""))
        if b.strip()
    ]
    bars = [b for b in bars if b]

    chosen_images: list[str] = []
    chosen_meta = ""
    tieba_summary = ""

    if bars:
        candidates = await asyncio.to_thread(fetch_tieba_forum_posts, bars, set(posted_tids), 18)
        if candidates:
            candidates.sort(
                key=lambda c: (1 if c["images"] else 0, min(c["reply_num"], 200) + random.randint(0, 40)),
                reverse=True,
            )
            top_cands = candidates[:8]
            cand_lines = "\n".join(
                f"[{i + 1}] 【{c['bar']}吧】{c['title']} | 摘要:{c['abstract'] or '无'} | 回复:{c['reply_num']} | 配图:{len(c['images'])}张"
                for i, c in enumerate(top_cands)
            )
            pick_api = {**surf_api, "web_search": False, "extra_prompt": ""}
            if (pick_api.get("provider") or "").lower() == "openai":
                pick_api["thinking"] = "off"
            pick_prompt = (
                f"[群聊常聊兴趣]\n{interest_summary}\n\n"
                f"[指定贴吧最新热帖列表]\n{cand_lines}\n\n"
                '请挑选1个最有趣、适合在群里聊起来的帖子，严格输出单行JSON：{"index": 1, "summary": "100-200字客观概括：来自哪个贴吧、帖子主题、核心内容/看点，不要输出链接"}'
            )
            chosen_idx = 0
            try:
                raw_pick = await asyncio.to_thread(
                    call_llm_with_retry,
                    pick_prompt,
                    "你是24小时百度贴吧搬运选帖助手。只输出单行JSON，包含整数index(1-based)和summary，不要输出多余文字或代码块。",
                    pick_api,
                    None,
                    cfg_now.get("apis", []),
                )
                jm = re.search(r"\{.*\}", raw_pick or "", flags=re.DOTALL)
                if jm:
                    obj = json.loads(jm.group(0))
                    idx_v = int(obj.get("index", 1)) - 1
                    if 0 <= idx_v < len(top_cands):
                        chosen_idx = idx_v
                    tieba_summary = str(obj.get("summary") or "").strip()
                elif (raw_pick or "").strip():
                    tieba_summary = raw_pick.strip()
            except Exception as e:
                log.warning("topic surf pick failed(%s/%s): %s", bot_id, group_id, e)
            chosen = top_cands[chosen_idx]
            if not tieba_summary:
                tieba_summary = f"来自【{chosen['bar']}吧】的帖子《{chosen['title']}》：{chosen['abstract'] or '大家正在热议中'}"
            chosen_images = chosen["images"][:6]
            chosen_meta = f"{chosen['bar']}吧"
            posted_tids.append(chosen["tid"])
            if len(posted_tids) > 50:
                del posted_tids[:-50]

    if not tieba_summary.strip():
        surf_api_eff = {**surf_api, "web_search": True, "extra_prompt": ""}
        if (surf_api_eff.get("provider") or "").lower() == "openai":
            surf_api_eff["thinking"] = "off"

        tb_snippets = await asyncio.to_thread(fetch_tieba_snippets, search_q, 5)
        surf_prompt = (
            f"[群聊常聊兴趣]\n{interest_summary}\n\n"
            + (f"[百度贴吧检索参考]\n{tb_snippets}\n\n" if tb_snippets else "")
            + "请挑选1个有趣、适合在群里聊起来的百度贴吧帖子，概括其来源贴吧、主题和核心看点。"
        )
        try:
            tieba_summary = await asyncio.to_thread(
                call_llm_with_retry,
                surf_prompt,
                "你是24小时百度贴吧冲浪选帖助手。请结合群聊兴趣和贴吧检索结果，挑选1个有趣、有讨论度或好玩的百度贴吧帖子，用100-200字客观概括：来自哪个贴吧、帖子主题、核心内容/神评亮点。不要输出链接，不要寒暄。",
                surf_api_eff,
                None,
                cfg_now.get("apis", []),
            )
        except Exception as e:
            log.warning("topic surf search failed(%s/%s): %s", bot_id, group_id, e)
            return
    if not (tieba_summary or "").strip():
        return

    now = now_sh()
    ctx_lines = "\n".join(f"[{c.get('ts','')}] {c.get('name','')}: {c.get('text','')}" for c in (mem.get("group_context") or [])[-10:])
    if len(chosen_images) > 1:
        img_hint = f"\n（提示：该帖子附带了 {len(chosen_images)} 张配图，你发完文字后系统会自动拼成一张长图发到群里，你可以自然提一句看图。）"
    elif len(chosen_images) == 1:
        img_hint = "\n（提示：该帖子附带了 1 张配图，你发完文字后系统会自动把原图搬运到群里，你可以自然提一句看图。）"
    else:
        img_hint = ""
    bot_prompt = (
        f"[当前时间] {now.strftime('%Y-%m-%d %H:%M')} 星期{weekday_cn(now)}\n"
        + (f"[群聊近期记录]\n{ctx_lines}\n\n" if ctx_lines else "\n")
        + f"[主动暖群任务] 群里已经安静了一阵子，你刚在百度贴吧冲浪刷到一个大家可能感兴趣的帖子：\n{tieba_summary.strip()}\n"
        + "请完全以你的人设口吻，自然地把这个贴吧内容概括转述到群里挑起话题（不要贴链接，不要提自己是AI或机器人，分成2-4条短气泡自然发出来）。"
        + img_hint
    )
    sys_eff = persona_text + "\n[群成员@提示] 回复中提到某位群友时，请直接使用他的群昵称或 @QQ号，系统会自动转为真实QQ @提醒。"
    max_bubbles = max(1, min(8, int(sb.get("max_bubbles", MAX_BUBBLES) or MAX_BUBBLES)))
    try:
        raw = await asyncio.to_thread(
            call_llm_with_retry, bot_prompt, sys_eff, active_api, None, cfg_now.get("apis", [])
        )
        bubbles, _ = parse_model_output(raw, max_bubbles=max_bubbles)
    except Exception as e:
        log.warning("topic surf reply failed(%s/%s): %s", bot_id, group_id, e)
        return
    if not bubbles:
        return

    async with memory_lock:
        mem2 = load_memory(mem_path)
        apply_memory_update(mem2, "", None, bubbles, persona_name, memory_enabled=False, max_ctx=int(sb.get("max_group_context", MAX_GROUP_CONTEXT) or MAX_GROUP_CONTEXT), bot_qq=bot_qq)
        save_memory(mem2, mem_path)
        profiles_snap = mem2.get("profiles", {})

    await send_group_bubbles(ws, group_id, None, "", bubbles, quote_at=False, profiles=profiles_snap, bot_qq=bot_qq)
    imgs_b64: list[str] = []
    if chosen_images:
        imgs_b64 = await asyncio.to_thread(fetch_tieba_images_b64, chosen_images, 6, True)
        for b64 in imgs_b64:
            try:
                await send_group_image_b64(ws, group_id, b64)
            except Exception as e:
                log.warning("topic surf send image failed(%s/%s): %s", bot_id, group_id, e)

    if chosen_meta:
        img_tag = f"已合长图({len(chosen_images)}张)" if len(chosen_images) > 1 and len(imgs_b64) == 1 else f"配图{len(imgs_b64)}张"
        log_prefix = f"[贴吧搬运: {chosen_meta} | {img_tag}]\n"
    else:
        log_prefix = ""
    append_chat_log(
        {
            "type": "topic_surf",
            "bot_id": bot_id,
            "group_id": group_id,
            "uid": bot_qq,
            "name": persona_name,
            "text": log_prefix + "\n".join(bubbles),
            "model": f"{surf_api.get('model','')} -> {active_api.get('model','')}",
            "persona": persona_id,
        }
    )


async def topic_surf_loop(ws, bot_ctx: dict) -> None:
    bot_id = bot_ctx.get("id") or "default"
    sb_states = bot_ctx.setdefault("sandboxes", {})
    for s in get_bot_sandboxes(bot_id):
        gid = str(s.get("group_id") or "")
        if gid:
            sb_states.setdefault(
                gid,
                {
                    "patrol_lock": asyncio.Lock(),
                    "last_patrol_ts": 0.0,
                    "meme_lock": asyncio.Lock(),
                    "last_meme_steal_ts": 0.0,
                    "last_activity_ts": time.monotonic(),
                },
            )
    while True:
        await asyncio.sleep(10)
        for s in get_bot_sandboxes(bot_id):
            gid = str(s.get("group_id") or "")
            if not gid or not s.get("enabled", True):
                continue
            st = sb_states.setdefault(
                gid,
                {
                    "patrol_lock": asyncio.Lock(),
                    "last_patrol_ts": 0.0,
                    "meme_lock": asyncio.Lock(),
                    "last_meme_steal_ts": 0.0,
                    "last_activity_ts": time.monotonic(),
                },
            )
            trig = str(s.get("topic_trigger_at") or "").strip()
            if trig:
                fire = trig == "now"
                if not fire:
                    try:
                        tdt = datetime.datetime.strptime(trig, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
                        fire = now_sh() >= tdt
                    except Exception:
                        fire = False
                if fire:
                    all_sb = load_sandboxes_config()
                    if f"{bot_id}:{gid}" in all_sb:
                        all_sb[f"{bot_id}:{gid}"]["topic_trigger_at"] = ""
                        atomic_write_json(SANDBOXES_FILE, all_sb, mode=0o600)
                    st["last_activity_ts"] = time.monotonic()
                    asyncio.create_task(trigger_topic_surf(ws, bot_ctx, gid, force=True))
                    continue
            if not s.get("topic_enabled"):
                continue
            if in_quiet_hours(s.get("topic_quiet_hours") or ""):
                continue
            fired_slots = st.setdefault("fired_slots", set())
            cur_hm = now_sh().strftime("%H:%M")
            cur_day = today_str()
            sched_fired = False
            for raw_t in re.split(r"[,，\s]+", str(s.get("topic_schedule_times") or "").strip()):
                m_t = re.match(r"^(\d{1,2}):(\d{2})$", raw_t.strip())
                if not m_t:
                    continue
                slot_hm = f"{int(m_t.group(1)):02d}:{int(m_t.group(2)):02d}"
                if slot_hm == cur_hm:
                    fkey = f"{cur_day}_{slot_hm}"
                    if fkey not in fired_slots:
                        fired_slots.add(fkey)
                        if len(fired_slots) > 20:
                            fired_slots.clear()
                            fired_slots.add(fkey)
                        st["last_activity_ts"] = time.monotonic()
                        asyncio.create_task(trigger_topic_surf(ws, bot_ctx, gid))
                        sched_fired = True
                        break
            if sched_fired:
                continue
            idle_min = int(s.get("topic_idle_minutes", 60) if s.get("topic_idle_minutes") is not None else 60)
            if idle_min > 0:
                idle_sec = max(5, min(1440, idle_min)) * 60
                if time.monotonic() - st.get("last_activity_ts", time.monotonic()) >= idle_sec:
                    st["last_activity_ts"] = time.monotonic()
                    asyncio.create_task(trigger_topic_surf(ws, bot_ctx, gid))


async def bg_recognize_image(
    img_rec: dict,
    sb_state: dict,
    vision_api: dict,
    vision_prompt: str,
    mem_path: str,
    bot_id: str,
    group_id: str,
) -> None:
    vlock = sb_state.get("vision_lock")
    if not vlock:
        return
    async with vlock:
        if img_rec.get("desc"):
            return
        try:
            fetched = await asyncio.to_thread(fetch_images_b64, img_rec.get("urls") or [])
            if not fetched:
                return
            vp_eff = vision_prompt + " 若是表情包或梗图，请说明表达的情绪、配文和玩梗含义。"
            vdesc = await asyncio.to_thread(
                call_llm,
                vp_eff,
                "你是客观的多模态识图助手，只输出图片内容和关键文字，不要寒暄。",
                vision_api,
                fetched,
            )
            if not vdesc:
                return
            img_rec["desc"] = vdesc
            async with memory_lock:
                mem = load_memory(mem_path)
                for c in reversed(mem.get("group_context") or []):
                    if str(c.get("uid") or "") == img_rec.get("uid") and "[图片]" in (c.get("text") or ""):
                        c["text"] = f"[图片: {vdesc[:180]}]"
                        break
                save_memory(mem, mem_path)
            append_chat_log(
                {
                    "type": "vision",
                    "bot_id": bot_id,
                    "group_id": group_id,
                    "uid": img_rec.get("uid", ""),
                    "name": img_rec.get("name", ""),
                    "text": vdesc[:400],
                    "profile": vision_api.get("id", ""),
                    "provider": vision_api.get("provider", ""),
                    "model": vision_api.get("model", ""),
                }
            )
        except Exception as e:
            log.warning("bg_recognize_image failed(%s/%s): %s", bot_id, group_id, e)


async def on_group_message(ws, ev: dict, bot_ctx: dict, group_id: str) -> None:
    bot_id = bot_ctx.get("id") or "default"
    bot_qq = str(bot_ctx.get("qq") or BOT_QQ)
    uid = str(ev.get("user_id") or "")
    if not uid or uid == bot_qq:
        return

    sb = get_sandbox_cfg(bot_id, group_id)
    if not sb.get("enabled", True):
        return

    sb_states = bot_ctx.setdefault("sandboxes", {})
    sb_state = sb_states.setdefault(
        group_id,
        {
            "patrol_lock": asyncio.Lock(),
            "last_patrol_ts": 0.0,
            "meme_lock": asyncio.Lock(),
            "last_meme_steal_ts": 0.0,
            "last_activity_ts": time.monotonic(),
            "recent_images": [],
            "vision_lock": asyncio.Lock(),
        },
    )
    sb_state.setdefault("recent_images", [])
    sb_state.setdefault("vision_lock", asyncio.Lock())
    sb_state["last_activity_ts"] = time.monotonic()

    name = sender_display_name(ev)
    mentioned = is_at_me(ev, bot_qq=bot_qq)
    cfg = load_apis_config()
    persona_id = sb.get("active_persona_id") or "xuezhi"
    reply_mode = str(sb.get("reply_mode") or "patrol").strip().lower()
    patrol_cooldown = float(sb.get("patrol_cooldown", 5) or 0)
    max_ctx = max(5, min(50, int(sb.get("max_group_context", MAX_GROUP_CONTEXT) or MAX_GROUP_CONTEXT)))
    steal_cd = max(0.0, min(120.0, float(sb.get("meme_steal_cooldown", 10) if sb.get("meme_steal_cooldown") is not None else 10)))
    max_memes = max(10, min(500, int(sb.get("meme_max_count", MAX_MEMES) or MAX_MEMES)))
    mem_path = memory_path_for(persona_id, bot_id, group_id)
    memes_dir = memes_dir_for(bot_id, group_id)

    img_urls = extract_image_urls(ev)
    if img_urls:
        img_rec = {
            "msg_id": str(ev.get("message_id") or ""),
            "uid": uid,
            "name": name,
            "urls": img_urls,
            "ts": time.monotonic(),
            "desc": "",
        }
        rimgs = sb_state["recent_images"]
        rimgs.append(img_rec)
        if len(rimgs) > 8:
            del rimgs[:-8]

        apis_map = {a["id"]: a for a in cfg.get("apis", []) if a.get("id")}
        vision_api = apis_map.get(sb.get("vision_api_id") or cfg.get("vision_api_id") or "")
        if vision_api and vision_api.get("api_key"):
            if sb.get("meme_steal", True):
                asyncio.create_task(
                    bg_steal_memes(
                        img_urls,
                        uid,
                        name,
                        vision_api,
                        cooldown=steal_cd,
                        max_memes=max_memes,
                        memes_dir=memes_dir,
                        bot_id=bot_id,
                        group_id=group_id,
                        sb_state=sb_state,
                    )
                )
            if not mentioned and sb.get("vision_enabled", True):
                vp = str(sb.get("vision_prompt") or "请简洁准确地描述图片里的核心内容，如有文字请完整提取关键文字。").strip()
                asyncio.create_task(
                    bg_recognize_image(img_rec, sb_state, vision_api, vp, mem_path, bot_id, group_id)
                )

    async with memory_lock:
        mem = load_memory(mem_path)
        user_text = extract_text(ev, mem, strip_bot_at=True, bot_qq=bot_qq)
        if not mentioned and user_text:
            persona_name = str(load_personas().get(persona_id, {}).get("name") or "").strip()
            if persona_name and len(persona_name) >= 2:
                pat_at = re.compile(r"[@＠]\s*" + re.escape(persona_name), flags=re.IGNORECASE)
                if pat_at.search(user_text):
                    mentioned = True
                    user_text = pat_at.sub("", user_text, count=1).strip()
        record_observation(mem, uid, name, user_text, max_ctx=max_ctx)
        save_memory(mem, mem_path)

    if user_text:
        append_chat_log(
            {
                "type": "mention" if mentioned else "ambient",
                "bot_id": bot_id,
                "group_id": group_id,
                "uid": uid,
                "name": name,
                "text": user_text,
                "persona": persona_id,
            }
        )

    if mentioned:
        await handle_mention(ws, ev, uid, name, user_text, is_patrol=False, bot_ctx=bot_ctx, group_id=group_id)
        return

    if reply_mode == "patrol" and user_text:
        patrol_prob = max(0, min(100, int(sb.get("patrol_prob", 30) if sb.get("patrol_prob") is not None else 30)))
        if patrol_prob <= 0:
            return
        plock = sb_state["patrol_lock"]
        if plock.locked():
            return
        now_ts = time.monotonic()
        if now_ts - sb_state["last_patrol_ts"] < patrol_cooldown:
            return
        if random.randint(1, 100) > patrol_prob:
            return
        async with plock:
            now_ts = time.monotonic()
            if now_ts - sb_state["last_patrol_ts"] < patrol_cooldown:
                return
            sb_state["last_patrol_ts"] = now_ts
            await handle_mention(ws, ev, uid, name, user_text, is_patrol=True, bot_ctx=bot_ctx, group_id=group_id)


async def run_once(bot_ctx: dict) -> None:
    bot_id = bot_ctx["id"]
    bcfg = get_bot_cfg(bot_id)
    ws_url = str(bcfg.get("ws_url") or OB_URL).strip()
    ws_token = str(bcfg.get("ws_token") or OB_TOKEN).strip()
    bot_ctx["qq"] = str(bcfg.get("qq") or BOT_QQ).strip()
    bot_ctx["group_id"] = str(bcfg.get("group_id") or GROUP).strip()
    sboxes = get_bot_sandboxes(bot_id)
    enabled_groups = {str(s["group_id"]) for s in sboxes if s.get("enabled", True)}
    if not enabled_groups and bot_ctx["group_id"]:
        enabled_groups = {bot_ctx["group_id"]}

    ver = int(websockets.__version__.split(".")[0])
    hdr = {"Authorization": "Bearer " + ws_token}
    kw = {"additional_headers": hdr} if ver >= 14 else {"extra_headers": hdr}
    async with websockets.connect(ws_url, ping_interval=30, ping_timeout=30, **kw) as ws:
        log.info(
            "bot=%s(%s) connected to NapCat(%s), sandboxes=%s",
            bot_id,
            bot_ctx["qq"],
            ws_url,
            sorted(enabled_groups),
        )
        surf_task = asyncio.create_task(topic_surf_loop(ws, bot_ctx))
        try:
            async for raw in ws:
                try:
                    ev = json.loads(raw)
                except Exception:
                    continue
                if ev.get("post_type") != "message" or ev.get("message_type") != "group":
                    continue
                gid = str(ev.get("group_id") or "")
                if gid not in enabled_groups:
                    continue
                asyncio.create_task(on_group_message(ws, ev, bot_ctx, gid))
        finally:
            surf_task.cancel()


async def bot_loop(bot_cfg: dict) -> None:
    delay = 2
    bot_ctx = {
        "id": bot_cfg["id"],
        "qq": str(bot_cfg.get("qq") or BOT_QQ),
        "group_id": str(bot_cfg.get("group_id") or GROUP),
        "patrol_lock": asyncio.Lock(),
        "last_patrol_ts": 0.0,
    }
    while True:
        try:
            await run_once(bot_ctx)
            delay = 2
        except Exception as e:
            log.warning("bot=%s ws error: %s: %s; retry in %ss", bot_ctx["id"], type(e).__name__, e, delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, 30)


async def main() -> None:
    bots = [b for b in load_bots_config() if b.get("enabled", True)]
    if not bots:
        log.warning("no enabled bots in bots.json, idling")
        while True:
            await asyncio.sleep(30)
    await asyncio.gather(*(bot_loop(b) for b in bots))


if __name__ == "__main__":
    asyncio.run(main())
