#!/usr/bin/env python3
"""food_photo v2 — 餐點照片 → 地端模型估 → Claude 審查 → 地端從審查結果學習。

  food_photo.py estimate <image> [--date YYYY-MM-DD] [--time HH:MM] [--meal 午餐]
                                 [--share 0.5 | --persons 2] [--note ...]
                                 [--review auto|always|off] [--model ...] [--force] [--dry-run] [-v]
  food_photo.py review --id <id>              重新請 Claude 審這筆（用保存下來的照片）
  food_photo.py review-pending [--limit 10]   補審 pending / failed（API 掛掉時累積的）
  food_photo.py today [--date YYYY-MM-DD]     今天吃了多少、跟目標差多少（聊天用純文字）
  food_photo.py targets [--kcal 2000 --carb 250 --fat 65 --protein 100 [--from YYYY-MM-DD]]
  food_photo.py learning                      地端 vs Claude 的誤差、是否已「畢業」
  food_photo.py lessons [--all] [--disable ID | --enable ID]
  food_photo.py set --id <id> [--share 0.5] [--date YYYY-MM-DD] [--meal 晚餐] [--note ...]
  food_photo.py delete --id <id>
  food_photo.py list [--month YYYY-MM] [--limit 20] [--json]
  food_photo.py show --id <id>

學習怎麼運作（不是微調權重，是「skill 記憶」）：
  1. 地端視覺模型估第一輪，prompt 裡附上 food_lessons（Claude 歸納的通則）。
  2. 用品名到 food_reference 找 Claude 校正過的同類品項，有找到就讓地端再校正一輪（純文字，很快）。
  3. Claude 看照片 + 地端結果，給修正後的品項、這次的通則（lessons）。修正值寫進 photo_meals（最終值），
     地端原始值留在 local_*；品項寫進 food_reference、通則寫進 food_lessons。
  4. 最近 N 筆地端誤差中位數夠小就「畢業」：auto 模式只抽樣審查（加上低信心的照片），省 API 費用。

環境變數（會自己讀 .env）：
  FOOD_DSN                必要，例 postgresql://meals:pw@127.0.0.1:5432/meals
  OLLAMA_URL              預設 http://127.0.0.1:11434
  FOOD_PHOTO_MODEL        地端視覺模型，預設 qwen3-vl:8b
  FOOD_PHOTO_TIMEOUT      預設 300 秒
  FOOD_TZ                 預設 Asia/Taipei
  FOOD_PHOTO_DIR          照片保存位置，預設 ~/.local/share/food-photos
  FOOD_REVIEW_MODE        auto（預設）| always | off
  FOOD_REVIEW_MODEL       預設 claude-sonnet-5-6
  FOOD_REVIEW_API_KEY     沒設就用 ANTHROPIC_API_KEY
  FOOD_REVIEW_URL         預設 https://api.anthropic.com/v1/messages
  FOOD_REVIEW_EFFORT      思考多寡 low（預設，較快較省）| medium | high；空白＝模型預設
  FOOD_REVIEW_MAX_TOKENS  輸出上限（含思考），預設 16000
  FOOD_REVIEW_SAMPLE      畢業後的抽審比例，預設 0.2
  FOOD_GRADUATE_N         看最近幾筆審查，預設 20
  FOOD_GRADUATE_MEDIAN    誤差中位數門檻，預設 0.15（15%）
  FOOD_LESSONS_MAX        prompt 最多帶幾條 lesson，預設 25
  FOOD_LANGFUSE_HOST      例 http://127.0.0.1:3105；和下面兩個 key 都有才送 trace（失敗不影響記錄）
  FOOD_LANGFUSE_PUBLIC_KEY / FOOD_LANGFUSE_SECRET_KEY   Langfuse「claude」project 的 key
  FOOD_REVIEW_PRICE_IN / FOOD_REVIEW_PRICE_OUT          選填，USD / 百萬 token，用來算 cost_details

照片只會送到 OLLAMA_URL 和（審查時）FOOD_REVIEW_URL。
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import random
import re
import shutil
import statistics
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse, unquote

for _envfile in (".env", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")):
    try:
        for _line in open(_envfile, encoding="utf-8"):
            _line = _line.strip()
            if not _line or _line.startswith("#") or "=" not in _line:
                continue
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip("'").strip('"'))
    except OSError:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
E = os.environ.get
DSN = E("FOOD_DSN", "")
OLLAMA = E("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
MODEL = E("FOOD_PHOTO_MODEL", "qwen3-vl:8b")
TIMEOUT = int(E("FOOD_PHOTO_TIMEOUT", "300"))
TZ_NAME = E("FOOD_TZ", "Asia/Taipei")
PHOTO_DIR = os.path.expanduser(E("FOOD_PHOTO_DIR", "~/.local/share/food-photos"))
REVIEW_MODE = E("FOOD_REVIEW_MODE", "auto")
REVIEW_MODEL = E("FOOD_REVIEW_MODEL", "claude-sonnet-5-6")
REVIEW_KEY = E("FOOD_REVIEW_API_KEY") or E("ANTHROPIC_API_KEY", "")
REVIEW_URL = E("FOOD_REVIEW_URL", "https://api.anthropic.com/v1/messages")
REVIEW_MAX_TOKENS = int(E("FOOD_REVIEW_MAX_TOKENS") or 16000)   # 思考也算在裡面，只收實際用掉的費用
REVIEW_EFFORT = E("FOOD_REVIEW_EFFORT", "low")                  # low | medium | high；空白＝模型預設
REVIEW_SAMPLE = float(E("FOOD_REVIEW_SAMPLE", "0.2"))
GRAD_N = int(E("FOOD_GRADUATE_N", "20"))
GRAD_MEDIAN = float(E("FOOD_GRADUATE_MEDIAN", "0.15"))
LESSONS_MAX = int(E("FOOD_LESSONS_MAX", "25"))
MAX_REVIEW_BYTES = 5 * 1024 * 1024  # Anthropic API 單張圖上限
# Langfuse（選用）：每次 Claude 審查記一筆 generation（模型、token、費用、地端 vs Claude）
LF_HOST = (E("FOOD_LANGFUSE_HOST") or E("LANGFUSE_HOST", "")).rstrip("/")
LF_PK = E("FOOD_LANGFUSE_PUBLIC_KEY") or E("LANGFUSE_PUBLIC_KEY", "")
LF_SK = E("FOOD_LANGFUSE_SECRET_KEY") or E("LANGFUSE_SECRET_KEY", "")
LF_MACHINE = E("FOOD_LANGFUSE_MACHINE", "local")
# 選填：每百萬 token 的美元價格。沒設就只送 token，費用交給 Langfuse 的模型價目表
PRICE_IN = float(E("FOOD_REVIEW_PRICE_IN") or 0)
PRICE_OUT = float(E("FOOD_REVIEW_PRICE_OUT") or 0)

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(TZ_NAME)
except Exception:  # 容器沒有 tzdata
    TZ = dt.timezone(dt.timedelta(hours=8), "UTC+8")

NUTRIENTS = ("kcal", "protein_g", "fat_g", "carb_g")
SESSION_ID = ""   # food-<照片 sha 前 12 碼>：同一張照片的地端呼叫與 Claude 審查串成同一個 session

ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "portion_g": {"type": "number"},
        "kcal": {"type": "number"},
        "protein_g": {"type": "number"},
        "fat_g": {"type": "number"},
        "carb_g": {"type": "number"},
        "confidence": {"type": "number"},
    },
    "required": ["name", "portion_g", "kcal", "protein_g", "fat_g", "carb_g", "confidence"],
    "additionalProperties": False,
}

SCHEMA = {
    "type": "object",
    "properties": {
        "items": {"type": "array", "items": ITEM_SCHEMA},
        "persons": {"type": "integer"},
        "notes": {"type": "string"},
    },
    "required": ["items", "persons", "notes"],
}

PROMPT = """你是營養估算助手。看這張食物照片，估算實際吃進去的營養。

