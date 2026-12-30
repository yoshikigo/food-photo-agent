-- 002_learning.sql — 熱量追蹤 + 「地端估 → Claude 審 → 地端學」。可重複執行。
--   podman exec -i <postgres 容器> psql -U meals -d meals -v ON_ERROR_STOP=1 --single-transaction < sql/002_learning.sql
--
-- photo_meals 原本的 items / kcal / protein_g / fat_g / carb_g 意義不變：永遠是「最終採用」的值
-- （審查過 = Claude 修正後；沒審 = 地端估的），查詢端不用分辨來源。
-- 地端模型原始的估計另外存在 local_*，用來算「地端跟 Claude 差多少」→ 學習曲線。

ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS eaten_ts      timestamptz;
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS meal          text;          -- 早餐/午餐/點心/晚餐/宵夜
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS image_path    text;          -- 照片保存路徑（重審用）
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS local_model   text;
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS local_items   jsonb;
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS local_kcal    numeric;
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS local_protein_g numeric;
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS local_fat_g   numeric;
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS local_carb_g  numeric;
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS review_status text NOT NULL DEFAULT 'legacy';
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS review_model  text;
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS review_notes  text;
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS reviewed_at   timestamptz;
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS lessons_used  integer;       -- 估這筆時地端看到幾條 lesson
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS review_input_tokens  integer; -- Claude 審查用掉的 token（含 cache）
ALTER TABLE photo_meals ADD COLUMN IF NOT EXISTS review_output_tokens integer;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'photo_meals_review_status_chk') THEN
    ALTER TABLE photo_meals ADD CONSTRAINT photo_meals_review_status_chk
      CHECK (review_status IN ('legacy', 'pending', 'reviewed', 'skipped', 'failed', 'manual'));
  END IF;
END $$;

-- 舊資料：當時只有地端估，把它當成 local 也當成 final
UPDATE photo_meals
   SET local_items = items, local_kcal = kcal, local_protein_g = protein_g,
       local_fat_g = fat_g, local_carb_g = carb_g, local_model = model,
       eaten_ts = COALESCE(eaten_ts, created_at)
 WHERE review_status = 'legacy' AND local_items IS NULL;

CREATE INDEX IF NOT EXISTS photo_meals_review_idx ON photo_meals (review_status, reviewed_at);

-- 每日目標（可以隨時間改；查詢取 effective_from <= 當天 的最新一筆）
CREATE TABLE IF NOT EXISTS nutrition_targets (
  effective_from date PRIMARY KEY,
  kcal      numeric NOT NULL CHECK (kcal > 0),
  carb_g    numeric NOT NULL CHECK (carb_g >= 0),
  fat_g     numeric NOT NULL CHECK (fat_g >= 0),
  protein_g numeric NOT NULL CHECK (protein_g >= 0),
  note      text,
  created_at timestamptz DEFAULT now()
);
INSERT INTO nutrition_targets (effective_from, kcal, carb_g, fat_g, protein_g, note)
VALUES ('2000-01-01', 2000, 250, 65, 100, '範例目標，請自行修改')
ON CONFLICT (effective_from) DO NOTHING;

-- Claude 審查後歸納的通則（給地端模型的 prompt 用）
CREATE TABLE IF NOT EXISTS food_lessons (
  id         bigserial PRIMARY KEY,
  lesson     text NOT NULL,
  lesson_key text NOT NULL UNIQUE,      -- 正規化後的文字，用來去重
  hits       integer NOT NULL DEFAULT 1, -- Claude 重複提出幾次
  active     boolean NOT NULL DEFAULT true,
  source_meal_id bigint REFERENCES photo_meals(id) ON DELETE SET NULL,
  created_at timestamptz DEFAULT now(),
  last_seen  timestamptz DEFAULT now()
);

-- Claude 修正過的品項參考值（地端第二輪校正時用名稱找出來對照）
CREATE TABLE IF NOT EXISTS food_reference (
  name_key   text PRIMARY KEY,           -- 正規化品名
  name       text NOT NULL,
  portion_g  numeric NOT NULL,
  kcal       numeric NOT NULL,
  protein_g  numeric NOT NULL,
  fat_g      numeric NOT NULL,
  carb_g     numeric NOT NULL,
  samples    integer NOT NULL DEFAULT 1,
  source_meal_id bigint REFERENCES photo_meals(id) ON DELETE SET NULL,
  updated_at timestamptz DEFAULT now()
);

-- 每日攝取 vs 目標
CREATE OR REPLACE VIEW v_photo_daily AS
SELECT d.day,
       d.meals,
       d.kcal, d.carb_g, d.fat_g, d.protein_g,
       t.kcal AS kcal_target, t.carb_g AS carb_target,
       t.fat_g AS fat_target, t.protein_g AS protein_target
FROM (
  SELECT eaten_at AS day,
         count(*) AS meals,
         round(sum(kcal * share_ratio), 0)      AS kcal,
         round(sum(carb_g * share_ratio), 0)    AS carb_g,
         round(sum(fat_g * share_ratio), 0)     AS fat_g,
         round(sum(protein_g * share_ratio), 0) AS protein_g
  FROM photo_meals
  GROUP BY eaten_at
) d
LEFT JOIN LATERAL (
  SELECT * FROM nutrition_targets nt
  WHERE nt.effective_from <= d.day
  ORDER BY nt.effective_from DESC LIMIT 1
) t ON true;

-- 學習曲線：每筆審查過的餐，地端 vs Claude 的熱量誤差
CREATE OR REPLACE VIEW v_food_learning AS
SELECT id, eaten_at, COALESCE(reviewed_at, created_at) AS reviewed_at,
       local_model, review_model, lessons_used,
       local_kcal, kcal AS final_kcal,
       CASE WHEN kcal > 0 THEN abs(local_kcal - kcal) / kcal END AS abs_pct_err,
       local_protein_g, protein_g AS final_protein_g
FROM photo_meals
WHERE review_status = 'reviewed' AND local_kcal IS NOT NULL;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'grafana') THEN
    EXECUTE 'GRANT SELECT ON photo_meals, nutrition_targets, food_lessons, food_reference,
                              v_photo_daily, v_food_learning TO grafana';
  END IF;
END $$;
