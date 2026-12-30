-- 001_meals.sql — 照片估算的餐點。可重複執行。
--   podman exec -i <postgres 容器> psql -U meals -d meals -v ON_ERROR_STOP=1 --single-transaction < sql/001_meals.sql

CREATE TABLE IF NOT EXISTS photo_meals (
  id            bigserial PRIMARY KEY,
  eaten_at      date NOT NULL,
  source        text NOT NULL DEFAULT 'line',
  image_sha256  text UNIQUE,
  model         text,
  items         jsonb NOT NULL,              -- [{name, portion_g, kcal, protein_g, fat_g, carb_g, confidence}]
  kcal          numeric NOT NULL DEFAULT 0,  -- 由 food_photo.py 加總 items 後寫入
  protein_g     numeric,
  fat_g         numeric,
  carb_g        numeric,
  share_ratio   numeric NOT NULL DEFAULT 1.0,
  note          text,
  created_at    timestamptz DEFAULT now()
);

CREATE INDEX IF NOT EXISTS photo_meals_eaten_at_idx ON photo_meals (eaten_at);

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'grafana') THEN
    EXECUTE 'GRANT SELECT ON photo_meals TO grafana';
  END IF;
END $$;