規則：
- 份量用台灣市售常見份量判斷（便當、小吃、超商品項），單位是公克。
- 只估看得見的食物，看不出來的配料不要編。
- 醬料和烹調用油容易被低估，寧可高估。
- 飲料也算一項，含糖飲料要估糖分帶來的熱量。
- 熱量要和三大營養素對得上：kcal ≈ 4×蛋白質 + 9×脂肪 + 4×碳水（差 15% 以內）。
- confidence 是 0 到 1；品項模糊、份量看不出深度、或被容器遮住就給低分（0.3 以下）。
- persons：這份餐點看起來是幾個人吃的。一般個人餐點填 1；明顯是合菜、火鍋、大份量分享餐才填 2 以上。
- notes 用繁體中文，一句話說明判斷依據或最不確定的地方。
{lessons}只輸出 JSON。"""

REFINE_PROMPT = """你剛才看照片估了下面這份結果。這些品項過去曾由審查者用照片校正過，參考值列在後面
（參考值是「那次」的份量與營養，份量不同要按比例換算）。

請只在你判斷是同一種食物時參考它，修正你的估計；照片裡的份量仍以你看到的為準。
品項名稱、個數維持原樣，不要新增照片裡沒有的東西。輸出同樣格式的 JSON。

你的估計：
{estimate}

參考值：
{refs}
{lessons}只輸出 JSON。"""

REVIEW_PROMPT = """你是營養師，正在審查一個本機小模型對這張餐點照片的熱量估計，並教它變得更準。

本機模型的估計（JSON）：
{local}

本機模型目前已經學到的通則（編號: 內容）：
{lessons}

請做三件事，結果照指定的 JSON 格式回傳：
1. items：你看照片後認為正確的品項清單（可以改名、改份量、改營養、補漏掉的、刪掉不存在的）。
   份量用台灣市售常見份量，單位公克；kcal 要和三大營養素大致對得上（4/9/4）。
   名稱用簡短的繁體中文食物名（例如「滷雞腿」「白飯」「無糖綠茶」），之後會拿來當參考值查詢。
2. summary：一兩句繁體中文，說本機模型主要錯在哪（或說估得不錯）。
3. lessons：0–3 條「下次估其他照片也用得上」的通則，每條 50 字以內、具體可操作、跟台灣常見食物有關，
   例如「排骨便當的白飯通常 250 g 左右，不是 150 g」。不要寫只適用這張照片的描述。
   如果既有通則這次又被違反，可以原文重提（會累計權重）；估得很好就給空陣列。
