#!/usr/bin/env python3
"""用審查過的照片重考地端模型：帶「經驗＋參考值」有沒有比較準。

  python3 evals/run_eval.py                          最近 20 張，比較 none 和 both
  python3 evals/run_eval.py --variants none,lessons,refs,both --limit 30 --runs 3
  python3 evals/run_eval.py --truth evals/truth.csv  有實際秤重的餐點改用實測熱量（欄位 id,kcal）

  none = 什麼都不帶   lessons = 只帶經驗   refs = 只帶參考值   both = 兩個都帶（正式流程）

- 每張照片只能用「那一餐審查之前」學到的東西，否則等於先看過答案。
- 對資料庫唯讀（參考值在暫存表重建）。只呼叫地端模型，不呼叫 Claude，照片不會離開 OLLAMA_URL。
- 標準答案預設是 Claude 審查後的值，所以分數是「跟 Claude 有多一致」，不是「有多正確」。
  而且 Claude 審查時看過地端的估計，答案可能稍微偏向當時的地端結果。
"""
import argparse
import csv
import datetime as dt
import json
import os
import random
import statistics as st
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import food_photo as fp  # noqa: E402

VARIANTS = {"none": (False, False), "lessons": (True, False), "refs": (False, True), "both": (True, True)}
MIN_MEALS = 10   # 少於這個數字不下結論


def load_meals(cur):
    cur.execute("""SELECT id, COALESCE(reviewed_at, created_at) AS at, image_path, items, kcal, protein_g
                   FROM photo_meals WHERE review_status = 'reviewed' AND kcal > 0 ORDER BY at, id""")
    out = []
    for i, at, path, items, kcal, protein in cur.fetchall():
        items = json.loads(items) if isinstance(items, str) else items
        out.append({"id": i, "at": at, "path": path, "items": items,
                    "kcal": float(kcal), "protein_g": float(protein or 0)})
    return out


def lessons_before(cur, meal):
    """那一餐之前就有的經驗。當時的 hits 沒有留下來，所以改用新到舊排序。"""
    cur.execute("""SELECT id, lesson FROM food_lessons
                   WHERE active AND created_at < %s AND source_meal_id IS DISTINCT FROM %s
                   ORDER BY created_at DESC, id DESC LIMIT %s""", (meal["at"], meal["id"], fp.LESSONS_MAX))
    return list(cur.fetchall())


def item_f1(pred, truth):
    """品項對上多少：名稱相似度 >= 0.6 算同一種，一個只能配一次。"""
    left, hit = [fp.name_key(t["name"]) for t in truth], 0
    for p in pred:
        k = fp.name_key(p["name"])
        best = max(left, key=lambda t: fp.similarity(k, t), default=None)
        if best is not None and fp.similarity(k, best) >= 0.6:
            left.remove(best)
            hit += 1
    return 2 * hit / (len(pred) + len(truth)) if pred or truth else 1.0


def score(items, meal, truth_kcal):
    t = fp.totals(items)
    signed = (t["kcal"] - truth_kcal) / truth_kcal
    return {"kcal": t["kcal"], "signed": signed, "err": abs(signed),
            "protein_err": abs(t["protein_g"] - meal["protein_g"]), "f1": item_f1(items, meal["items"])}


def summarize(rows, variant):
    r = [x for x in rows if x["variant"] == variant]
    ok = [x for x in r if "err" in x]
    out = {"answers": len(r), "failed": len(r) - len(ok)}
    if ok:
        out.update(median_err=st.median(x["err"] for x in ok), mean_err=st.fmean(x["err"] for x in ok),
                   within_15=sum(x["err"] <= 0.15 for x in ok) / len(ok), bias=st.median(x["signed"] for x in ok),
                   protein_mae=st.fmean(x["protein_err"] for x in ok), f1=st.fmean(x["f1"] for x in ok))
    return out


def compare(rows, base, other, seed=0):
    """同一張照片兩種做法相減（負 = other 比較準），再用 bootstrap 估 95% 區間。"""
    per = {}
    for x in rows:
        if "err" in x and x["variant"] in (base, other):
            per.setdefault(x["id"], {}).setdefault(x["variant"], []).append(x["err"])
    d = [st.median(v[other]) - st.median(v[base]) for v in per.values() if base in v and other in v]
    out = {"base": base, "other": other, "meals": len(d), "better": sum(x < -0.01 for x in d),
           "worse": sum(x > 0.01 for x in d)}
    if not d:
        return {**out, "verdict": "沒有可比較的照片"}
    rng = random.Random(seed)
    boot = sorted(st.fmean(rng.choices(d, k=len(d))) for _ in range(5000))
    lo, hi = boot[124], boot[4874]
    if len(d) < MIN_MEALS:
        verdict = f"照片太少（{len(d)} 張，至少要 {MIN_MEALS} 張），先不下結論"
    elif hi < 0:
        verdict = f"{other} 比較準，值得保留"
    elif lo > 0:
        verdict = f"{other} 反而比較不準，建議拿掉"
    else:
        verdict = "看不出差別：先加照片或增加 --runs，再決定要不要留"
    return {**out, "mean_diff": st.fmean(d), "ci95": [lo, hi], "verdict": verdict}


