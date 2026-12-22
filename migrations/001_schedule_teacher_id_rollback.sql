-- 001 回復（MariaDB）
--
-- 警告：移除 teacher_id 會遺失所有已記錄與回填的擁有者 ID。
-- 執行順序：
--   1. 先備份資料庫。
--   2. 先部署舊版程式（新版程式需要 teacher_id 欄位），再執行本檔。
--   3. 只在 `teacher_id` 與 `idx_schedule_date_stime` 由 001 建立時執行；
--      若遷移前已存在同名欄位或索引，本檔會將它刪除。

ALTER TABLE `schedule`
    DROP INDEX IF EXISTS `idx_schedule_date_stime`,
    DROP COLUMN IF EXISTS `teacher_id`;