persons 是這份餐點看起來是幾個人吃的。"""

# 用 structured outputs（output_config.format）拿 JSON，不用強制工具：
# Claude 5.5 之後的模型一律會先思考，tool_choice 指定工具會直接回 400。
# 這種 schema 每個 object 都要 additionalProperties: false，也不能用 maxItems / minimum（條數在 claude_review 裡切）。
REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {"type": "array", "items": ITEM_SCHEMA},
        "persons": {"type": "integer"},
        "summary": {"type": "string"},
        "local_quality": {"type": "string", "enum": ["good", "fair", "poor"]},
        "lessons": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["items", "persons", "summary", "local_quality", "lessons"],
    "additionalProperties": False,
}
STOP_WHY = {"max_tokens": "回答被截斷，可調高 FOOD_REVIEW_MAX_TOKENS", "refusal": "Claude 拒絕回答這張照片",
            "model_context_window_exceeded": "內容太長"}


def log(verbose, *msg):
    if verbose:
        print("[food_photo]", *msg, file=sys.stderr)


# ---------------------------------------------------------------- db

def connect():
    if not DSN:
        sys.exit("沒有 FOOD_DSN")
    try:
        import pg8000.dbapi  # noqa: WPS433
    except ImportError:
        sys.exit("找不到 pg8000（vendor 目錄沒掛到？）")
    u = urlparse(DSN)
    return pg8000.dbapi.connect(
        user=unquote(u.username or ""), password=unquote(u.password or ""),
        host=u.hostname or "127.0.0.1", port=u.port or 5432,
        database=(u.path or "/").lstrip("/"))


ROW = ("id, eaten_at, eaten_ts, meal, source, model, kcal, protein_g, fat_g, carb_g, share_ratio, "
       "note, items, local_model, local_items, local_kcal, local_protein_g, local_fat_g, local_carb_g, "
       "review_status, review_model, review_notes, image_path, image_sha256")
NUM_COLS = {"kcal", "protein_g", "fat_g", "carb_g", "share_ratio", "local_kcal",
            "local_protein_g", "local_fat_g", "local_carb_g"}


def row_json(r):
    d = dict(zip(ROW.split(", "), r))
    for k in ("eaten_at", "eaten_ts"):
        if d[k] is not None:
            d[k] = d[k].astimezone(TZ).isoformat(timespec="minutes") if isinstance(d[k], dt.datetime) else str(d[k])
    for k in NUM_COLS:
        if d.get(k) is not None:
            d[k] = round(float(d[k]), 1)
    for k in ("items", "local_items"):
        if isinstance(d.get(k), str):
            d[k] = json.loads(d[k])
    return d


def fetch_row(cur, meal_id):
    cur.execute(f"SELECT {ROW} FROM photo_meals WHERE id = %s", (meal_id,))
    r = cur.fetchone()
    return row_json(r) if r else None


# ---------------------------------------------------------------- helpers

def now_local():
    return dt.datetime.now(TZ)


def guess_meal(t: dt.datetime) -> str:
    h = t.hour + t.minute / 60
    if h < 4:
        return "宵夜"
    if h < 10.5:
        return "早餐"
    if h < 14.5:
        return "午餐"
    if h < 17.5:
        return "點心"
    if h < 21.5:
        return "晚餐"
    return "宵夜"


def media_type(raw: bytes) -> str:
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "image/jpeg"


def name_key(name: str) -> str:
    s = re.sub(r"[（(].*?[）)]", "", name or "")
    s = re.sub(r"[\s\W_]+", "", s.lower())
    return s


def lesson_key(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def bigrams(s: str):
    return {s[i:i + 2] for i in range(len(s) - 1)} or ({s} if s else set())


def similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if (a in b or b in a) and min(len(a), len(b)) >= 2:
        return 0.85
    x, y = bigrams(a), bigrams(b)
    return 2 * len(x & y) / (len(x) + len(y))


def normalize(res: dict):
    items = []
    for it in res.get("items") or []:
        try:
            item = {
                "name": str(it.get("name", "?")).strip() or "?",
                "portion_g": max(0.0, float(it.get("portion_g") or 0)),
                "kcal": max(0.0, float(it.get("kcal") or 0)),
                "protein_g": max(0.0, float(it.get("protein_g") or 0)),
                "fat_g": max(0.0, float(it.get("fat_g") or 0)),
                "carb_g": max(0.0, float(it.get("carb_g") or 0)),
                "confidence": max(0.0, min(1.0, float(it.get("confidence") or 0))),
            }
        except (TypeError, ValueError):
            continue
        items.append(item)
    try:
        persons = max(1, int(res.get("persons") or 1))
    except (TypeError, ValueError):
        persons = 1
    return items, persons, str(res.get("notes") or res.get("summary") or "")


def totals(items):
    return {k: round(sum(i[k] for i in items), 1) for k in NUTRIENTS}


# ---------------------------------------------------------------- local model (Ollama)

def ollama_chat(prompt: str, model: str, verbose: bool, image_b64: str | None = None):
    msg = {"role": "user", "content": prompt}
    if image_b64:
        msg["images"] = [image_b64]
    body = {"model": model, "messages": [msg], "stream": False, "think": False,
            "format": SCHEMA, "options": {"temperature": 0.1}}
    req = urllib.request.Request(f"{OLLAMA}/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          # ollama-trace-proxy：Langfuse「ollama」project 的 User = food-photo
                                          "X-Caller": "food-photo",
                                          **({"X-Session-Id": SESSION_ID} if SESSION_ID else {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"Ollama HTTP {e.code}: {e.read()[:300].decode('utf-8', 'replace')}")
    except Exception as e:
        sys.exit(f"連不到 Ollama {OLLAMA}：{e}")
    content = (data.get("message") or {}).get("content", "")
    log(verbose, f"model={model} image={'yes' if image_b64 else 'no'} "
                 f"eval={data.get('eval_count')} tok {(data.get('total_duration') or 0) / 1e9:.1f}s")
    if not content.strip():
        sys.exit(f"模型回了空內容（模型 {model} 可能不支援看圖）")
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        s, e = content.find("{"), content.rfind("}")
        if s >= 0 and e > s:
            try:
                return json.loads(content[s:e + 1])
            except json.JSONDecodeError:
                pass
        sys.exit(f"模型輸出不是 JSON：{content[:300]}")


def active_lessons(cur):
    cur.execute("""SELECT id, lesson FROM food_lessons WHERE active
                   ORDER BY hits DESC, last_seen DESC LIMIT %s""", (LESSONS_MAX,))
    return cur.fetchall()


def lessons_block(lessons) -> str:
    if not lessons:
        return ""
    lines = "\n".join(f"- {t}" for _, t in lessons)
    return f"\n過去審查歸納出的經驗（請遵守）：\n{lines}\n\n"


def find_refs(cur, items, limit=8):
    cur.execute("SELECT name_key, name, portion_g, kcal, protein_g, fat_g, carb_g, samples FROM food_reference")
    table = cur.fetchall()
    found, seen = [], set()
    for it in items:
        k = name_key(it["name"])
        best = max(table, key=lambda r: similarity(k, r[0]), default=None)
        if best and similarity(k, best[0]) >= 0.6 and best[0] not in seen:
            seen.add(best[0])
            found.append({"for": it["name"], "reference": best[1], "portion_g": float(best[2]),
                          "kcal": float(best[3]), "protein_g": float(best[4]), "fat_g": float(best[5]),
                          "carb_g": float(best[6]), "samples": best[7]})
    return found[:limit]


def local_estimate(cur, raw: bytes, model: str, verbose: bool):
    lessons = active_lessons(cur)
    lb = lessons_block(lessons)
    res = ollama_chat(PROMPT.replace("{lessons}", lb), model, verbose,
                      base64.b64encode(raw).decode())
    items, persons, notes = normalize(res)
    if not items:
        sys.exit("模型沒有辨識出任何食物")
    refs = find_refs(cur, items)
    if refs:
        log(verbose, f"refine with {len(refs)} reference(s): " + ", ".join(r["reference"] for r in refs))
        res2 = ollama_chat(REFINE_PROMPT.replace("{estimate}", json.dumps(
            {"items": items, "persons": persons, "notes": notes}, ensure_ascii=False))
            .replace("{refs}", json.dumps(refs, ensure_ascii=False, indent=1))
            .replace("{lessons}", lb), model, verbose)
        items2, persons2, notes2 = normalize(res2)
        if items2:
            items, persons, notes = items2, persons2, notes2 or notes
    return items, persons, notes, len(lessons), refs


# ---------------------------------------------------------------- Claude review

def _attr(key, val):
    if isinstance(val, bool):
        v = {"boolValue": val}
    elif isinstance(val, int):
        v = {"intValue": str(val)}
    elif isinstance(val, float):
        v = {"doubleValue": val}
    elif isinstance(val, (list, tuple)):
        v = {"arrayValue": {"values": [{"stringValue": str(x)} for x in val]}}
    else:
        v = {"stringValue": str(val)}
    return {"key": key, "value": v}


def langfuse_report(meal: dict, model: str, t0_ns: int, t1_ns: int, usage: dict, inp, out,
                    error: str | None, extra: dict, verbose: bool):
    """送一筆 OTLP/JSON generation 到 Langfuse。沒設定就跳過；任何錯誤只印在 -v，不影響流程。"""
    if not (LF_HOST and LF_PK and LF_SK):
        return False
    in_tok = int(usage.get("input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)
    cache_r = int(usage.get("cache_read_input_tokens") or 0)
    cache_w = int(usage.get("cache_creation_input_tokens") or 0)
    details = {"input": in_tok, "output": out_tok}
    if cache_r:
        details["cache_read_input_tokens"] = cache_r
    if cache_w:
        details["cache_creation_input_tokens"] = cache_w
    attrs = [
        _attr("langfuse.observation.type", "generation"),
        _attr("langfuse.observation.model.name", model),
        _attr("gen_ai.system", "anthropic"),
        _attr("langfuse.observation.usage_details", json.dumps(details)),
        _attr("langfuse.trace.name", "food-photo review"),
        _attr("langfuse.user.id", LF_MACHINE),
        _attr("langfuse.session.id", SESSION_ID or f"food-{meal.get('id')}"),
        _attr("langfuse.trace.tags", ["food-photo", LF_MACHINE, "api"]),
        _attr("langfuse.observation.input", json.dumps(inp, ensure_ascii=False)[:20000]),
        _attr("langfuse.observation.output", json.dumps(out, ensure_ascii=False)[:20000]),
        _attr("langfuse.trace.metadata.meal_id", str(meal.get("id"))),
        _attr("langfuse.trace.metadata.meal", str(meal.get("meal") or "")),
        _attr("langfuse.observation.metadata.local_model", str(meal.get("local_model") or MODEL)),
    ]
    for k, v in extra.items():
        if v is not None:
            attrs.append(_attr(f"langfuse.observation.metadata.{k}", str(v)))
    if PRICE_IN or PRICE_OUT:
        cost_in = (in_tok + cache_w * 1.25 + cache_r * 0.1) * PRICE_IN / 1e6
        cost_out = out_tok * PRICE_OUT / 1e6
        attrs.append(_attr("langfuse.observation.cost_details",
                           json.dumps({"input": round(cost_in, 6), "output": round(cost_out, 6),
                                       "total": round(cost_in + cost_out, 6)})))
    if error:
        attrs.append(_attr("langfuse.observation.level", "ERROR"))
        attrs.append(_attr("langfuse.observation.status_message", error[:500]))
    span = {"traceId": os.urandom(16).hex(), "spanId": os.urandom(8).hex(), "name": "claude-review",
            "kind": 3, "startTimeUnixNano": str(t0_ns), "endTimeUnixNano": str(t1_ns),
            "attributes": attrs, "status": {"code": 2 if error else 1}}
    body = {"resourceSpans": [{"resource": {"attributes": [_attr("service.name", "food-photo")]},
                               "scopeSpans": [{"scope": {"name": "food-photo"}, "spans": [span]}]}]}
    auth = base64.b64encode(f"{LF_PK}:{LF_SK}".encode()).decode()
    req = urllib.request.Request(f"{LF_HOST}/api/public/otel/v1/traces", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Basic {auth}",
                                          "x-langfuse-ingestion-version": "4"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            r.read()
        log(verbose, f"langfuse: sent ({in_tok}+{out_tok} tokens)")
        return True
    except Exception as e:  # noqa: BLE001 — trace 送不出去不能影響記錄
        log(verbose, f"langfuse: 送不出去（{e}）")
        return False


def claude_review(cur, raw: bytes, local: dict, verbose: bool, meal: dict | None = None):
    """回傳 (dict, None) 或 (None, 錯誤訊息)。成功時 dict 裡有 _model、_usage。"""
    if not REVIEW_KEY:
        return None, "沒有設定 FOOD_REVIEW_API_KEY / ANTHROPIC_API_KEY"
    if len(raw) > MAX_REVIEW_BYTES:
        return None, f"照片 {len(raw) / 1e6:.1f} MB 超過 5 MB，Claude 收不了"
    lessons = active_lessons(cur)
    ltxt = "\n".join(f"{i}: {t}" for i, t in lessons) or "（還沒有）"
    body = {
        "model": REVIEW_MODEL,
        "max_tokens": REVIEW_MAX_TOKENS,
        "output_config": {"format": {"type": "json_schema", "schema": REVIEW_SCHEMA},
                          **({"effort": REVIEW_EFFORT} if REVIEW_EFFORT else {})},
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": media_type(raw),
                                         "data": base64.b64encode(raw).decode()}},
            {"type": "text", "text": REVIEW_PROMPT.format(
                local=json.dumps(local, ensure_ascii=False, indent=1), lessons=ltxt)},
        ]}],
    }
    req = urllib.request.Request(REVIEW_URL, data=json.dumps(body).encode(), headers={
        "content-type": "application/json", "x-api-key": REVIEW_KEY,
        "anthropic-version": "2023-06-01"})
    meal = meal or {}
    lf_in = {"local_estimate": local, "lessons_in_prompt": len(lessons),
             "image": f"[{media_type(raw)} {len(raw)} bytes]"}
    t0 = time.time_ns()
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        err = f"Claude API HTTP {e.code}: {e.read()[:200].decode('utf-8', 'replace')}"
        langfuse_report(meal, REVIEW_MODEL, t0, time.time_ns(), {}, lf_in, None, err, {}, verbose)
        return None, err
    except Exception as e:
        err = f"連不到 Claude API：{e}"
        langfuse_report(meal, REVIEW_MODEL, t0, time.time_ns(), {}, lf_in, None, err, {}, verbose)
        return None, err
    t1 = time.time_ns()
    usage = data.get("usage") or {}
    model = data.get("model") or REVIEW_MODEL
    log(verbose, f"review model={model} in={usage.get('input_tokens')} out={usage.get('output_tokens')}")
    stop = data.get("stop_reason")
    text = "".join(b.get("text") or "" for b in data.get("content") or [] if b.get("type") == "text")
    out, err = None, None
    if stop != "end_turn":
        err = f"Claude 沒有完整回答（{stop}）：{STOP_WHY.get(stop, '之後會補審')}"
    else:
        try:
            out = json.loads(text)
            if not isinstance(out, dict):
                raise ValueError
        except ValueError:
            err = "Claude 回傳的不是預期的 JSON"
    if err:
        langfuse_report(meal, model, t0, t1, usage, lf_in, text[:2000], err, {"stop_reason": stop}, verbose)
        return None, err
    out["lessons"] = (out.get("lessons") or [])[:3]
    items, _, _ = normalize(out)
    lk = sum(float(i.get("kcal") or 0) for i in (local.get("items") or []))
    fk = sum(i["kcal"] for i in items)
    langfuse_report(meal, model, t0, t1, usage, lf_in, out, None, {
        "local_kcal": round(lk), "final_kcal": round(fk),
        "kcal_diff_pct": round((lk - fk) / fk, 3) if fk else None,
        "local_quality": out.get("local_quality"), "lessons_new": len(out["lessons"]), "stop_reason": stop}, verbose)
    return {**out, "_model": model, "_usage": usage}, None


def learning_stats(cur):
    cur.execute("""SELECT abs_pct_err FROM v_food_learning WHERE abs_pct_err IS NOT NULL
                   ORDER BY reviewed_at DESC LIMIT %s""", (GRAD_N,))
    errs = [float(r[0]) for r in cur.fetchall()]
    med = statistics.median(errs) if errs else None
    graduated = len(errs) >= GRAD_N and med is not None and med <= GRAD_MEDIAN
    return {"reviewed_recent": len(errs), "median_abs_err": None if med is None else round(med, 3),
            "graduated": graduated, "threshold": GRAD_MEDIAN, "window": GRAD_N}


def should_review(cur, mode: str, items) -> tuple[bool, str]:
    if mode == "off":
        return False, "審查關閉"
    if mode == "always":
        return True, "每筆都審"
    st = learning_stats(cur)
    if not st["graduated"]:
        return True, f"地端還在學（最近 {st['reviewed_recent']}/{GRAD_N} 筆）"
    low = min((i["confidence"] for i in items), default=1)
    if low < 0.5:
        return True, f"有低信心品項（{low:.2f}）"
    if random.random() < REVIEW_SAMPLE:
        return True, "已畢業，抽樣審查"
    return False, f"已畢業（誤差中位數 {st['median_abs_err']:.0%}），這筆不審"


def learn_from(cur, meal_id: int, items, lessons):
    """把 Claude 的結果存成地端之後用得到的記憶。回傳新增/加權的 lessons。"""
    for it in items:
        k = name_key(it["name"])
        if not k or it["portion_g"] <= 0:
            continue
        cur.execute("SELECT portion_g, kcal, protein_g, fat_g, carb_g, samples FROM food_reference WHERE name_key = %s", (k,))
        old = cur.fetchone()
        if old:
            n = min(int(old[5]), 9)   # 舊資料權重上限，讓新的校正能拉得動
            op = float(old[0])
            dens = [(float(old[i + 1]) / op * n + it[f] / it["portion_g"]) / (n + 1)
                    for i, f in enumerate(NUTRIENTS)]
            portion = (op * n + it["portion_g"]) / (n + 1)
            vals = [round(d * portion, 1) for d in dens]
            cur.execute("""UPDATE food_reference SET name=%s, portion_g=%s, kcal=%s, protein_g=%s, fat_g=%s,
                           carb_g=%s, samples=samples+1, source_meal_id=%s, updated_at=now() WHERE name_key=%s""",
                        (it["name"], round(portion, 1), *vals, meal_id, k))
        else:
            cur.execute("""INSERT INTO food_reference (name_key, name, portion_g, kcal, protein_g, fat_g, carb_g, source_meal_id)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (k, it["name"], it["portion_g"], it["kcal"], it["protein_g"], it["fat_g"], it["carb_g"], meal_id))
    learned = []
    for text in lessons or []:
        text = str(text).strip()[:120]
        key = lesson_key(text)
        if len(key) < 6:
            continue
        cur.execute("""INSERT INTO food_lessons (lesson, lesson_key, source_meal_id) VALUES (%s,%s,%s)
                       ON CONFLICT (lesson_key) DO UPDATE SET hits = food_lessons.hits + 1, last_seen = now(),
                                                              active = true
                       RETURNING hits""", (text, key, meal_id))
        learned.append({"lesson": text, "hits": cur.fetchone()[0]})
    return learned