def report(meta, summary, comps):
    pct = lambda v: f"{v * 100:.1f}%"
    L = ["# food-photo-agent eval", "",
         f"{meta['time']}｜模型 {meta['model']}｜照片 {meta['meals']} 張 × {meta['runs']} 次｜"
         f"標準答案：實測 {meta['measured']} 張、Claude {meta['meals'] - meta['measured']} 張", "",
         "| 做法 | 熱量誤差中位數 | 平均誤差 | 誤差 15% 內 | 偏高／偏低 | 蛋白質平均差 | 品項 F1 | 失敗 |",
         "|---|--:|--:|--:|--:|--:|--:|--:|"]
    for v, s in summary.items():
        L.append(f"| {v} | " + (f"{pct(s['median_err'])} | {pct(s['mean_err'])} | {pct(s['within_15'])} | "
                 f"{s['bias'] * 100:+.1f}% | {s['protein_mae']:.1f} g | {s['f1']:.2f}" if "median_err" in s
                 else "— | — | — | — | — | —") + f" | {s['failed']}/{s['answers']} |")
    for c in comps:
        L += ["", f"**{c['other']} 對 {c['base']}：{c['verdict']}**"]
        if "ci95" in c:
            L.append(f"誤差平均差 {c['mean_diff'] * 100:+.1f} 個百分點（95% 區間 {c['ci95'][0] * 100:+.1f} 到 "
                     f"{c['ci95'][1] * 100:+.1f}，負數代表比較準）；{c['better']} 張變準、{c['worse']} 張變差。")
    return "\n".join(L) + "\n"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--variants", default="none,both", help="逗號分開，第一個當比較基準")
    p.add_argument("--limit", type=int, default=20, help="最近幾張照片")
    p.add_argument("--runs", type=int, default=1, help="每張每種做法跑幾次")
    p.add_argument("--min-history", type=int, default=5, help="之前至少審過幾餐才列入，太早的照片沒有東西可帶")
    p.add_argument("--model", default=fp.MODEL)
    p.add_argument("--truth", help="CSV：id,kcal（整份餐點的實測熱量，未乘 share）")
    p.add_argument("--out", default=os.path.join(HERE, "results"))
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    names = list(dict.fromkeys(x.strip() for x in a.variants.split(",") if x.strip()))
    if not names or set(names) - set(VARIANTS):
        p.error("--variants 只能用 " + "、".join(VARIANTS))
    if a.limit < 1 or a.runs < 1:
        p.error("--limit 和 --runs 至少是 1")
    truth = {}
    if a.truth:
        with open(a.truth, encoding="utf-8-sig", newline="") as f:
            truth = {int(r["id"]): float(r["kcal"]) for r in csv.DictReader(f) if (r.get("kcal") or "").strip()}
        if any(v <= 0 for v in truth.values()):
            p.error("--truth 的 kcal 要大於 0")

    conn = fp.connect()
    try:
        cur = conn.cursor()
        # 同名暫存表會優先被找到，learn_from / find_refs 不用改就能在這裡重建，不碰正式的表
        cur.execute("CREATE TEMP TABLE food_reference (LIKE public.food_reference INCLUDING ALL)")
        conn.commit()
        cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        conn.commit()

        meals = load_meals(cur)
        usable = [m for i, m in enumerate(meals) if i >= a.min_history and m["path"] and os.path.isfile(m["path"])]
        chosen = {m["id"] for m in usable[-a.limit:]}
        if not chosen:
            sys.exit(f"沒有可以考的照片：審查過 {len(meals)} 餐，前 {a.min_history} 餐不列入，而且照片檔要還在")
        print(f"{len(chosen)} 張 × {len(names)} 種做法 × {a.runs} 次，模型 {a.model}", file=sys.stderr)

        real_find_refs, rows, done = fp.find_refs, [], 0
        for m in meals:
            if m["id"] in chosen:
                with open(m["path"], "rb") as f:
                    raw = f.read()
                past = lessons_before(cur, m)
                for run in range(a.runs):
                    for v in names:
                        use_lessons, use_refs = VARIANTS[v]
                        fp.active_lessons = lambda _cur, on=use_lessons: past if on else []
                        fp.find_refs = real_find_refs if use_refs else (lambda *_a, **_k: [])
                        fp.SESSION_ID = f"eval-{m['id']}-{v}"
                        row = {"id": m["id"], "variant": v, "run": run}
                        try:
                            items, _, _, nl, refs = fp.local_estimate(cur, raw, a.model, a.verbose)
                            row.update(score(items, m, truth.get(m["id"], m["kcal"])), lessons=nl, refs=len(refs))
                        except SystemExit as e:   # food_photo 用 sys.exit 回報模型錯誤
                            row["error"] = str(e)[:300]
                        rows.append(row)
                done += 1
                print(f"  {done}/{len(chosen)} #{m['id']}", file=sys.stderr)
            fp.learn_from(cur, m["id"], fp.normalize({"items": m["items"]})[0], [])   # 考完才學這一餐
            conn.commit()
    finally:
        conn.close()

    summary = {v: summarize(rows, v) for v in names}
    comps = [compare(rows, names[0], v) for v in names[1:]]
    meta = {"time": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "model": a.model, "runs": a.runs,
            "meals": len(chosen), "measured": len(chosen & set(truth))}
    text = report(meta, summary, comps)
    os.makedirs(a.out, exist_ok=True)
    base = os.path.join(a.out, dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "summary": summary, "comparisons": comps, "rows": rows}, f, ensure_ascii=False, indent=1)
    with open(base + ".md", "w", encoding="utf-8") as f:
        f.write(text)
    print(text)
    print(f"明細：{base}.json", file=sys.stderr)
    if all("error" in r for r in rows):
        sys.exit("全部失敗，第一個錯誤：" + rows[0]["error"])


if __name__ == "__main__":
    main()
