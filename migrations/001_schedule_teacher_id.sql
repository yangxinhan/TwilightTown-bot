-- 001：課表以 Discord 使用者 ID 判定課程擁有者（MariaDB）
--
-- 執行順序
--   1. 先備份資料庫，例如：
--        mysqldump --single-transaction <DB_NAME> schedule > schedule_backup.sql
--   2. 在部署新版程式「之前」執行本檔。
--   3. 本次遷移只新增欄位與索引，舊版程式在遷移後仍可正常運作。
--   4. 部署新版程式後，依下方查詢回填舊資料的擁有者。
--
-- 假設（儲存庫內沒有建表腳本，請先以 SHOW CREATE TABLE `schedule`; 確認）：
--   資料表 `schedule` 已有 id（主鍵）、date、stime、etime、title、description、teacher，
--   且使用支援交易的 InnoDB。
--
-- 首次執行前的檢查
--   以下查詢應沒有結果；若已有同名欄位或索引，請先停止並確認用途，
--   否則遷移會沿用它，回復時也會將它刪除：
--     SHOW COLUMNS FROM `schedule` WHERE Field = 'teacher_id';
--     SHOW INDEX FROM `schedule` WHERE Key_name = 'idx_schedule_date_stime';

ALTER TABLE `schedule`
    ADD COLUMN IF NOT EXISTS `teacher_id` BIGINT UNSIGNED NULL,
    ADD INDEX IF NOT EXISTS `idx_schedule_date_stime` (`date`, `stime`);

-- 列出尚未回填擁有者的鎮民。這些課程在回填前無法以指令修改或取消。
-- 部署新版前舊版程式新增的課程同樣是 NULL，請在部署後再執行一次。
SELECT `teacher`, COUNT(*) AS lessons, MIN(`date`) AS first_date, MAX(`date`) AS last_date
FROM `schedule`
WHERE `teacher_id` IS NULL
GROUP BY `teacher`
ORDER BY `teacher`;

-- 回填範本：請逐一向鎮民確認 Discord ID 後再執行。
-- 暱稱可能重複或改過，執行前先確認同名課程都屬於同一人；否則改以 `id` 逐筆回填。
-- UPDATE `schedule`
-- SET `teacher_id` = <DISCORD_USER_ID>
-- WHERE `teacher_id` IS NULL AND `teacher` = '<TEACHER_NAME>';