def apply_review(cur, meal_id: int, review: dict, share_override: bool):
    items, persons, _ = normalize(review)
    if not items:
        return None
    t = totals(items)
    u = review.get("_usage") or {}
    sets = ("items=%s, kcal=%s, protein_g=%s, fat_g=%s, carb_g=%s, review_status='reviewed', review_model=%s, "
            "review_notes=%s, reviewed_at=now(), review_input_tokens=%s, review_output_tokens=%s")
    vals = [json.dumps(items, ensure_ascii=False), t["kcal"], t["protein_g"], t["fat_g"], t["carb_g"],
            review["_model"], str(review.get("summary") or "")[:500],
            int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
            + int(u.get("cache_creation_input_tokens") or 0),
            int(u.get("output_tokens") or 0)]
    if not share_override:
        sets += ", share_ratio=%s"
        vals.append(round(1.0 / persons, 4))
    cur.execute(f"UPDATE photo_meals SET {sets} WHERE id = %s", (*vals, meal_id))
    learned = learn_from(cur, meal_id, items, review.get("lessons"))
    return {"items": items, **t, "persons": persons, "learned": learned,
            "summary": review.get("summary"), "local_quality": review.get("local_quality")}


def run_review(conn, cur, meal: dict, raw: bytes, verbose: bool, share_override: bool):
    local = {"items": meal["local_items"] or meal["items"], "notes": meal.get("note") or ""}
    global SESSION_ID
    SESSION_ID = f"food-{(meal.get('image_sha256') or str(meal['id']))[:12]}"
    review, err = claude_review(cur, raw, local, verbose, meal)
    if err:
        if meal["review_status"] != "reviewed":   # 重審失敗時保留上次的審查結果
            cur.execute("UPDATE photo_meals SET review_status='failed', review_notes=%s WHERE id=%s",
                        (err[:500], meal["id"]))
            conn.commit()
        return {"status": "failed", "error": err, "kept_previous": meal["review_status"] == "reviewed"}
    res = apply_review(cur, meal["id"], review, share_override)
    if res is None:
        cur.execute("UPDATE photo_meals SET review_status='failed', review_notes=%s WHERE id=%s",
                    ("Claude 回了空的品項清單", meal["id"]))
        conn.commit()
        return {"status": "failed", "error": "Claude 回了空的品項清單"}
    conn.commit()
    lk = meal["local_kcal"] if meal["local_kcal"] is not None else meal["kcal"]
    res["status"] = "reviewed"
    res["model"] = review["_model"]
    res["usage"] = review.get("_usage")
    res["kcal_local"] = lk
    res["kcal_diff_pct"] = round((lk - res["kcal"]) / res["kcal"], 3) if res["kcal"] else None
    return res


