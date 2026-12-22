r"""在真實 MariaDB 上驗證課表遷移、鎖定與回復 SQL。

腳本建立隨機名稱的暫存資料庫，結束時只刪除該資料庫；不讀取 .env，也不使用 DB_* 設定。
請使用測試主機，不要使用正式主機。帳號只需要 twilight_check_ 開頭資料庫的權限，建議以專用帳號限制範圍：

    CREATE USER 'twilight_check'@'127.0.0.1' IDENTIFIED BY '<密碼>';
    GRANT ALL ON `twilight\_check\_%`.* TO 'twilight_check'@'127.0.0.1';

帳號的主機部分須符合伺服器看到的連入位址；透過 Docker 或從其他主機連線時，請改成實際來源。

    TEST_DB_HOST=127.0.0.1 TEST_DB_USER=twilight_check python tests/mariadb_check.py

選用環境變數：TEST_DB_PORT（預設 3306）、TEST_DB_PASSWORD（未設定時會詢問）。
選用參數：--schema-file 檔案，內容為正式環境 SHOW CREATE TABLE `schedule` 的 CREATE TABLE 敘述，
用來以實際結構測試；省略時使用由程式碼推斷的結構。

離開碼：0 沒有失敗（可能有略過的項目，會列出原因）、1 有測試失敗或暫存資料庫未刪除、2 無法開始測試。
檔名不是 test_ 開頭，離線測試不會執行本檔。
"""

import argparse
import getpass
import os
import re
import secrets
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import mysql.connector
from mysql.connector import Error, errorcode

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import schedule_store as results  # noqa: E402
from schedule_store import ScheduleStore  # noqa: E402

MIGRATION = ROOT / 'migrations' / '001_schedule_teacher_id.sql'
ROLLBACK = ROOT / 'migrations' / '001_schedule_teacher_id_rollback.sql'
DATABASE_PREFIX = 'twilight_check_'
DATE = '2030-01-01'
# Discord ID 超過 32 位元，也超過 JavaScript 的安全整數範圍。
OWNER, OTHER = 1440166958904639599, 1440166958904639600

ASSUMED_SCHEMA = """CREATE TABLE `schedule` (
    `id` INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    `date` DATE NOT NULL,
    `stime` TIME NOT NULL,
    `etime` TIME NULL,
    `title` VARCHAR(255) NOT NULL,
    `description` TEXT NULL,
    `teacher` VARCHAR(255) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""

QUOTED = re.compile(r"""'(?:[^'\\]|\\.|'')*'|"(?:[^"\\]|\\.|"")*"|`(?:[^`]|``)*`""", re.DOTALL)
# 多個敘述、註解、指向其他物件的名稱，以及會讀寫其他資料表或檔案的語法。
FORBIDDEN_DDL = re.compile(
    r';|/\*|--|#|\.\s*[a-z_]|\(\s*LIKE\b'
    r'|\b(?:SELECT|REFERENCES|UNION|CONNECTION|DIRECTORY|NEXTVAL|LASTVAL|SETVAL|NEXT|PREVIOUS)\b', re.IGNORECASE)

settings = {}
schema = ASSUMED_SCHEMA


def connect():
    connection = mysql.connector.connect(**settings)
    cursor = connection.cursor()
    # 鎖定出錯時及早失敗，不等待預設的 50 秒。
    cursor.execute('SET SESSION innodb_lock_wait_timeout = 10')
    cursor.close()
    return connection


def connect_read_committed():
    """模擬預設隔離層級為 READ COMMITTED 的伺服器。"""
    connection = connect()
    cursor = connection.cursor()
    cursor.execute('SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED')
    cursor.close()
    return connection


def query(statement, params=()):
    connection = connect()
    try:
        cursor = connection.cursor(dictionary=True, buffered=True)
        cursor.execute(statement, params)
        rows = cursor.fetchall() if cursor.with_rows else []
        connection.commit()
        return rows
    finally:
        connection.close()


def statements(path):
    lines = [line for line in path.read_text(encoding='utf-8').splitlines()
             if not line.lstrip().startswith('--')]
    return [part.strip() for part in '\n'.join(lines).split(';') if part.strip()]


def run_file(path):
    for statement in statements(path):
        query(statement)


