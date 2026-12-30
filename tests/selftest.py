#!/usr/bin/env python3
"""food_photo.py 端到端測試：假 Ollama + 假 Claude API + 一個「可以亂寫」的 Postgres。

  TEST_DSN=postgresql://meals:pw@127.0.0.1:5499/meals python3 -I tests/selftest.py

TEST_DSN 必須指向已套用 001/002 的測試資料庫（會寫入、會刪資料），不要指向正式的資料庫。
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "food_photo.py")
DSN = os.environ.get("TEST_DSN") or sys.exit("要設 TEST_DSN")
VENDOR = os.environ.get("TEST_VENDOR", "")

tmp = tempfile.mkdtemp(prefix="fp-test-")
log = os.path.join(tmp, "calls.jsonl")
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
srv = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "fake_services.py"), str(port), log])
time.sleep(0.6)

BASE_ENV = {
    "PATH": os.environ["PATH"], "HOME": tmp, "FOOD_DSN": DSN,
    "OLLAMA_URL": f"http://127.0.0.1:{port}", "FOOD_PHOTO_MODEL": "test-vision",
    "FOOD_REVIEW_URL": f"http://127.0.0.1:{port}/v1/messages", "FOOD_REVIEW_API_KEY": "test-key",
    "FOOD_REVIEW_MODEL": "claude-test", "FOOD_PHOTO_DIR": os.path.join(tmp, "photos"),
    "FOOD_REVIEW_MODE": "auto", "FOOD_GRADUATE_N": "20", "FOOD_REVIEW_SAMPLE": "0",
    "PYTHONPATH": VENDOR,
    "FOOD_LANGFUSE_HOST": f"http://127.0.0.1:{port}", "FOOD_LANGFUSE_PUBLIC_KEY": "pk-lf-test",
    "FOOD_LANGFUSE_SECRET_KEY": "sk-lf-test", "FOOD_REVIEW_PRICE_IN": "3", "FOOD_REVIEW_PRICE_OUT": "15",
}
fails = []


def run(*args, env=None, ok=True):
    e = dict(BASE_ENV, **(env or {}))
    p = subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True, env=e)
    if ok and p.returncode != 0:
        print(p.stdout, p.stderr)
        raise SystemExit(f"指令失敗：{args}")
    return p


def js(*args, **kw):
    return json.loads(run(*args, **kw).stdout)


def calls():
    if not os.path.exists(log):
        return []
    return [json.loads(l) for l in open(log, encoding="utf-8")]


def check(name, cond, detail=""):
    print(("✅" if cond else "❌"), name, "" if cond else detail)
    if not cond:
        fails.append(name)


def photo(tag: str) -> str:
    p = os.path.join(tmp, f"{tag}.jpg")
    with open(p, "wb") as f:
        f.write(b"\xff\xd8\xff\xe0" + tag.encode() * 50)
    return p


def sql(q):
    sys.path.insert(0, VENDOR) if VENDOR else None
    import pg8000.dbapi
    from urllib.parse import urlparse, unquote
    u = urlparse(DSN)
    c = pg8000.dbapi.connect(user=unquote(u.username), password=unquote(u.password), host=u.hostname,
                             port=u.port, database=u.path.lstrip("/"))
    cur = c.cursor()
    cur.execute(q)
    rows = cur.fetchall() if cur.description else None
    c.commit()
    c.close()
    return rows


try:
    sql("DELETE FROM food_lessons; DELETE FROM food_reference; DELETE FROM photo_meals WHERE source='test'")

    # 1. 第一張：地端估 → Claude 審 → 學到 lessons / reference
    n0 = len(calls())
    r = js("estimate", photo("meal1"), "--source", "test", "--date", "2026-12-23", "--time", "12:30")
    c = calls()[n0:]
    check("1 地端只呼叫一次（還沒有參考值）", [x["svc"] for x in c] == ["ollama", "claude", "langfuse"], c)
    lf = c[-1]
    import base64 as _b64
    check("1 Langfuse：Basic auth + ingestion v4", lf["auth"] == "Basic " + _b64.b64encode(b"pk-lf-test:sk-lf-test").decode()
          and lf["ingest_v"] == "4")
    a1 = lf["attrs"]
    check("1 Langfuse：generation、模型、token", a1["langfuse.observation.type"] == "generation"
          and a1["langfuse.observation.model.name"] == "claude-test"
          and json.loads(a1["langfuse.observation.usage_details"]) == {"input": 1500, "output": 300, "cache_read_input_tokens": 200}, a1)
    cost = json.loads(a1["langfuse.observation.cost_details"])
    check("1 Langfuse：費用 = 1500×3 + 200×0.3 + 300×15 /1e6", abs(cost["total"] - (1500 * 3 + 200 * 0.3 + 300 * 15) / 1e6) < 1e-9, cost)
    check("1 Langfuse：tags / user / session / 地端對照", a1["langfuse.trace.tags"] == ["food-photo", "local", "api"]
          and a1["langfuse.user.id"] == "local" and a1["langfuse.session.id"] == c[0]["session"]
          and a1["langfuse.observation.metadata.local_kcal"] == "590" and a1["langfuse.observation.metadata.final_kcal"] == "840", a1)
    check("1 Langfuse：不送照片本體", "base64" not in a1["langfuse.observation.input"] and "bytes]" in a1["langfuse.observation.input"])
    check("1 Ollama 帶 X-Caller: food-photo 與 session", c[0]["caller"] == "food-photo" and c[0]["session"].startswith("food-"))
    toks = sql(f"SELECT review_input_tokens, review_output_tokens FROM photo_meals WHERE id = {r['id']}")[0]
    check("1 token 存進 photo_meals（輸入含 cache）", tuple(toks) == (1700, 300), toks)
    check("1 Claude 收到圖片與正確 header", c[1]["media_type"] == "image/jpeg" and c[1]["auth_ok"]
          and c[1]["max_tokens"] >= 16000 and c[1]["effort"] == "low", c[1])
    check("1 狀態 reviewed、最終值用 Claude 的", r["review_status"] == "reviewed" and r["kcal"] == 840, r["kcal"])
    check("1 地端原始值保留", r["local_kcal"] == 590, r["local_kcal"])
    check("1 午餐 by --time", r["meal"] == "午餐", r["meal"])
    check("1 學到 2 條 lesson", len(r["review"]["learned"]) == 2)
    check("1 照片保存", os.path.isfile(r["image_path"]) and "photos" in r["image_path"])
    check("1 reply_text 有審查與今日進度", "Claude 審過" in r["reply_text"] and "/ 2,000 卡" in r["reply_text"],
          r["reply_text"])
    check("1 diff 百分比", abs(r["review"]["kcal_diff_pct"] - (590 - 840) / 840) < 0.002)
    refs = sql("SELECT name, portion_g FROM food_reference ORDER BY name")
    check("1 food_reference 3 筆", len(refs) == 3, refs)

    # 2. 第二張：prompt 帶 lessons，品名對到參考值 → 第二輪校正（無圖）
    n0 = len(calls())
    r2 = js("estimate", photo("meal2"), "--source", "test", "--date", "2026-12-23", "--time", "19:00")
    c = calls()[n0:]
    check("2 呼叫順序 ollama(圖)→ollama(無圖)→claude",
          [(x["svc"], x.get("image")) for x in c][:3] == [("ollama", True), ("ollama", False), ("claude", None)], c)
    check("2 第一輪 prompt 帶 lesson", "白飯通常 250 g" in c[0]["prompt"])
    check("2 第二輪 prompt 帶參考值", "參考值" in c[1]["prompt"] and "滷雞腿" in c[1]["prompt"])
    check("2 Claude 看得到既有 lessons", "白飯通常 250 g" in c[2]["text"])
    check("2 地端用了校正後的白飯（240 g）", r2["local_items"][0]["portion_g"] == 240, r2["local_items"])
    check("2 lessons_used = 2", r2["lessons_used"] == 2)
    check("2 晚餐", r2["meal"] == "晚餐")
    hits = sql("SELECT max(hits) FROM food_lessons")[0][0]
    check("2 Claude 重提的 lesson 累加 hits", hits == 2, hits)
    check("2 reference samples 累加", sql("SELECT samples FROM food_reference WHERE name='白飯'")[0][0] == 2)

    # 3. 重傳同一張 → duplicate，不打模型
    n0 = len(calls())
    r3 = js("estimate", photo("meal2"), "--source", "test")
    check("3 duplicate 不呼叫任何模型", r3.get("duplicate") and len(calls()) == n0)

    # 4. Claude 掛掉 → failed，留地端值；review-pending 補審
    r4 = js("estimate", photo("meal3"), "--source", "test", "--date", "2026-12-24",
            env={"FOOD_REVIEW_URL": f"http://127.0.0.1:{port}/v1/messages?FAIL"})
    check("4 失敗時狀態 failed、值 = 地端", r4["review_status"] == "failed" and r4["kcal"] == r4["local_kcal"])
    check("4 reply_text 提示之後補審", "之後會補審" in r4["reply_text"], r4["reply_text"])
    lf_err = [x for x in calls() if x["svc"] == "langfuse"][-1]
    check("4 失敗的審查在 Langfuse 記成 ERROR", lf_err["status"] == 2
          and lf_err["attrs"].get("langfuse.observation.level") == "ERROR", lf_err)
    rp = js("review-pending")
    check("4 review-pending 補審成功", any(p["id"] == r4["id"] and p["status"] == "reviewed" for p in rp["processed"]), rp)

    # 4a. 被截斷、拒答 → failed，說得出原因，token 仍記進 Langfuse
    for q, word in (("CUT", "截斷"), ("REFUSE", "拒絕")):
        rx = js("estimate", photo("meal3" + q), "--source", "test", "--date", "2026-12-24",
                env={"FOOD_REVIEW_URL": f"http://127.0.0.1:{port}/v1/messages?{q}"})
        lx = [x for x in calls() if x["svc"] == "langfuse"][-1]["attrs"]
        check(f"4a {q}：failed 並說明原因", rx["review_status"] == "failed" and word in rx["review"]["error"], rx["review"])
        check(f"4a {q}：token 有記", json.loads(lx["langfuse.observation.usage_details"])["input"] == 1500, lx)
        run("delete", "--id", str(rx["id"]))

    # 4b. Langfuse 掛了 → 照樣審查、照樣寫入
    r4b = js("estimate", photo("meal3b"), "--source", "test", "--date", "2026-12-24",
             env={"FOOD_LANGFUSE_HOST": "http://127.0.0.1:9"})
    check("4b Langfuse 連不上不影響審查", r4b["review_status"] == "reviewed")

    # 5. 沒 API key → failed 並說明
    r5 = js("estimate", photo("meal4"), "--source", "test", "--date", "2026-12-24",
            env={"FOOD_REVIEW_API_KEY": "", "ANTHROPIC_API_KEY": ""})
    check("5 沒 key 的錯誤訊息", r5["review"]["status"] == "failed" and "API_KEY" in r5["review"]["error"])

    # 6. 畢業：最近 2 筆誤差中位數 <= 門檻 → auto 不審
    n0 = len(calls())
    r6 = js("estimate", photo("meal5"), "--source", "test", "--date", "2026-12-24",
            env={"FOOD_GRADUATE_N": "2", "FOOD_GRADUATE_MEDIAN": "0.9"})
    check("6 畢業後高信心不審", r6["review_status"] == "skipped" and not any(x["svc"] == "claude" for x in calls()[n0:]),
          r6["review"])
    r6b = js("estimate", photo("meal6"), "--source", "test", "--review", "off")
    check("6 --review off", r6b["review_status"] == "skipped")

    # 7. 份數、目標、today、learning、lessons、delete
    r7 = js("set", "--id", str(r2["id"]), "--share", "0.5")
    check("7 set --share 反映在當日總量", r7["day"]["kcal"] == round(840 + 840 * 0.5), r7["day"])
    run("targets", "--kcal", "1800", "--carb", "210", "--fat", "55", "--protein", "130", "--from", "2026-12-24")
    t = js("today", "--date", "2026-12-24", "--json")
    check("7 新目標從 12/24 生效", t["kcal_target"] == 1800, t)
    t23 = js("today", "--date", "2026-12-23", "--json")
    check("7 12/23 仍是舊目標", t23["kcal_target"] == 2000, t23)
    lr = js("learning")
    check("7 learning 統計", lr["lessons_active"] == 2 and lr["references"] == 3 and lr["reviewed_recent"] >= 3, lr)
    lid = sql("SELECT id FROM food_lessons ORDER BY id LIMIT 1")[0][0]
    out = run("lessons", "--disable", str(lid)).stdout
    check("7 停用 lesson", f"#{lid}" not in out)
    n0 = len(calls())
    js("estimate", photo("meal7"), "--source", "test", "--review", "off")
    check("7 停用的 lesson 不再進 prompt", "便當的白飯" not in calls()[n0]["prompt"] or "角落" in calls()[n0]["prompt"])
    out = run("delete", "--id", str(r6b["id"])).stdout
    check("7 delete 附當日進度", "已刪除" in out and "熱量" in out)
    check("7 dry-run 不寫入", js("estimate", photo("meal8"), "--dry-run", "--source", "test")["dry_run"]
          and not sql("SELECT 1 FROM photo_meals WHERE note='dry'"))
    lst = run("list", "--limit", "3").stdout
    check("7 list 顯示狀態", "[reviewed]" in lst or "[skipped]" in lst, lst)

    # 8. agent 繞過腳本直接 INSERT（沒有照片 sha）→ 資料庫拒絕；純文字餐點可以
    try:
        sql("INSERT INTO photo_meals (eaten_at, items, source) VALUES ('2026-12-24', '[]', 'vision_estimate')")
        blocked = ""
    except Exception as e:
        blocked = str(e)
    check("8 直接 INSERT 被擋，提示改跑腳本", "food_photo.py estimate" in blocked, blocked)
    sql("INSERT INTO photo_meals (eaten_at, items, source) VALUES ('2026-12-24', '[]', 'text')")
    check("8 純文字餐點可以寫入", bool(sql("SELECT 1 FROM photo_meals WHERE source='text'")))
    sql("DELETE FROM photo_meals WHERE source='text'")
finally:
    srv.terminate()

print(f"\n{'全部通過' if not fails else f'{len(fails)} 項失敗：' + ', '.join(fails)}")
sys.exit(1 if fails else 0)