# ---------------------------------------------------------------- day summary

def day_summary(cur, day: str):
    cur.execute("""SELECT meals, kcal, carb_g, fat_g, protein_g, kcal_target, carb_target, fat_target, protein_target
                   FROM v_photo_daily WHERE day = %s""", (day,))
    r = cur.fetchone()
    if not r:
        cur.execute("""SELECT kcal, carb_g, fat_g, protein_g FROM nutrition_targets
                       WHERE effective_from <= %s ORDER BY effective_from DESC LIMIT 1""", (day,))
        t = cur.fetchone() or (None, None, None, None)
        r = (0, 0, 0, 0, 0, *t)
    f = [None if v is None else float(v) for v in r]
    return {"date": day, "meals": int(f[0] or 0),
            "kcal": f[1], "carb_g": f[2], "fat_g": f[3], "protein_g": f[4],
            "kcal_target": f[5], "carb_target": f[6], "fat_target": f[7], "protein_target": f[8]}


def fmt_day(d) -> str:
    def line(label, v, tgt, unit):
        v = v or 0
        if not tgt:
            return f"{label} {v:,.0f}{unit}"
        diff = v - tgt
        tail = f"超過 {diff:,.0f}" if diff > 0 else f"還剩 {-diff:,.0f}"
        return f"{label} {v:,.0f} / {tgt:,.0f}{unit}（{v / tgt:.0%}，{tail}）"
    return "\n".join([
        f"📅 {d['date']}（{d['meals']} 餐）",
        line("🔥 熱量", d["kcal"], d["kcal_target"], " 卡"),
        line("碳水", d["carb_g"], d["carb_target"], " g"),
        line("脂肪", d["fat_g"], d["fat_target"], " g"),
        line("蛋白質", d["protein_g"], d["protein_target"], " g"),
    ])


