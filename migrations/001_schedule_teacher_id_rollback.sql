-- 001 回復（MariaDB）
--
-- 警告：移除 teacher_id 會遺失所有已記錄與回填的擁有者 ID。
-- 執行順序：
--   1. 先備份資料庫。
--   2. 先部署舊版程式（新版程式需要 teacher_id 欄位），再執行本檔。

ALTER TABLE `schedule`
    DROP INDEX IF EXISTS `idx_schedule_date_stime`,
    DROP COLUMN IF EXISTS `teacher_id`;