def read_schema(path):
    """只接受單一且不涉及其他資料表、資料庫或檔案的 CREATE TABLE schedule。"""
    text = Path(path).read_text(encoding='utf-8').strip().rstrip(';').strip()
    if not re.match(r'CREATE\s+TABLE\s+`?schedule`?\s*\(', text, re.IGNORECASE):
        raise ValueError('--schema-file 只能包含一個 CREATE TABLE `schedule` (...) 敘述')
    # 先遮蔽字串與識別名稱，避免註解文字或欄位名稱造成誤判。
    code = QUOTED.sub(lambda match: 'name' if match[0][0] == '`' else "''", text)
    found = FORBIDDEN_DDL.search(code)
    if found:
        raise ValueError(f'--schema-file 含有不支援的內容：{found[0].strip()}')
    engine = re.search(r'\bENGINE\s*=?\s*(\w+)', code, re.IGNORECASE)
    if engine and engine[1].lower() not in ('innodb', 'myisam', 'aria'):
        raise ValueError(f'--schema-file 的儲存引擎不支援：{engine[1]}')
    return text


def table_definition():
    text = query('SHOW CREATE TABLE `schedule`')[0]['Create Table']
    return re.sub(r' AUTO_INCREMENT=\d+', '', text)


def insert_legacy(teacher='teacher', stime='10:00', etime='11:00', title='Legacy'):
    """使用舊版程式的 INSERT，不含 teacher_id。"""
    query("""INSERT INTO schedule (date, stime, etime, title, description, teacher)
             VALUES (%s, %s, %s, %s, %s, %s)""", (DATE, stime, etime, title, 'lesson', teacher))


def lessons():
    return query('SELECT * FROM schedule ORDER BY id')


class PausingStore(ScheduleStore):
    """每個執行緒第一次鎖定讀取後互相等待，穩定重現兩筆交易交錯。"""

    def __init__(self, parties, connection_factory=connect):
        super().__init__(connection_factory)
        self.barrier = threading.Barrier(parties)
        self.paused = threading.local()
        self.errors = []

    @contextmanager
    def _cursor(self, *, write=False):
        try:
            with super()._cursor(write=write) as cursor:
                yield _PausingCursor(cursor, self)
        except Error as error:
            self.errors.append(error.errno)
            raise

    def pause(self):
        if not getattr(self.paused, 'done', False):
            self.paused.done = True
            try:
                self.barrier.wait(3)
            except threading.BrokenBarrierError:
                pass  # 另一筆交易正在等鎖，無法到達這裡。


class _PausingCursor:
    def __init__(self, cursor, store):
        self._wrapped, self._store = cursor, store

    def execute(self, statement, params=()):
        self._wrapped.execute(statement, params)
        if 'FOR UPDATE' in statement:
            self._store.pause()

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


def together(*operations):
    """同時執行並回傳結果；資料庫錯誤以例外物件回傳。"""
    start = threading.Barrier(len(operations))

    def run(operation):
        start.wait(10)
        try:
            return operation()
        except Error as error:
            return error

    with ThreadPoolExecutor(len(operations)) as pool:
        return [future.result() for future in [pool.submit(run, item) for item in operations]]


class CheckCase(unittest.TestCase):
    migrated = True

    def setUp(self):
        query('DROP TABLE IF EXISTS `schedule`')
        query(schema)
        if self.migrated:
            run_file(MIGRATION)
        self.store = ScheduleStore(connect)

    def add(self, store=None, *, stime='10:00', etime='11:00', title='Python', owner=OWNER, teacher='teacher'):
        return (store or self.store).add_lesson(DATE, stime, etime, title, 'lesson', owner, teacher)


class MigrationChecks(CheckCase):
    migrated = False

    def test_migration_keeps_data_and_old_code_working(self):
        insert_legacy()
        before = lessons()
        run_file(MIGRATION)
        self.assertEqual(lessons(), [dict(row, teacher_id=None) for row in before])
        column = query("SHOW COLUMNS FROM `schedule` WHERE Field = 'teacher_id'")[0]
        self.assertRegex(column['Type'].lower(), r'^bigint(\(\d+\))? unsigned$')
        self.assertEqual(column['Null'], 'YES')
        index = query("SHOW INDEX FROM `schedule` WHERE Key_name = 'idx_schedule_date_stime'")
        self.assertEqual([row['Column_name'] for row in index], ['date', 'stime'])
        insert_legacy(title='Added by old code')
        self.assertEqual(len(lessons()), 2)

    def test_migration_can_run_twice(self):
        run_file(MIGRATION)
        once = table_definition()
        run_file(MIGRATION)
        self.assertEqual(table_definition(), once)

    def test_rollback_restores_original_table(self):
        original = table_definition()
        insert_legacy()
        before = lessons()
        run_file(MIGRATION)
        run_file(ROLLBACK)
        self.assertEqual(table_definition(), original)
        self.assertEqual(lessons(), before)
        run_file(ROLLBACK)
        self.assertEqual(table_definition(), original)

    def test_table_supports_transactions(self):
        engine = query("""SELECT ENGINE AS engine FROM information_schema.TABLES
                          WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'schedule'""")[0]['engine']
        self.assertEqual(engine, 'InnoDB')