def fmt_meal(meal: dict, review: dict | None, review_reason: str, day: dict) -> str:
    share = meal["share_ratio"] or 1
    lines = [f"🍱 {meal.get('meal') or ''} #{meal['id']}"]
    for it in meal["items"]:
        lines.append(f"・{it['name']} 約 {it['portion_g']:.0f} g，{it['kcal'] * share:.0f} 卡")
    lines.append(f"合計 {meal['kcal'] * share:.0f} 卡｜碳水 {meal['carb_g'] * share:.0f} g｜"
                 f"脂肪 {meal['fat_g'] * share:.0f} g｜蛋白質 {meal['protein_g'] * share:.0f} g"
                 + (f"（{share:.2f} 份）" if share != 1 else ""))
    if review and review.get("status") == "reviewed":
        d = review.get("kcal_diff_pct")
        diff = f"，地端原本估 {review['kcal_local'] * share:.0f} 卡（{d:+.0%}）" if d is not None else ""
        lines.append(f"✅ Claude 審過{diff}")
        if review.get("summary"):
            lines.append(f"　{review['summary']}")
        if review.get("learned"):
            lines.append("📘 地端學到：" + "；".join(l["lesson"] for l in review["learned"]))
    elif review and review.get("status") == "failed" and review.get("kept_previous"):
        lines.append(f"⚠️ 重審失敗（{review['error'][:60]}），保留上次 Claude 的審查結果")
    elif review and review.get("status") == "failed":
        lines.append(f"⚠️ 這筆先用地端估計（Claude 審查失敗：{review['error'][:60]}），之後會補審")
    else:
        low = min(meal["items"], key=lambda i: i["confidence"])
        lines.append(f"🤖 地端估計（{review_reason}）；最不確定：{low['name']}")
    lines.append("")
    lines.append(fmt_day(day))
    return "\n".join(lines)


# ---------------------------------------------------------------- commands

def save_photo(path: str, raw: bytes, sha: str, verbose: bool) -> str:
    ext = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(media_type(raw), ".jpg")
    dst = os.path.join(PHOTO_DIR, sha[:2], sha + ext)
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if not os.path.exists(dst):
            shutil.copyfile(path, dst)
        return dst
    except OSError as e:
        log(verbose, f"照片保存失敗（{e}），改記原始路徑")
        return path


def cmd_estimate(a):
    if not os.path.isfile(a.image):
        sys.exit(f"找不到檔案：{a.image}")
    raw = open(a.image, "rb").read()
    if not raw:
        sys.exit("檔案是空的")
    sha = hashlib.sha256(raw).hexdigest()
    global SESSION_ID
    SESSION_ID = f"food-{sha[:12]}"
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM photo_meals WHERE image_sha256 = %s", (sha,))
        old = cur.fetchone()
        if old and not a.force:
            meal = fetch_row(cur, old[0])
            day = day_summary(cur, meal["eaten_at"])
            meal["duplicate"] = True
            meal["day"] = day
            meal["reply_text"] = f"這張照片已經記過了（#{meal['id']}，{meal['eaten_at']}）。\n\n" + fmt_day(day)
            print(json.dumps(meal, ensure_ascii=False, indent=2))
            return

        model = a.model or MODEL
        items, persons, notes, n_lessons, refs = local_estimate(cur, raw, model, a.verbose)
        t = totals(items)
        share_override = a.share is not None or a.persons is not None
        share = a.share if a.share is not None else 1.0 / (a.persons or persons)
        when = now_local()
        if a.date or a.time:
            d = dt.date.fromisoformat(a.date) if a.date else when.date()
            hm = dt.time.fromisoformat(a.time) if a.time else when.time()
            when = dt.datetime.combine(d, hm, TZ)
        meal_name = a.meal or guess_meal(when)
        note = a.note or notes

        if a.dry_run:
            do, why = should_review(cur, a.review or REVIEW_MODE, items)
            print(json.dumps({"dry_run": True, "eaten_at": when.date().isoformat(), "meal": meal_name,
                              "share_ratio": round(share, 3), "persons": persons, "items": items, **t,
                              "note": note, "lessons_used": n_lessons, "references": refs,
                              "would_review": do, "review_reason": why}, ensure_ascii=False, indent=2))
            return

        path = save_photo(a.image, raw, sha, a.verbose)
        items_json = json.dumps(items, ensure_ascii=False)
        cur.execute(
            """INSERT INTO photo_meals (eaten_at, eaten_ts, meal, source, image_sha256, image_path, model, items,
                                        kcal, protein_g, fat_g, carb_g, share_ratio, note,
                                        local_model, local_items, local_kcal, local_protein_g, local_fat_g, local_carb_g,
                                        review_status, lessons_used, review_model, review_notes, reviewed_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s,NULL,NULL,NULL)
               ON CONFLICT (image_sha256) DO UPDATE SET
                 eaten_ts = EXCLUDED.eaten_ts, meal = EXCLUDED.meal, image_path = EXCLUDED.image_path,
                 model = EXCLUDED.model, items = EXCLUDED.items, kcal = EXCLUDED.kcal,
                 protein_g = EXCLUDED.protein_g, fat_g = EXCLUDED.fat_g, carb_g = EXCLUDED.carb_g,
                 note = EXCLUDED.note, local_model = EXCLUDED.local_model, local_items = EXCLUDED.local_items,
                 local_kcal = EXCLUDED.local_kcal, local_protein_g = EXCLUDED.local_protein_g,
                 local_fat_g = EXCLUDED.local_fat_g, local_carb_g = EXCLUDED.local_carb_g,
                 review_status = 'pending', lessons_used = EXCLUDED.lessons_used,
                 review_model = NULL, review_notes = NULL, reviewed_at = NULL
               RETURNING id""",
            (when.date().isoformat(), when, meal_name, a.source, sha, path, model, items_json,
             t["kcal"], t["protein_g"], t["fat_g"], t["carb_g"], round(share, 4), note,
             model, items_json, t["kcal"], t["protein_g"], t["fat_g"], t["carb_g"], n_lessons))
        meal_id = cur.fetchone()[0]
        conn.commit()

        do, why = should_review(cur, a.review or REVIEW_MODE, items)
        meal = fetch_row(cur, meal_id)
        review = None
        if do:
            review = run_review(conn, cur, meal, raw, a.verbose, share_override)
        else:
            cur.execute("UPDATE photo_meals SET review_status='skipped', review_notes=%s WHERE id=%s", (why, meal_id))
            conn.commit()
        meal = fetch_row(cur, meal_id)
        day = day_summary(cur, meal["eaten_at"])
        out = {**meal, "persons_guess": persons, "lessons_used": n_lessons,
               "references_used": [r["reference"] for r in refs],
               "kcal_after_share": round(meal["kcal"] * meal["share_ratio"], 1),
               "review": review or {"status": "skipped", "reason": why}, "day": day,
               "reply_text": fmt_meal(meal, review, why, day)}
        print(json.dumps(out, ensure_ascii=False, indent=2))
    finally:
        conn.close()


