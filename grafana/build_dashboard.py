#!/usr/bin/env python3
"""
產生 grafana/calorie-tracker.json —「熱量攝取（拍照）」儀表板。
改面板改這裡再重跑：python3 build_dashboard.py > calorie-tracker.json

資料來源：meals 資料庫（photo_meals / v_photo_daily / nutrition_targets / food_lessons / v_food_learning）。
datasource 由匯入時的 ${DS_MEALS} 決定。「今天」= 時間範圍右端在 Asia/Taipei 的日期。
"""
import json

DS = {"type": "grafana-postgresql-datasource", "uid": "${DS_MEALS}"}
TZ = "Asia/Taipei"
TODAY = f"($__timeTo()::timestamptz AT TIME ZONE '{TZ}')::date"
DAY_TS = f"(day::timestamp AT TIME ZONE '{TZ}')"

BLUE, GREEN, ORANGE, RED, PURPLE, TEAL, YELLOW = (
    "#73A7FF", "#73BF69", "#FF9830", "#F2495C", "#B877D9", "#5BC4B4", "#FADE2A")


def target(sql: str, fmt: str = "time_series", ref: str = "A") -> dict:
    return {"datasource": DS, "refId": ref, "rawQuery": True, "editorMode": "code",
            "format": fmt, "rawSql": sql.strip()}


def color_override(name: str, color: str, **custom) -> dict:
    props = [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}]
    for k, v in custom.items():
        props.append({"id": f"custom.{k}", "value": v})
    return {"matcher": {"id": "byName", "options": name}, "properties": props}


panels = []

# ---------------------------------------------------------------- 今天（模仿 App 的進度條）
today_sql = f"""
WITH d AS (SELECT {TODAY} AS day),
t AS (SELECT nt.* FROM nutrition_targets nt, d WHERE nt.effective_from <= d.day
      ORDER BY nt.effective_from DESC LIMIT 1),
a AS (SELECT COALESCE(sum(kcal * share_ratio), 0) AS kcal, COALESCE(sum(carb_g * share_ratio), 0) AS carb,
             COALESCE(sum(fat_g * share_ratio), 0) AS fat, COALESCE(sum(protein_g * share_ratio), 0) AS protein
      FROM photo_meals, d WHERE eaten_at = d.day)
SELECT 1 AS o, '卡路里  ' || to_char(a.kcal, 'FM999,990') || ' / ' || to_char(t.kcal, 'FM999,990') || ' 卡' AS metric,
       round(a.kcal / t.kcal * 100) AS value FROM a, t
UNION ALL SELECT 2, '碳水化合物  ' || round(a.carb) || ' / ' || round(t.carb_g) || ' g', round(a.carb / NULLIF(t.carb_g, 0) * 100) FROM a, t
UNION ALL SELECT 3, '脂肪  ' || round(a.fat) || ' / ' || round(t.fat_g) || ' g', round(a.fat / NULLIF(t.fat_g, 0) * 100) FROM a, t
UNION ALL SELECT 4, '蛋白質  ' || round(a.protein) || ' / ' || round(t.protein_g) || ' g', round(a.protein / NULLIF(t.protein_g, 0) * 100) FROM a, t
ORDER BY o"""

panels.append({
    "type": "bargauge", "title": "今天 vs 目標", "datasource": DS,
    "gridPos": {"x": 0, "y": 0, "w": 12, "h": 9},
    "fieldConfig": {"defaults": {
        "unit": "percent", "min": 0, "max": 130, "decimals": 0,
        "color": {"mode": "thresholds"},
        "thresholds": {"mode": "absolute", "steps": [
            {"color": BLUE, "value": None}, {"color": ORANGE, "value": 100}, {"color": RED, "value": 115}]},
    }, "overrides": []},
    "options": {"orientation": "horizontal", "displayMode": "basic", "showUnfilled": True,
                "valueMode": "color", "namePlacement": "top", "sizing": "auto",
                "reduceOptions": {"calcs": ["lastNotNull"], "fields": "/^value$/", "values": True}},
    "transformations": [{"id": "organize", "options": {"excludeByName": {"o": True}}}],
    "targets": [target(today_sql, "table")],
})


