---
name: food-photo
description: 使用者傳食物/餐點照片、或問「這餐多少熱量」「今天吃了多少」「還能吃多少」「熱量目標」時使用。照片先由本機視覺模型估熱量與三大營養素，再交給 Claude 審查修正，Claude 的修正會存成本機模型下次用的經驗（lessons / 參考值）。資料寫進 photo_meals，Grafana「熱量攝取」儀表板會顯示每日進度。也處理事後修正（幾人分、哪一天、哪一餐、刪除）。
---

# food-photo — 拍照記熱量（地端估 → Claude 審 → 地端學）

S=`python3 <專案路徑>/food_photo.py`（安裝時換成實際路徑）

## 餐點照片

1. 圖片路徑在訊息的 `[Image attached at: …]` 裡。拿不到路徑就說看不到檔案，
   **絕對不要自己看圖估熱量，也不要自己寫 SQL 或程式 INSERT 到 photo_meals**：數字和寫入都只能來自腳本。
   就算你看得懂照片、以前這樣做過，也一樣要跑腳本；直接寫入會被資料庫拒絕。
2. 執行 `$S estimate <image_path>`，需要時加參數：
   - 不是現在吃的：`--date 2026-12-23`、`--time 12:30`（時間決定早餐/午餐/點心/晚餐/宵夜），或直接 `--meal 晚餐`
   - 幾個人分：`--persons 2`（或 `--share 0.5`）
   - 使用者說「這張不用給 Claude 看」：`--review off`
   - 本機模型估一次、Claude 審一次，整個流程可能要 1–2 分鐘，先回一句「收到，估算中」再執行。
3. 把輸出 JSON 的 `reply_text` **原文**回給使用者（純文字，通訊軟體多半不渲染 Markdown）。不要改數字、不要自己加總。
   `reply_text` 已經包含：每項食物、合計、Claude 有沒有審過與地端差多少、地端這次學到什麼、今天累計 vs 目標。
4. `duplicate: true` 表示這張照片記過了，照 `reply_text` 回覆即可；使用者堅持要重估才加 `--force`。

## 其他問法

| 使用者說 | 指令 |
|---|---|
| 「今天吃了多少」「還能吃多少」 | `$S today`（昨天：`--date …`） |
| 「那是兩個人分」 | `$S set --id <id> --share 0.5` |
| 「那是昨天的晚餐」 | `$S set --id <id> --date 2026-12-23 --meal 晚餐` |
| 「刪掉那筆」 | `$S delete --id <id>` |
| 「最近吃了什麼」 | `$S list --month 2026-12` |
| 「那筆的細節」 | `$S show --id <id>` |
| 「目標改成 1800 卡、碳水 210、脂肪 55、蛋白質 130」 | `$S targets --kcal 1800 --carb 210 --fat 55 --protein 130`（四個都要給；不給參數 = 查目前目標） |
| 「地端學得怎樣」 | `$S learning`（誤差中位數、是否畢業、各週趨勢） |
| 「地端學了什麼」 | `$S lessons`；某條不對：`$S lessons --disable <編號>` |
| 「請 Claude 再看一次那筆」 | `$S review --id <id> --force` |
| 「把沒審到的補審」 | `$S review-pending` |

`today`、`set`、`delete` 的輸出也直接轉述（`set` 用 JSON 裡的 `reply_text`）。

## 運作方式（使用者問到時再解釋）

- 本機模型每次估都會帶上 Claude 之前歸納的通則（lessons），品名對得到的還會拿 Claude 校正過的參考值再修一輪。
- 最近 20 筆地端誤差中位數 ≤ 15% 就算「畢業」：之後只抽 20% 和低信心的照片給 Claude 審，省 API 費用。
- 審查時照片會送到 Anthropic API；`--review off` 的照片只留在本機。
- 照片估算本來就有 ±20–30% 的誤差，看趨勢比看單餐準。

## 界線

- 腳本只寫 photo_meals / food_lessons / food_reference / nutrition_targets。
- 使用者問健康風險，建議找醫師。
- 使用者問「這樣吃會不會胖」「該吃什麼」，可以根據數字給一般性的飲食觀察，但要講明是照片估計值，不是醫療或營養處方。