def load_image(meal: dict) -> bytes:
    p = meal.get("image_path")
    if not p or not os.path.isfile(p):
        sys.exit(f"#{meal['id']} 沒有保存照片（{p}），沒辦法重審")
    return open(p, "rb").read()


def cmd_review(a):
    conn = connect()
    try:
        cur = conn.cursor()
        meal = fetch_row(cur, a.id)
        if not meal:
            sys.exit(f"找不到 id {a.id}")
        if meal["review_status"] == "reviewed" and not a.force:
            sys.exit(f"#{a.id} 已經審過了（要重審加 --force）")
        res = run_review(conn, cur, meal, load_image(meal), a.verbose, share_override=meal["share_ratio"] != 1)
        meal = fetch_row(cur, a.id)
        day = day_summary(cur, meal["eaten_at"])
        print(json.dumps({**meal, "review": res, "day": day,
                          "reply_text": fmt_meal(meal, res, "", day)}, ensure_ascii=False, indent=2))
    finally:
        conn.close()


def cmd_review_pending(a):
    conn = connect()
    done = []
    try:
        cur = conn.cursor()
        cur.execute("""SELECT id FROM photo_meals WHERE review_status IN ('pending','failed')
                       AND image_path IS NOT NULL ORDER BY id LIMIT %s""", (a.limit,))
        for (mid,) in cur.fetchall():
            meal = fetch_row(cur, mid)
            if not meal.get("image_path") or not os.path.isfile(meal["image_path"]):
                done.append({"id": mid, "status": "no_image"})
                continue
            res = run_review(conn, cur, meal, load_image(meal), a.verbose, share_override=meal["share_ratio"] != 1)
            done.append({"id": mid, "status": res["status"], "kcal": res.get("kcal"),
                         "kcal_diff_pct": res.get("kcal_diff_pct"), "error": res.get("error")})
    finally:
        conn.close()
    print(json.dumps({"processed": done}, ensure_ascii=False, indent=2))


def cmd_today(a):
    day = a.date or now_local().date().isoformat()
    conn = connect()
    try:
        cur = conn.cursor()
        d = day_summary(cur, day)
        cur.execute("""SELECT id, meal, round(kcal*share_ratio), review_status, items FROM photo_meals
                       WHERE eaten_at = %s ORDER BY COALESCE(eaten_ts, created_at), id""", (day,))
        meals = cur.fetchall()
    finally:
        conn.close()
    lines = [fmt_day(d)]
    if meals:
        lines.append("")
        mark = {"reviewed": "✅", "skipped": "🤖", "pending": "⏳", "failed": "⚠️", "legacy": "·", "manual": "✏️"}
        for mid, m, kcal, st, items in meals:
            items = json.loads(items) if isinstance(items, str) else items
            names = "、".join(i["name"] for i in items[:3])
            lines.append(f"{mark.get(st, '')} #{mid} {m or ''} {float(kcal):.0f} 卡 {names}")
    if a.json:
        print(json.dumps({**d, "reply_text": "\n".join(lines)}, ensure_ascii=False, indent=2))
    else:
        print("\n".join(lines))


def cmd_targets(a):
    conn = connect()
    try:
        cur = conn.cursor()
        vals = (a.kcal, a.carb, a.fat, a.protein)
        if any(v is not None for v in vals):
            if not all(v is not None for v in vals):
                sys.exit("要改目標請四個一起給：--kcal --carb --fat --protein")
            start = a.since or now_local().date().isoformat()
            cur.execute("""INSERT INTO nutrition_targets (effective_from, kcal, carb_g, fat_g, protein_g, note)
                           VALUES (%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (effective_from) DO UPDATE SET kcal=EXCLUDED.kcal, carb_g=EXCLUDED.carb_g,
                             fat_g=EXCLUDED.fat_g, protein_g=EXCLUDED.protein_g, note=EXCLUDED.note""",
                        (start, *vals, a.note))
            conn.commit()
        cur.execute("SELECT effective_from, kcal, carb_g, fat_g, protein_g, note FROM nutrition_targets ORDER BY effective_from DESC LIMIT 5")
        rows = cur.fetchall()
    finally:
        conn.close()
    for r in rows:
        print(f"{r[0]} 起：{float(r[1]):.0f} 卡｜碳水 {float(r[2]):.0f} g｜脂肪 {float(r[3]):.0f} g｜蛋白質 {float(r[4]):.0f} g"
              + (f"（{r[5]}）" if r[5] else ""))


def cmd_learning(a):
    conn = connect()
    try:
        cur = conn.cursor()
        st = learning_stats(cur)
        cur.execute("""SELECT date_trunc('week', reviewed_at)::date, count(*),
                              percentile_cont(0.5) WITHIN GROUP (ORDER BY abs_pct_err)
                       FROM v_food_learning GROUP BY 1 ORDER BY 1 DESC LIMIT 8""")
        weeks = [{"week": str(w), "reviewed": n, "median_abs_err": round(float(m), 3)} for w, n, m in cur.fetchall()]
        cur.execute("SELECT count(*) FILTER (WHERE active), count(*) FROM food_lessons")
        la, lt = cur.fetchone()
        cur.execute("SELECT count(*) FROM food_reference")
        refs = cur.fetchone()[0]
        cur.execute("SELECT review_status, count(*) FROM photo_meals GROUP BY 1")
        status = dict(cur.fetchall())
    finally:
        conn.close()
    print(json.dumps({**st, "mode": REVIEW_MODE, "review_model": REVIEW_MODEL, "local_model": MODEL,
                      "lessons_active": la, "lessons_total": lt, "references": refs,
                      "status_counts": status, "weekly": weeks}, ensure_ascii=False, indent=2))


