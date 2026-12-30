#!/usr/bin/env python3
"""evals/run_eval.py 的測試：假 Ollama + 可以亂寫的 Postgres（會清空餐點、經驗、參考值）。

  TEST_DSN=postgresql://meals:pw@127.0.0.1:5432/meals_test python3 tests/test_eval.py
"""
import glob
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote, urlparse

import pg8000.dbapi

HERE = os.path.dirname(os.path.abspath(__file__))
DSN = os.environ.get("TEST_DSN") or sys.exit("要設 TEST_DSN")
tmp = tempfile.mkdtemp(prefix="fp-eval-")
log = os.path.join(tmp, "calls.jsonl")
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
srv = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "fake_services.py"), str(port), log])
time.sleep(0.6)
u = urlparse(DSN)
db = pg8000.dbapi.connect(user=unquote(u.username), password=unquote(u.password), host=u.hostname,
                          port=u.port, database=u.path.lstrip("/"))
cur, fails = db.cursor(), []


def check(name, cond, detail=""):
    print("✅" if cond else "❌", name, "" if cond else detail)
    if not cond:
        fails.append(name)


def q(sql, args=()):
    cur.execute(sql, args)
    rows = cur.fetchall() if cur.description else None
    db.commit()
    return rows


def evaluate(*args, url=None):
    out = tempfile.mkdtemp(dir=tmp)
    open(log, "w").close()
    p = subprocess.run([sys.executable, os.path.join(HERE, "..", "evals", "run_eval.py"), "--out", out, *args],
                       capture_output=True, text=True, env={
                           "PATH": os.environ["PATH"], "HOME": tmp, "FOOD_DSN": DSN, "FOOD_PHOTO_MODEL": "test-vision",
                           "OLLAMA_URL": url or f"http://127.0.0.1:{port}"})
    f = glob.glob(out + "/*.json")
    return p, json.load(open(f[0], encoding="utf-8")) if f else None, [json.loads(l) for l in open(log, encoding="utf-8")]


def state():
    return [q(f"SELECT * FROM {t} ORDER BY 1") for t in ("photo_meals", "food_lessons", "food_reference")] + \
        [q("SELECT last_value FROM food_lessons_id_seq")]


ITEMS = [{"name": "白飯", "portion_g": 250, "kcal": 350, "protein_g": 6, "fat_g": 1, "carb_g": 78, "confidence": .9},
         {"name": "滷雞腿", "portion_g": 180, "kcal": 380, "protein_g": 34, "fat_g": 24, "carb_g": 4, "confidence": .9}]
try:
    q("DELETE FROM food_lessons")
    q("DELETE FROM food_reference")
    q("DELETE FROM photo_meals")
    ids = []
    for i in range(16):
        path = os.path.join(tmp, f"{i}.jpg")
        open(path, "wb").write(b"\xff\xd8\xff\xe0" + str(i).encode() * 40)
        at = f"2026-12-01T00:{i:02d}:00+08:00"
        mid = q("""INSERT INTO photo_meals (eaten_at, source, image_sha256, image_path, items, kcal, protein_g, local_kcal,
                   review_status, reviewed_at) VALUES ('2026-12-01','test',%s,%s,%s,730,40,590,'reviewed',%s) RETURNING id""",
                (f"sha{i}", path, json.dumps(ITEMS, ensure_ascii=False), at))[0][0]
        ids.append(mid)
        q("INSERT INTO food_lessons (lesson, lesson_key, source_meal_id, created_at) VALUES (%s,%s,%s,%s)",
          (f"第{i:02d}餐的經驗", f"k{i}", mid, at))
    # 正式參考表放一個離譜的值：eval 要自己重建，不能讀到這個「未來」的資料
    q("""INSERT INTO food_reference (name_key, name, portion_g, kcal, protein_g, fat_g, carb_g)
         VALUES ('白飯','白飯',99999,99999,1,1,1)""")
    before = state()

    p, r, calls = evaluate("--limit", "20")
    check("執行成功", p.returncode == 0, p.stderr)
    check("前 5 餐不列入", r["meta"]["meals"] == 11, r["meta"])
    prompts = [c["prompt"] for c in calls if c["image"]]
    none, both = prompts[0::2], prompts[1::2]
    check("none 不帶經驗", not any("餐的經驗" in x for x in none))
    check("both 只帶那一餐之前的經驗", all(f"第{5 + n - 1:02d}餐" in x and f"第{5 + n:02d}餐" not in x
                                   for n, x in enumerate(both)), both[:1])
    check("參考值是重建的，沒有偷看正式表", not any("99999" in c["prompt"] for c in calls))
    s = r["summary"]
    check("none 誤差 = (730-590)/730", abs(s["none"]["median_err"] - 140 / 730) < 1e-6, s)
    check("both 用參考值校正後變準", s["both"]["median_err"] < 0.03, s)
    check("結論：保留", "值得保留" in r["comparisons"][0]["verdict"], r["comparisons"])
    check("品項 F1 = 1", s["both"]["f1"] == 1)
    check("沒有改到資料庫", state() == before)
    check("沒有呼叫 Claude", {c["svc"] for c in calls} == {"ollama"})

    p, r, _ = evaluate("--limit", "3", "--variants", "none,lessons,refs,both", "--runs", "2")
    check("四種做法 × 3 張 × 2 次", len(r["rows"]) == 24)
    check("照片太少不下結論", all("照片太少" in c["verdict"] for c in r["comparisons"]))
    check("只帶經驗不會觸發參考值", all(x["refs"] == 0 for x in r["rows"] if x["variant"] == "lessons"))

    truth = os.path.join(tmp, "truth.csv")
    open(truth, "w").write(f"id,kcal\n{ids[-1]},590\n")
    p, r, _ = evaluate("--limit", "1", "--truth", truth)
    check("實測熱量優先於 Claude", r["summary"]["none"]["median_err"] == 0 and r["meta"]["measured"] == 1, r["summary"])

    p, r, _ = evaluate("--limit", "2", url="http://127.0.0.1:9")
    check("模型連不上：記成失敗並回傳非 0", p.returncode != 0 and r["summary"]["none"]["failed"] == 2, p.stderr)
    p, r, _ = evaluate("--min-history", "99")
    check("沒有照片可考時說明原因", p.returncode != 0 and "沒有可以考的照片" in p.stderr, p.stderr)
finally:
    srv.terminate()
    q("DELETE FROM food_lessons")
    q("DELETE FROM food_reference")
    q("DELETE FROM photo_meals")
    db.close()

print("\n" + ("全部通過" if not fails else f"{len(fails)} 項失敗：" + "、".join(fails)))
sys.exit(bool(fails))