def stat(title, x, y, w, h, sql, unit="", decimals=0, steps=None, text_mode="value", color_mode="value"):
    return {
        "type": "stat", "title": title, "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "fieldConfig": {"defaults": {
            "unit": unit, "decimals": decimals, "color": {"mode": "thresholds"},
            "thresholds": {"mode": "absolute", "steps": steps or [{"color": "text", "value": None}]},
            "mappings": []}, "overrides": []},
        "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                    "colorMode": color_mode, "graphMode": "none", "textMode": text_mode,
                    "justifyMode": "center"},
        "targets": [target(sql, "table")],
    }


remaining_sql = f"""
WITH d AS (SELECT {TODAY} AS day)
SELECT (SELECT kcal FROM nutrition_targets, d WHERE effective_from <= d.day ORDER BY effective_from DESC LIMIT 1)
     - (SELECT COALESCE(sum(kcal * share_ratio), 0) FROM photo_meals, d WHERE eaten_at = d.day) AS "還能吃"
"""
panels.append(stat("今天還能吃（負 = 超過）", 12, 0, 6, 5, remaining_sql, unit="none",
                   steps=[{"color": RED, "value": None}, {"color": GREEN, "value": 0}]))

meals_sql = f"""SELECT count(*) AS "今天記了幾餐" FROM photo_meals WHERE eaten_at = {TODAY}"""
panels.append(stat("今天記了幾餐", 18, 0, 6, 5, meals_sql))

err_sql = """
SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY abs_pct_err) AS "地端誤差中位數"
FROM (SELECT abs_pct_err FROM v_food_learning ORDER BY reviewed_at DESC LIMIT 20) x"""
panels.append(stat("地端 vs Claude 誤差（最近 20 筆中位數）", 12, 5, 6, 4, err_sql, unit="percentunit",
                   steps=[{"color": GREEN, "value": None}, {"color": ORANGE, "value": 0.15}, {"color": RED, "value": 0.3}]))

avg7_sql = f"""
SELECT round(avg(kcal)) AS "近 7 天平均" FROM v_photo_daily
WHERE day > {TODAY} - 7 AND day <= {TODAY}"""
panels.append(stat("近 7 天平均熱量（有記錄的天）", 18, 5, 6, 4, avg7_sql, unit="none"))

# ---------------------------------------------------------------- 每日趨勢
panels.append({
    "type": "timeseries", "title": "每日熱量 vs 目標", "datasource": DS,
    "gridPos": {"x": 0, "y": 9, "w": 12, "h": 9},
    "fieldConfig": {"defaults": {"unit": "none", "min": 0, "color": {"mode": "palette-classic"},
                                 "custom": {"drawStyle": "bars", "fillOpacity": 80, "lineWidth": 1,
                                            "barAlignment": 0, "showPoints": "never", "spanNulls": False}},
                    "overrides": [color_override("攝取", BLUE),
                                  color_override("目標", RED, drawStyle="line", fillOpacity=0, lineWidth=2,
                                                 lineStyle={"fill": "dash", "dash": [8, 6]}, spanNulls=True)]},
    "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                "tooltip": {"mode": "multi", "sort": "none"}},
    "targets": [target(f"""
SELECT {DAY_TS} AS time, kcal AS "攝取", kcal_target AS "目標"
FROM v_photo_daily WHERE $__timeFilter({DAY_TS}) ORDER BY 1""")],
})

panels.append({
    "type": "timeseries", "title": "熱量來源（碳水×4 / 脂肪×9 / 蛋白質×4）", "datasource": DS,
    "gridPos": {"x": 12, "y": 9, "w": 12, "h": 9},
    "fieldConfig": {"defaults": {"unit": "none", "min": 0, "color": {"mode": "palette-classic"},
                                 "custom": {"drawStyle": "bars", "fillOpacity": 85, "lineWidth": 0,
                                            "stacking": {"mode": "normal", "group": "A"},
                                            "showPoints": "never"}},
                    "overrides": [color_override("碳水", TEAL), color_override("脂肪", PURPLE),
                                  color_override("蛋白質", YELLOW)]},
    "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                "tooltip": {"mode": "multi", "sort": "none"}},
    "targets": [target(f"""
SELECT {DAY_TS} AS time, carb_g * 4 AS "碳水", fat_g * 9 AS "脂肪", protein_g * 4 AS "蛋白質"
FROM v_photo_daily WHERE $__timeFilter({DAY_TS}) ORDER BY 1""")],
})