def cmd_lessons(a):
    conn = connect()
    try:
        cur = conn.cursor()
        if a.disable or a.enable:
            cur.execute("UPDATE food_lessons SET active = %s WHERE id = %s RETURNING id",
                        (bool(a.enable), a.enable or a.disable))
            if not cur.fetchone():
                sys.exit("找不到那條 lesson")
            conn.commit()
        cur.execute(f"""SELECT id, hits, active, lesson FROM food_lessons {'' if a.all else 'WHERE active'}
                        ORDER BY active DESC, hits DESC, last_seen DESC""")
        rows = cur.fetchall()
    finally:
        conn.close()
    if not rows:
        print("還沒有 lesson（等 Claude 審過幾筆就會有）")
    for i, h, act, t in rows:
        print(f"{'' if act else '（停用）'}#{i} ×{h}  {t}")


def cmd_set(a):
    sets, vals = [], []
    for col, v in (("share_ratio", a.share), ("eaten_at", a.date), ("note", a.note), ("meal", a.meal)):
        if v is not None:
            sets.append(f"{col} = %s")
            vals.append(v)
    if not sets:
        sys.exit("要改什麼？--share / --date / --meal / --note")
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(f"UPDATE photo_meals SET {', '.join(sets)} WHERE id = %s RETURNING id", (*vals, a.id))
        if not cur.fetchone():
            sys.exit(f"找不到 id {a.id}")
        conn.commit()
        meal = fetch_row(cur, a.id)
        day = day_summary(cur, meal["eaten_at"])
        print(json.dumps({**meal, "day": day, "reply_text": f"已更新 #{a.id}\n\n" + fmt_day(day)},
                         ensure_ascii=False, indent=2))
    finally:
        conn.close()


def cmd_delete(a):
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM photo_meals WHERE id = %s RETURNING id, eaten_at, kcal", (a.id,))
        r = cur.fetchone()
        if not r:
            sys.exit(f"找不到 id {a.id}")
        conn.commit()
        print(f"已刪除 #{r[0]}（{r[1]}，{float(r[2]):.0f} 卡）\n\n" + fmt_day(day_summary(cur, str(r[1]))))
    finally:
        conn.close()


def cmd_list(a):
    conn = connect()
    try:
        cur = conn.cursor()
        if a.month:
            cur.execute(f"""SELECT {ROW} FROM photo_meals WHERE to_char(eaten_at, 'YYYY-MM') = %s
                            ORDER BY eaten_at DESC, id DESC LIMIT %s""", (a.month, a.limit))
        else:
            cur.execute(f"SELECT {ROW} FROM photo_meals ORDER BY id DESC LIMIT %s", (a.limit,))
        rows = [row_json(r) for r in cur.fetchall()]
    finally:
        conn.close()
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    if not rows:
        print("沒有紀錄")
    for r in rows:
        names = "、".join(i["name"] for i in r["items"][:4])
        share = f"（{r['share_ratio']:.2f} 份）" if r["share_ratio"] != 1 else ""
        print(f"#{r['id']}  {r['eaten_at']} {r.get('meal') or ''}  {r['kcal'] * r['share_ratio']:.0f} 卡{share}  "
              f"[{r['review_status']}]  {names}")


def cmd_show(a):
    conn = connect()
    try:
        meal = fetch_row(conn.cursor(), a.id)
    finally:
        conn.close()
    if not meal:
        sys.exit(f"找不到 id {a.id}")
    print(json.dumps(meal, ensure_ascii=False, indent=2))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("estimate")
    e.add_argument("image")
    e.add_argument("--date")
    e.add_argument("--time", help="HH:MM，決定是哪一餐")
    e.add_argument("--meal", choices=["早餐", "午餐", "點心", "晚餐", "宵夜"])
    e.add_argument("--share", type=float, help="這筆算幾份（0.5 = 兩人分）")
    e.add_argument("--persons", type=int, help="人數，覆蓋模型猜的（share = 1/persons）")
    e.add_argument("--note")
    e.add_argument("--model")
    e.add_argument("--review", choices=["auto", "always", "off"])
    e.add_argument("--source", default="line")
    e.add_argument("--force", action="store_true", help="同一張照片重估")
    e.add_argument("--dry-run", action="store_true")
    e.add_argument("-v", "--verbose", action="store_true")
    e.set_defaults(fn=cmd_estimate)

    r = sub.add_parser("review")
    r.add_argument("--id", type=int, required=True)
    r.add_argument("--force", action="store_true")
    r.add_argument("-v", "--verbose", action="store_true")
    r.set_defaults(fn=cmd_review)

    rp = sub.add_parser("review-pending")
    rp.add_argument("--limit", type=int, default=10)
    rp.add_argument("-v", "--verbose", action="store_true")
    rp.set_defaults(fn=cmd_review_pending)

    t = sub.add_parser("today")
    t.add_argument("--date")
    t.add_argument("--json", action="store_true")
    t.set_defaults(fn=cmd_today)

    tg = sub.add_parser("targets")
    tg.add_argument("--kcal", type=float)
    tg.add_argument("--carb", type=float)
    tg.add_argument("--fat", type=float)
    tg.add_argument("--protein", type=float)
    tg.add_argument("--from", dest="since")
    tg.add_argument("--note")
    tg.set_defaults(fn=cmd_targets)

    sub.add_parser("learning").set_defaults(fn=cmd_learning)

    ls = sub.add_parser("lessons")
    ls.add_argument("--all", action="store_true")
    ls.add_argument("--disable", type=int)
    ls.add_argument("--enable", type=int)
    ls.set_defaults(fn=cmd_lessons)

    s = sub.add_parser("set")
    s.add_argument("--id", type=int, required=True)
    s.add_argument("--share", type=float)
    s.add_argument("--date")
    s.add_argument("--meal", choices=["早餐", "午餐", "點心", "晚餐", "宵夜"])
    s.add_argument("--note")
    s.set_defaults(fn=cmd_set)

    d = sub.add_parser("delete")
    d.add_argument("--id", type=int, required=True)
    d.set_defaults(fn=cmd_delete)

    li = sub.add_parser("list")
    li.add_argument("--month")
    li.add_argument("--limit", type=int, default=20)
    li.add_argument("--json", action="store_true")
    li.set_defaults(fn=cmd_list)

    sh = sub.add_parser("show")
    sh.add_argument("--id", type=int, required=True)
    sh.set_defaults(fn=cmd_show)

    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