class StoreChecks(CheckCase):
    def test_add_list_edit_and_cancel(self):
        self.assertEqual(self.add(stime='09:00', etime='10:30'), results.OK)
        self.assertEqual(self.add(stime='09:00', etime='10:30'), results.DUPLICATE)
        self.assertEqual(lessons()[0]['teacher_id'], OWNER)
        listed = self.store.list_lessons(DATE)[0]
        self.assertEqual((listed['stime'], listed['etime']), (timedelta(hours=9), timedelta(hours=10, minutes=30)))
        self.assertEqual(self.store.edit_lesson(DATE, '09:00', OTHER, new_title='x')[0], results.NOT_OWNER)
        self.assertEqual(self.store.cancel_lesson(DATE, '09:00', OTHER)[0], results.NOT_OWNER)
        self.assertEqual(self.store.edit_lesson(DATE, '09:00', OWNER, new_stime='14:00', new_etime='15:00')[0], results.OK)
        self.assertEqual(lessons()[0]['stime'], timedelta(hours=14))
        self.assertEqual(self.store.cancel_lesson(DATE, '14:00', OWNER)[0], results.OK)
        self.assertEqual(lessons(), [])

    def test_legacy_lesson_needs_backfill(self):
        insert_legacy()
        self.assertEqual(self.store.cancel_lesson(DATE, '10:00', OWNER)[0], results.OWNER_MISSING)
        query('UPDATE schedule SET teacher_id = %s WHERE teacher_id IS NULL AND teacher = %s', (OWNER, 'teacher'))
        self.assertEqual(self.store.cancel_lesson(DATE, '10:00', OWNER)[0], results.OK)

    def test_choosing_between_lessons_by_id(self):
        self.add()
        self.add(title=' Python')
        self.add(title='中文課 🎓')
        self.check_choosing_one(lessons())

    def test_choosing_between_identical_lessons(self):
        # 新增指令會擋下完全相同的課程，舊資料仍可能存在。
        columns = 'date, stime, etime, title, description, teacher, teacher_id'
        values = (DATE, '10:00', '11:00', 'Python', 'lesson', 'teacher', OWNER)
        insert = f'INSERT INTO schedule ({columns}) VALUES (%s, %s, %s, %s, %s, %s, %s)'
        query(insert, values)  # 第一筆必須成功，之後的重複錯誤才代表結構禁止重複。
        try:
            query(insert, values)
            query(insert, values)
        except Error as error:
            if error.errno != errorcode.ER_DUP_ENTRY:
                raise
            self.skipTest('此資料表結構禁止重複課程')
        self.check_choosing_one(lessons())

    def check_choosing_one(self, before):
        """選中間一筆，確認前後的課程都不受影響。"""
        first, chosen, last = before
        status, choices = self.store.cancel_lesson(DATE, '10:00', OWNER)
        self.assertEqual((status, [row['id'] for row in choices]), (results.AMBIGUOUS, [row['id'] for row in before]))
        self.assertEqual(self.store.cancel_lesson(DATE, '10:00', OTHER, lesson_id=chosen['id'])[0], results.NOT_OWNER)
        self.assertEqual(self.store.edit_lesson(DATE, '10:00', OWNER, lesson_id=chosen['id'],
                                                new_description='changed')[0], results.OK)
        self.assertEqual(lessons(), [first, dict(chosen, description='changed'), last])
        self.assertEqual(self.store.cancel_lesson(DATE, '10:00', OWNER, lesson_id=chosen['id'])[0], results.OK)
        self.assertEqual(lessons(), [first, last])

    def test_lessons_without_end_time_conflict(self):
        insert_legacy(etime=None)
        insert_legacy(stime='12:00', etime=None)
        query('UPDATE schedule SET teacher_id = %s', (OWNER,))
        self.assertEqual(self.store.edit_lesson(DATE, '10:00', OWNER, new_stime='12:00')[0], results.CONFLICT)
        self.assertEqual([row['stime'] for row in lessons()], [timedelta(hours=10), timedelta(hours=12)])