panels.append({
    "type": "timeseries", "title": "三大營養素達成率（% of 目標）", "datasource": DS,
    "gridPos": {"x": 0, "y": 18, "w": 12, "h": 8},
    "fieldConfig": {"defaults": {"unit": "percent", "min": 0, "color": {"mode": "palette-classic"},
                                 "custom": {"drawStyle": "line", "lineWidth": 2, "fillOpacity": 0,
                                            "showPoints": "always", "pointSize": 5, "spanNulls": False,
                                            "thresholdsStyle": {"mode": "line+area"}},
                                 "thresholds": {"mode": "absolute", "steps": [
                                     {"color": "transparent", "value": None}, {"color": "#FF983022", "value": 100}]}},
                    "overrides": [color_override("碳水", TEAL), color_override("脂肪", PURPLE),
                                  color_override("蛋白質", YELLOW)]},
    "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                "tooltip": {"mode": "multi", "sort": "none"}},
    "targets": [target(f"""
SELECT {DAY_TS} AS time,
       round(carb_g / NULLIF(carb_target, 0) * 100) AS "碳水",
       round(fat_g / NULLIF(fat_target, 0) * 100) AS "脂肪",
       round(protein_g / NULLIF(protein_target, 0) * 100) AS "蛋白質"
FROM v_photo_daily WHERE $__timeFilter({DAY_TS}) ORDER BY 1""")],
})

panels.append({
    "type": "table", "title": "最近的餐", "datasource": DS,
    "gridPos": {"x": 12, "y": 18, "w": 12, "h": 8},
    "fieldConfig": {"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}}},
                    "overrides": [
                        {"matcher": {"id": "byName", "options": "地端→審查"},
                         "properties": [{"id": "unit", "value": "percentunit"}, {"id": "decimals", "value": 0}]},
                        {"matcher": {"id": "byName", "options": "時間"},
                         "properties": [{"id": "custom.width", "value": 130}]},
                        {"matcher": {"id": "byName", "options": "卡"},
                         "properties": [{"id": "custom.width", "value": 70}]}]},
    "options": {"showHeader": True, "cellHeight": "sm"},
    "targets": [target(f"""
SELECT to_char(COALESCE(eaten_ts, eaten_at::timestamptz) AT TIME ZONE '{TZ}', 'MM-DD HH24:MI') AS "時間",
       COALESCE(meal, '') AS "餐",
       (SELECT string_agg(i->>'name', '、') FROM jsonb_array_elements(items) i) AS "品項",
       round(kcal * share_ratio) AS "卡",
       CASE review_status WHEN 'reviewed' THEN '✅ Claude' WHEN 'skipped' THEN '🤖 地端' WHEN 'pending' THEN '⏳'
                          WHEN 'failed' THEN '⚠️ 待補審' ELSE review_status END AS "審查",
       CASE WHEN review_status = 'reviewed' AND kcal > 0 THEN (local_kcal - kcal) / kcal END AS "地端→審查",
       '#' || id AS "編號"
FROM photo_meals
WHERE $__timeFilter(COALESCE(eaten_ts, eaten_at::timestamptz))
ORDER BY COALESCE(eaten_ts, eaten_at::timestamptz) DESC LIMIT 40""", "table")],
})

# ---------------------------------------------------------------- 地端學習
panels.append({
    "type": "row", "title": "地端模型學習進度", "collapsed": False,
    "gridPos": {"x": 0, "y": 26, "w": 24, "h": 1}, "panels": [],
})

