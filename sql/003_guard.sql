-- 003_guard.sql — 擋掉「agent 自己看圖估完直接 INSERT」。可重複執行。
--   podman exec -i <postgres 容器> psql -U meals -d meals -v ON_ERROR_STOP=1 --single-transaction < sql/003_guard.sql
--
-- 實際遇過：聊天 agent 會繞過 food_photo.py 直接寫入，
-- 沒有照片、沒有地端估計、沒有 Claude 審查。food_photo.py 一定會帶 image_sha256，用它來分辨。
-- 只管新增；既有資料、UPDATE、DELETE 都不受影響。

CREATE OR REPLACE FUNCTION photo_meals_require_script() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.image_sha256 IS NULL AND NEW.source IS DISTINCT FROM 'text' THEN
    RAISE EXCEPTION '這餐沒有寫入：不可以自己估熱量後直接 INSERT 到 photo_meals'
      USING HINT = '有照片：執行 python3 food_photo.py estimate <圖片路徑>，'
                   '圖片路徑在訊息的 [Image attached at: …] 裡，然後原文回覆輸出的 reply_text。'
                   '只有使用者完全沒傳照片、只用文字描述餐點時，才可以用 source=''text'' 寫入。';
  END IF;
  RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER photo_meals_require_script
  BEFORE INSERT ON photo_meals FOR EACH ROW EXECUTE FUNCTION photo_meals_require_script();