class ConcurrencyChecks(CheckCase):
    def test_deadlocked_adds_are_retried(self):
        store = PausingStore(2)
        outcome = together(lambda: self.add(store, title='A'),
                           lambda: self.add(store, stime='12:00', etime='13:00', title='B', owner=OTHER))
        self.assertEqual(outcome, [results.OK, results.OK])
        self.assertEqual(sorted(row['title'] for row in lessons()), ['A', 'B'])
        # 沒有死結代表這項測試未涵蓋重試，不能視為通過。
        self.assertIn(errorcode.ER_LOCK_DEADLOCK, store.errors)

    def test_repeated_simultaneous_adds(self):
        for number in range(20):
            minute = f'{number:02d}'
            outcome = together(
                lambda: self.add(stime=f'10:{minute}', title='A'),
                lambda: self.add(stime=f'11:{minute}', etime='12:00', title='B', owner=OTHER))
            self.assertEqual(outcome, [results.OK, results.OK], f'第 {number + 1} 輪')
        self.assertEqual(len(lessons()), 40)

    def test_same_lesson_added_twice_at_once(self):
        for factory in (connect, connect_read_committed):
            with self.subTest(connection=factory.__name__):
                query('TRUNCATE TABLE `schedule`')
                store = PausingStore(2, factory)
                outcome = together(lambda: self.add(store), lambda: self.add(store))
                self.assertEqual(sorted(map(str, outcome)), [results.DUPLICATE, results.OK])
                self.assertEqual(len(lessons()), 1)

    def test_same_lesson_cancelled_twice_at_once(self):
        self.add()
        store = PausingStore(2)
        outcome = together(lambda: store.cancel_lesson(DATE, '10:00', OWNER)[0],
                           lambda: store.cancel_lesson(DATE, '10:00', OWNER)[0])
        self.assertEqual(sorted(map(str, outcome)), [results.NOT_FOUND, results.OK])
        self.assertEqual(lessons(), [])


def main():
    global schema
    parser = argparse.ArgumentParser(description='在真實 MariaDB 上驗證課表遷移與鎖定。')
    parser.add_argument('--schema-file', help='正式環境 schedule 的 CREATE TABLE 敘述')
    options = parser.parse_args()
    missing = [name for name in ('TEST_DB_HOST', 'TEST_DB_USER') if not os.getenv(name)]
    if missing:
        print(f"請設定 {'、'.join(missing)}（用法見檔案開頭說明）", file=sys.stderr)
        return 2
    try:
        if options.schema_file:
            schema = read_schema(options.schema_file)
        password = os.getenv('TEST_DB_PASSWORD')
        settings.update(host=os.environ['TEST_DB_HOST'], user=os.environ['TEST_DB_USER'],
                        port=int(os.getenv('TEST_DB_PORT', '3306')), charset='utf8mb4', connection_timeout=10,
                        password=getpass.getpass('測試資料庫密碼：') if password is None else password)
    except (OSError, ValueError) as error:
        print(f'無法開始測試：{error}', file=sys.stderr)
        return 2

    database = DATABASE_PREFIX + secrets.token_hex(6)
    try:
        version = query('SELECT VERSION() AS version')[0]['version']
        if 'mariadb' not in version.lower():
            print(f'這不是 MariaDB：{version}', file=sys.stderr)
            return 2
        query(f'CREATE DATABASE `{database}` CHARACTER SET utf8mb4')
    except Error as error:
        print(f'無法開始測試：{error}', file=sys.stderr)
        return 2

    print(f'MariaDB {version}，暫存資料庫 {database}')
    print('資料表結構：' + ('--schema-file' if options.schema_file else '由程式碼推斷，未必與正式環境相同'))
    settings['database'] = database
    try:
        suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
        passed = unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()
    finally:
        # 只刪除本次建立的資料庫。
        del settings['database']
        try:
            query(f'DROP DATABASE `{database}`')
            print(f'已刪除暫存資料庫 {database}')
        except Error as error:
            passed = False
            print(f'請手動刪除暫存資料庫 {database}：{error}', file=sys.stderr)
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