panels.append({
    "type": "timeseries", "title": "地端 vs Claude 熱量誤差（每週中位數，越低越好）", "datasource": DS,
    "gridPos": {"x": 0, "y": 27, "w": 12, "h": 8},
    "fieldConfig": {"defaults": {"color": {"mode": "palette-classic"},
                                 "custom": {"drawStyle": "line", "lineWidth": 2, "fillOpacity": 10,
                                            "showPoints": "always", "pointSize": 6, "spanNulls": True,
                                            "axisPlacement": "auto"}},
                    "overrides": [
                        {"matcher": {"id": "byName", "options": "誤差中位數"},
                         "properties": [{"id": "unit", "value": "percentunit"}, {"id": "min", "value": 0},
                                        {"id": "color", "value": {"mode": "fixed", "fixedColor": ORANGE}}]},
                        {"matcher": {"id": "byName", "options": "審查筆數"},
                         "properties": [{"id": "custom.drawStyle", "value": "bars"},
                                        {"id": "custom.axisPlacement", "value": "right"},
                                        {"id": "custom.fillOpacity", "value": 40},
                                        {"id": "color", "value": {"mode": "fixed", "fixedColor": BLUE}}]}]},
    "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                "tooltip": {"mode": "multi", "sort": "none"}},
    "targets": [target("""
SELECT date_trunc('week', reviewed_at) AS time,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY abs_pct_err) AS "誤差中位數",
       count(*) AS "審查筆數"
FROM v_food_learning WHERE $__timeFilter(reviewed_at) GROUP BY 1 ORDER BY 1""")],
})

panels.append({
    "type": "table", "title": "地端學到的經驗（Claude 歸納，×次數）", "datasource": DS,
    "gridPos": {"x": 12, "y": 27, "w": 12, "h": 8},
    "fieldConfig": {"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}}},
                    "overrides": [{"matcher": {"id": "byName", "options": "×"},
                                   "properties": [{"id": "custom.width", "value": 50}]},
                                  {"matcher": {"id": "byName", "options": "#"},
                                   "properties": [{"id": "custom.width", "value": 50}]}]},
    "options": {"showHeader": True, "cellHeight": "sm"},
    "targets": [target("""
SELECT id AS "#", hits AS "×", lesson AS "經驗", to_char(last_seen, 'MM-DD') AS "最近"
FROM food_lessons WHERE active ORDER BY hits DESC, last_seen DESC LIMIT 30""", "table")],
})

panels.append({
    "type": "timeseries", "title": "Claude 審查 token（每日；詳細與費用在 Langfuse「claude」project）", "datasource": DS,
    "gridPos": {"x": 0, "y": 35, "w": 24, "h": 7},
    "fieldConfig": {"defaults": {"unit": "short", "min": 0, "color": {"mode": "palette-classic"},
                                 "custom": {"drawStyle": "bars", "fillOpacity": 80, "lineWidth": 0,
                                            "stacking": {"mode": "normal", "group": "A"}, "showPoints": "never"}},
                    "overrides": [color_override("輸入", BLUE), color_override("輸出", ORANGE),
                                  {"matcher": {"id": "byName", "options": "審查次數"},
                                   "properties": [{"id": "custom.drawStyle", "value": "line"},
                                                  {"id": "custom.stacking", "value": {"mode": "none"}},
                                                  {"id": "custom.axisPlacement", "value": "right"},
                                                  {"id": "custom.lineWidth", "value": 2},
                                                  {"id": "custom.showPoints", "value": "always"},
                                                  {"id": "unit", "value": "none"},
                                                  {"id": "color", "value": {"mode": "fixed", "fixedColor": GREEN}}]}]},
    "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                "tooltip": {"mode": "multi", "sort": "none"}},
    "targets": [target(f"""
SELECT date_trunc('day', reviewed_at AT TIME ZONE '{TZ}') AT TIME ZONE '{TZ}' AS time,
       sum(review_input_tokens) AS "輸入", sum(review_output_tokens) AS "輸出", count(*) AS "審查次數"
FROM photo_meals
WHERE review_status = 'reviewed' AND review_input_tokens IS NOT NULL AND $__timeFilter(reviewed_at)
GROUP BY 1 ORDER BY 1""")],
})

dashboard = {
    "__inputs": [{"name": "DS_MEALS", "label": "meals", "type": "datasource",
                  "pluginId": "grafana-postgresql-datasource", "pluginName": "PostgreSQL"}],
    "uid": "calorie-tracker",
    "title": "熱量攝取（拍照）",
    "tags": ["nutrition", "food-photo"],
    "timezone": TZ,
    "schemaVersion": 39,
    "editable": True,
    "refresh": "5m",
    "time": {"from": "now-30d", "to": "now"},
    "templating": {"list": []},
    "panels": panels,
}

if __name__ == "__main__":
    print(json.dumps(dashboard, ensure_ascii=False, indent=2))
