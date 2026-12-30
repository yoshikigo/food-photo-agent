#!/usr/bin/env python3
"""測試用：假 Ollama（/api/chat）+ 假 Anthropic Messages API（/v1/messages）。

  python3 fake_services.py <port> <log.jsonl>

- Ollama：有圖 → 第一輪估計（白飯故意估太少）；沒圖 → 第二輪校正（把白飯拉到參考值附近）。
- Anthropic：照 claude-sonnet-5-6 的規則擋請求（見 claude_400），回 thinking + JSON 文字。
  請求內容裡有 "FAIL" 這個字（放在 FOOD_REVIEW_URL 的 query）就回 529；"CUT"／"REFUSE" 回被截斷／拒答。
每個請求記一行到 log，給 selftest 斷言用。
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT, LOG = int(sys.argv[1]), sys.argv[2]


def record(entry):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def claude_400(b):
    """claude-sonnet-5-6 會回 400 的寫法（官方 migration guide）。測試太寬鬆曾經讓強制工具的錯誤溜過去。"""
    if (b.get("tool_choice") or {}).get("type") in ("any", "tool"):
        return 'tool_choice: type "tool" and "any" are not supported for this model'
    if {"temperature", "top_p", "top_k"} & set(b):
        return "sampling parameters are not supported for this model"
    if (b.get("thinking") or {}).get("type") in ("disabled", "enabled"):
        return "thinking cannot be configured for this model"
    fmt = (b.get("output_config") or {}).get("format") or {}

    def bad(s):
        if isinstance(s, list):
            return next((x for x in map(bad, s) if x), None)
        if not isinstance(s, dict):
            return None
        if s.get("type") == "object" and s.get("additionalProperties") is not False:
            return "additionalProperties must be false"
        hit = {"minimum", "maximum", "maxItems", "minLength", "maxLength", "nullable"} & set(s)
        return f"unsupported keyword {hit}" if hit else next((x for x in map(bad, s.values()) if x), None)
    if fmt.get("type") != "json_schema":
        return "test expects output_config.format json_schema"
    return bad(fmt["schema"])


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/chat":
            msg = body["messages"][0]
            has_img = bool(msg.get("images"))
            record({"svc": "ollama", "image": has_img, "prompt": msg["content"], "model": body["model"],
                    "caller": self.headers.get("X-Caller"), "session": self.headers.get("X-Session-Id")})
            rice = 150 if has_img else 240
            res = {"items": [
                {"name": "白飯", "portion_g": rice, "kcal": round(rice * 1.4), "protein_g": round(rice * 0.025, 1),
                 "fat_g": 0.5, "carb_g": round(rice * 0.31, 1), "confidence": 0.7},
                {"name": "滷雞腿", "portion_g": 180, "kcal": 380, "protein_g": 34, "fat_g": 24, "carb_g": 4,
                 "confidence": 0.8}],
                "persons": 1, "notes": "便當" if has_img else "依參考值校正"}
            return self.reply(200, {"message": {"content": json.dumps(res, ensure_ascii=False)},
                                    "eval_count": 100, "total_duration": 1e9})
        if self.path.startswith("/v1/messages"):
            ok_hdr = self.headers.get("x-api-key") == "test-key" and self.headers.get("anthropic-version")
            content = body["messages"][0]["content"]
            img = next((c for c in content if c["type"] == "image"), None)
            text = next(c["text"] for c in content if c["type"] == "text")
            record({"svc": "claude", "auth_ok": bool(ok_hdr), "media_type": img and img["source"]["media_type"],
                    "max_tokens": body["max_tokens"], "effort": (body.get("output_config") or {}).get("effort"), "model": body["model"], "text": text})
            if "FAIL" in self.path:
                return self.reply(529, {"type": "error", "error": {"type": "overloaded_error"}})
            if not ok_hdr:
                return self.reply(401, {"type": "error"})
            why = claude_400(body)
            if why:
                return self.reply(400, {"type": "error", "error": {"type": "invalid_request_error", "message": why}})
            if "CUT" in self.path or body["max_tokens"] < 8000:      # 思考就用完額度，一個字都沒回
                return self.reply(200, {"model": body["model"], "stop_reason": "max_tokens", "content": [{"type": "thinking", "thinking": ""}],
                                        "usage": {"input_tokens": 1500, "output_tokens": body["max_tokens"]}})
            if "REFUSE" in self.path:
                return self.reply(200, {"model": body["model"], "stop_reason": "refusal", "content": [], "usage": {"input_tokens": 1500, "output_tokens": 0}})
            review = {"items": [
                {"name": "白飯", "portion_g": 250, "kcal": 350, "protein_g": 6, "fat_g": 0.8, "carb_g": 78,
                 "confidence": 0.9},
                {"name": "滷雞腿", "portion_g": 200, "kcal": 420, "protein_g": 38, "fat_g": 26, "carb_g": 4,
                 "confidence": 0.9},
                {"name": "炒高麗菜", "portion_g": 80, "kcal": 70, "protein_g": 1.5, "fat_g": 5, "carb_g": 5,
                 "confidence": 0.8}],
                "persons": 1, "summary": "白飯低估、漏了配菜。", "local_quality": "fair",
                "lessons": ["便當的白飯通常 250 g 左右，不是 150 g", "便當角落的配菜也要算進去"]}
            return self.reply(200, {"model": body["model"], "usage": {"input_tokens": 1500, "output_tokens": 300,
                                              "cache_read_input_tokens": 200},
                                    "stop_reason": "end_turn", "content": [
                                        {"type": "thinking", "thinking": "", "signature": "x"},
                                        {"type": "text", "text": json.dumps(review, ensure_ascii=False)}]})
        if self.path == "/api/public/otel/v1/traces":
            span = body["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
            attrs = {}
            for x in span["attributes"]:
                v = x["value"]
                attrs[x["key"]] = (v.get("stringValue") or v.get("intValue") or v.get("doubleValue")
                                   or [i["stringValue"] for i in v.get("arrayValue", {}).get("values", [])])
            record({"svc": "langfuse", "auth": self.headers.get("Authorization"),
                    "ingest_v": self.headers.get("x-langfuse-ingestion-version"), "attrs": attrs,
                    "status": span["status"]["code"]})
            return self.reply(200, {})
        self.reply(404, {})


HTTPServer(("127.0.0.1", PORT), H).serve_forever()
