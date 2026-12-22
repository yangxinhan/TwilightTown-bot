"""Offline schedule, pool and startup tests. SQLite stands in for MariaDB."""

import asyncio
import io
import os
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from mysql.connector import Error

from test_tutoring import app, http_error, member

import bot_logging
import database
import events
import mariadb_check
from features import schedule, tutoring
from schedule_store import ScheduleStore


class SqliteCursor:
    def __init__(self, database):
        self.database = database
        self.cursor = database.raw.cursor()

    def execute(self, query, params=()):
        if self.database.fail_on and query.lstrip().startswith(self.database.fail_on):
            raise Error('private DB details')
        self.database.statements.append(query)
        if query.startswith('SET TRANSACTION'):
            return  # MariaDB only.
        # SQLite spells the NULL-safe comparison differently.
        self.cursor.execute(query.replace('%s', '?').replace('<=>', 'IS').replace('FOR UPDATE', ''), params)

    def fetchone(self):
        row = self.cursor.fetchone()
        return None if row is None else dict(row)

    def fetchall(self):
        return [dict(row) for row in self.cursor.fetchall()]

    @property
    def rowcount(self):
        return self.cursor.rowcount

    def close(self):
        self.cursor.close()


class SqliteDatabase:
    """One shared in-memory database posing as a pooled connection."""

    def __init__(self):
        self.raw = sqlite3.connect(':memory:', check_same_thread=False)
        self.raw.row_factory = sqlite3.Row
        self.raw.execute(
            """CREATE TABLE schedule (id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT,
               stime TEXT, etime TEXT, title TEXT, description TEXT, teacher TEXT,
               teacher_id INTEGER)"""
        )
        self.raw.commit()
        self.fail_on = None
        self.commit_errors = []
        self.commits = self.rollbacks = self.closes = 0
        self.threads = []
        self.statements = []

    def cursor(self, **kwargs):
        self.threads.append(threading.get_ident())
        return SqliteCursor(self)

    def commit(self):
        if self.commit_errors:
            raise self.commit_errors.pop(0)
        self.commits += 1
        self.raw.commit()

    def rollback(self):
        self.rollbacks += 1
        self.raw.rollback()

    def close(self):
        self.closes += 1

    def insert(self, teacher='user-30', teacher_id=30, date='2026-11-25', stime='10:00',
               etime='11:00', title='Python'):
        self.raw.execute(
            'INSERT INTO schedule (date, stime, etime, title, description, teacher, teacher_id)'
            ' VALUES (?, ?, ?, ?, ?, ?, ?)',
            (date, stime, etime, title, 'lesson', teacher, teacher_id),
        )
        self.raw.commit()

    def rows(self):
        return [dict(row) for row in self.raw.execute('SELECT * FROM schedule ORDER BY id')]


class ScheduleCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.database = SqliteDatabase()
        self.addCleanup(self.database.raw.close)
        for item in (patch.object(schedule, 'schedule_store', ScheduleStore(lambda: self.database)),
                     patch.object(bot_logging, 'send_log', AsyncMock()), patch.object(bot_logging, 'logger', Mock())):
            item.start()
            self.addCleanup(item.stop)

    def interaction(self, user_id=30, name=None):
        user = member(user_id)
        if name:
            user.display_name = name
        return SimpleNamespace(
            user=user, guild=Mock(),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )

    def reply(self, interaction):
        return interaction.followup.send.call_args.args[0]

    async def add(self, interaction):
        await schedule.add_class.callback(interaction, '2026-11-25', '10:00', '11:00', 'Python', 'lesson')

    async def edit(self, interaction, **changes):
        await schedule.edit_class.callback(interaction, '2026-11-25', '10:00', **changes)

    async def cancel(self, interaction, **choice):
        await schedule.cancel_class.callback(interaction, '2026-11-25', '10:00', **choice)

    async def test_add_records_owner_id_and_rejects_exact_duplicate(self):
        first, second = self.interaction(), self.interaction(name='renamed')
        await self.add(first)
        await self.add(second)
        self.assertEqual([(r['teacher'], r['teacher_id']) for r in self.database.rows()], [('user-30', 30)])
        self.assertIn('已成功新增', self.reply(first))
        self.assertIn('已存在', self.reply(second))

    async def test_legacy_row_still_counts_as_duplicate(self):
        self.database.insert(teacher_id=None)
        interaction = self.interaction()
        await self.add(interaction)
        self.assertIn('已存在', self.reply(interaction))
        self.assertEqual(len(self.database.rows()), 1)

    async def test_matching_nickname_with_different_id_is_refused(self):
        self.database.insert()
        before = self.database.rows()
        for action, message in ((self.edit, '只能修改自己'), (self.cancel, '只能取消自己')):
            interaction = self.interaction(31, name='user-30')
            await action(interaction)
            self.assertIn(message, self.reply(interaction))
        self.assertEqual(self.database.rows(), before)

    async def test_legacy_null_owner_is_refused(self):
        self.database.insert(teacher_id=None)
        before = self.database.rows()
        for action in (self.edit, self.cancel):
            interaction = self.interaction()
            await action(interaction)
            self.assertIn('管理員', self.reply(interaction))
        self.assertEqual(self.database.rows(), before)

    async def test_missing_lesson_is_reported(self):
        for action in (self.edit, self.cancel):
            interaction = self.interaction()
            await action(interaction)
            self.assertIn('沒有找到課程', self.reply(interaction))

    async def test_owner_can_edit_and_cancel_after_nickname_change(self):
        self.database.insert()
        interaction = self.interaction(name='new-name')
        await self.edit(interaction, new_title='Rust')
        self.assertIn('已成功修改', self.reply(interaction))
        self.assertEqual(self.database.rows()[0]['title'], 'Rust')
        self.assertEqual(self.database.rows()[0]['teacher'], 'user-30')
        await self.cancel(self.interaction(name='new-name'))
        self.assertEqual(self.database.rows(), [])

    async def test_edit_conflict_is_exact_match_only(self):
        self.database.insert()
        self.database.insert(stime='12:00', etime='13:00')
        interaction = self.interaction()
        await self.edit(interaction, new_stime='12:00', new_etime='13:00')
        self.assertIn('衝突', self.reply(interaction))
        self.assertEqual(self.database.rows()[0]['stime'], '10:00')
        overlapping = self.interaction()
        await self.edit(overlapping, new_stime='12:00', new_etime='13:30')
        self.assertIn('已成功修改', self.reply(overlapping))

    async def test_lesson_id_picks_own_lesson_in_shared_slot(self):
        self.database.insert(teacher='other', teacher_id=31)
        self.database.insert(teacher='legacy', teacher_id=None, title='Old')
        self.database.insert()
        interaction = self.interaction()
        await self.cancel(interaction, lesson_id=3)
        self.assertIn('Python', self.reply(interaction))
        self.assertEqual([r['id'] for r in self.database.rows()], [1, 2])

    async def test_several_lessons_need_an_id_and_only_one_changes(self):
        # Rows that used to be merged or could not be told apart.
        for other in (dict(title='Rust'), dict(title=' Python'), dict(etime='12:00'), dict(etime=None), dict()):
            with self.subTest(other=other):
                self.database.raw.execute('UPDATE schedule SET teacher_id = 99')
                self.database.insert(**other)
                self.database.insert()
                self.database.raw.execute("UPDATE schedule SET description = 'second\nline' WHERE id ="
                                          " (SELECT MAX(id) FROM schedule)")
                self.database.raw.commit()
                before = self.database.rows()
                first, second = before[-2:]
                for action in (self.edit, self.cancel):
                    interaction = self.interaction()
                    await action(interaction)
                    for text in ('多堂', 'lesson_id', f"`{first['id']}`", f"`{second['id']}`", 'second line'):
                        self.assertIn(text, self.reply(interaction))
                self.assertEqual(self.database.rows(), before)
                edited = self.interaction()
                await self.edit(edited, lesson_id=second['id'], new_description='changed')
                self.assertIn('已成功修改', self.reply(edited))
                self.assertEqual(self.database.rows(), [*before[:-1], dict(second, description='changed')])
                await self.cancel(self.interaction(), lesson_id=second['id'])
                self.assertEqual(self.database.rows(), before[:-1])

    async def test_lesson_id_cannot_reach_other_lessons(self):
        self.database.insert()
        self.database.insert(teacher='other', teacher_id=31)
        self.database.insert(teacher='legacy', teacher_id=None)
        self.database.insert(stime='12:00')
        before = self.database.rows()
        for lesson_id, answer in ((2, '只能'), (3, '管理員'), (4, '沒有找到課程'), (99, '沒有找到課程'), (0, '沒有找到課程')):
            for action in (self.edit, self.cancel):
                with self.subTest(lesson_id=lesson_id, action=action.__name__):
                    interaction = self.interaction()
                    await action(interaction, lesson_id=lesson_id)
                    self.assertIn(answer, self.reply(interaction))
        self.assertEqual(self.database.rows(), before)

    async def test_long_choice_list_shows_every_id(self):
        for _ in range(30):
            self.database.insert(title='T' * 200)
        self.database.raw.execute('UPDATE schedule SET description = ?', ('D' * 200,))
        self.database.raw.commit()
        for action in (self.edit, self.cancel):
            interaction = self.interaction()
            await action(interaction)
            replies = [call.args[0] for call in interaction.followup.send.await_args_list]
            self.assertTrue(all(len(reply) <= 2000 for reply in replies))
            self.assertEqual(re.findall(r'編號 `(\d+)`', '\n'.join(replies)), [str(r['id']) for r in self.database.rows()])
            self.assertTrue(all(call.kwargs['ephemeral'] for call in interaction.followup.send.await_args_list))
        self.assertEqual(len(self.database.rows()), 30)

    async def test_only_the_middle_of_identical_lessons_changes(self):
        for _ in range(3):
            self.database.insert()
        first, middle, last = self.database.rows()
        await self.edit(self.interaction(), lesson_id=middle['id'], new_description='changed')
        self.assertEqual(self.database.rows(), [first, dict(middle, description='changed'), last])
        await self.cancel(self.interaction(), lesson_id=middle['id'])
        self.assertEqual(self.database.rows(), [first, last])

    async def test_choices_describe_unusual_old_rows(self):
        self.database.insert(teacher_id=None, title=None)
        self.database.insert(etime='11:00:15')
        self.database.insert(etime='11:00:45')
        for action in (self.edit, self.cancel):
            interaction = self.interaction()
            await action(interaction)
            for text in ('無標題', '結束時間 11:00，', '11:00:15', '11:00:45'):
                self.assertIn(text, self.reply(interaction))

    async def test_legacy_lesson_in_same_slot_requires_a_choice(self):
        self.database.insert(teacher_id=None, title='Old')
        self.database.insert()
        before = self.database.rows()
        for action in (self.edit, self.cancel):
            interaction = self.interaction()
            await action(interaction)
            for text in ('多堂', 'Old', 'Python'):
                self.assertIn(text, self.reply(interaction))
        self.assertEqual(self.database.rows(), before)

    async def test_deadlock_is_retried_and_other_errors_are_not(self):
        for errno, attempts, saved in ((1213, 2, True), (1205, 1, False)):
            with self.subTest(errno=errno):
                self.database.raw.execute('DELETE FROM schedule')
                self.database.raw.commit()
                self.database.closes = 0
                self.database.commit_errors = [Error('failed', errno=errno)]
                interaction = self.interaction()
                await self.add(interaction)
                self.assertEqual(self.database.closes, attempts)
                self.assertEqual(len(self.database.rows()), int(saved))
                self.assertIn('已成功新增' if saved else '稍後重試', self.reply(interaction))

    async def test_repeated_deadlock_gives_up(self):
        self.database.commit_errors = [Error('failed', errno=1213) for _ in range(5)]
        interaction = self.interaction()
        await self.add(interaction)
        self.assertEqual(self.database.closes, 3)
        self.assertIn('稍後重試', self.reply(interaction))
        self.assertEqual(self.database.rows(), [])

    async def test_lesson_without_end_time_can_be_cancelled(self):
        self.database.insert(etime=None)
        await self.cancel(self.interaction())
        self.assertEqual(self.database.rows(), [])

    async def test_lessons_without_end_time_conflict_when_moved_together(self):
        self.database.insert(etime=None)
        self.database.insert(stime='12:00', etime=None)
        interaction = self.interaction()
        await self.edit(interaction, new_stime='12:00')
        self.assertIn('衝突', self.reply(interaction))
        self.assertEqual([r['stime'] for r in self.database.rows()], ['10:00', '12:00'])

    async def test_writes_do_not_depend_on_server_isolation_level(self):
        for action in (self.add, self.edit, self.cancel):
            self.database.statements.clear()
            await action(self.interaction())
            self.assertEqual(self.database.statements[0], 'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')

    async def test_write_failure_rolls_back_with_generic_reply(self):
        self.database.insert()
        before = self.database.rows()
        for statement, action in (('INSERT', self.add), ('UPDATE', self.edit), ('DELETE', self.cancel)):
            with self.subTest(statement=statement):
                if statement == 'INSERT':
                    self.database.raw.execute('UPDATE schedule SET title = "Other"')
                    self.database.raw.commit()
                    before = self.database.rows()
                self.database.fail_on = statement
                self.database.commits = self.database.rollbacks = self.database.closes = 0
                interaction = self.interaction()
                await action(interaction)
                self.assertEqual((self.database.commits, self.database.rollbacks, self.database.closes), (0, 1, 1))
                self.assertIn('稍後重試', self.reply(interaction))
                self.assertNotIn('private DB details', self.reply(interaction))
                self.assertEqual(self.database.rows(), before)

    async def test_connection_failure_keeps_its_own_message(self):
        with patch.object(schedule, 'schedule_store', ScheduleStore(lambda: None)):
            for action in (self.add, self.edit, self.cancel):
                interaction = self.interaction()
                await action(interaction)
                self.assertIn('無法連接資料庫', self.reply(interaction))

    async def test_writes_defer_before_db_work_off_the_event_loop(self):
        self.database.insert()
        loop_thread = threading.get_ident()
        for action in (self.add, self.edit, self.cancel):
            with self.subTest(action=action.__name__):
                interaction = self.interaction()
                deferred = []
                interaction.response.defer.side_effect = lambda **kwargs: deferred.append(True)

                def connect():
                    self.assertTrue(deferred)
                    return self.database

                async def reply(*args, **kwargs):
                    self.assertEqual(self.database.closes, 1)

                interaction.followup.send.side_effect = reply
                self.database.closes = 0
                self.database.threads.clear()
                with patch.object(schedule, 'schedule_store', ScheduleStore(connect)):
                    await action(interaction)
                interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
                interaction.followup.send.assert_awaited_once()
                interaction.response.send_message.assert_not_awaited()
                self.assertTrue(self.database.threads)
                self.assertNotIn(loop_thread, self.database.threads)

    async def test_listings_run_off_loop_and_release_before_sending(self):
        self.database.insert(date='2026-11-25')
        loop_thread = threading.get_ident()

        async def send(*args, **kwargs):
            self.assertEqual(self.database.closes, 1)

        interaction = self.interaction()
        interaction.followup.send.side_effect = send
        await schedule.view_schedule.callback(interaction, '2026-11-25')
        self.assertEqual(interaction.followup.send.call_args.kwargs['embed'].fields[0].name,
                         '⏰ 10:00~11:00 Python')
        self.assertNotIn(loop_thread, self.database.threads)

        self.database.closes = 0
        interaction = self.interaction()
        interaction.followup.send.side_effect = send
        await schedule.today_schedule.callback(interaction)
        self.assertEqual(interaction.followup.send.call_args.kwargs['embed'].description,
                         '今天沒有安排任何課程喔！')

        self.database.closes = 0
        channel = SimpleNamespace(send=AsyncMock(side_effect=send))
        with patch.object(app.bot, 'get_channel', return_value=channel):
            await schedule.send_daily_schedule.coro()
        channel.send.assert_awaited_once()
        self.assertNotIn(loop_thread, self.database.threads)

    async def test_long_day_is_split_into_valid_embeds(self):
        for index in range(30):
            self.database.insert(title=f'lesson-{index}')
        interaction = self.interaction()
        await schedule.view_schedule.callback(interaction, '2026-11-25')
        embeds = [call.kwargs['embed'] for call in interaction.followup.send.call_args_list]
        self.assertEqual([len(embed.fields) for embed in embeds], [25, 5])
        self.assertEqual(sum(len(embed.fields) for embed in embeds), 30)


class LessonEmbedTests(unittest.TestCase):
    def lesson(self, **values):
        return {'stime': timedelta(hours=9), 'etime': timedelta(hours=10, minutes=30),
                'title': 'Python', 'description': 'lesson', 'teacher': 'teacher', **values}

    def build(self, rows):
        return schedule.build_lesson_embeds(rows, title='課表', color=discord.Color.blue(), empty_text='無')

    def test_timedelta_times_drop_seconds(self):
        field = self.build([self.lesson()])[0].fields[0]
        self.assertEqual(field.name, '⏰ 9:00~10:30 Python')
        self.assertEqual(field.value, '**知識分享者:** teacher\n**內容:** lesson')

    def test_long_values_stay_within_discord_limits(self):
        embeds = self.build([self.lesson(title='t' * 3000, description='d' * 3000) for _ in range(12)])
        self.assertEqual(sum(len(embed.fields) for embed in embeds), 12)
        for embed in embeds:
            self.assertLessEqual(len(embed), 5900)
            self.assertLessEqual(len(embed.fields), 25)
            for field in embed.fields:
                self.assertLessEqual(len(field.name), 256)
                self.assertLessEqual(len(field.value), 1024)

    def test_empty_day_has_description(self):
        self.assertEqual([embed.description for embed in self.build([])], ['無'])


class MariadbCheckTests(unittest.TestCase):
    """Safeguards of the script that runs against a real server."""

    def read(self, text):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'schema.sql'
            path.write_text(text, encoding='utf-8')
            return mariadb_check.read_schema(path)

    def test_schema_file_accepts_show_create_table_output(self):
        for text in (mariadb_check.ASSUMED_SCHEMA,
                     "CREATE TABLE `schedule` (\n  `id` int(11) NOT NULL AUTO_INCREMENT,\n"
                     "  `fee` decimal(5,2) DEFAULT 0.50 COMMENT 'see a.b; it\'\'s -- fine',\n"
                     "  `references` text DEFAULT NULL,\n  PRIMARY KEY (`id`)\n"
                     ") ENGINE=InnoDB AUTO_INCREMENT=5 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;\n"):
            with self.subTest(text=text):
                self.assertEqual(self.read(text), text.strip().rstrip(';'))

    def test_schema_file_cannot_reach_other_objects(self):
        table = 'CREATE TABLE `schedule` (`id` INT)'
        for text in (f'{table}; DROP DATABASE x', 'CREATE TABLE other (id INT)', 'CREATE TABLE `x`.`schedule` (id INT)',
                     f'{table} AS SELECT * FROM t', f'{table} SELECT 1', 'CREATE TABLE schedule (LIKE t)',
                     'CREATE TABLE schedule (id INT, FOREIGN KEY (id) REFERENCES t (id))',
                     'CREATE TABLE schedule (id INT DEFAULT NEXTVAL(`x`.`seq`))',
                     f'{table} ENGINE=MERGE UNION=(t) INSERT_METHOD=LAST', f"{table} ENGINE=CONNECT",
                     f"{table} DATA DIRECTORY='/tmp'", f"{table} ENGINE=FEDERATED CONNECTION='mysql://h/x/t'",
                     f'{table} /*!50100 AS SELECT 1 */', f'{table} -- note'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.read(text)

    def test_only_a_repeated_lesson_skips_the_duplicate_check(self):
        for failing, expected in ((1, Error), (2, unittest.SkipTest)):
            inserts = []

            def query(statement, params=()):
                inserts.append(statement)
                if len(inserts) == failing:
                    raise Error('duplicate', errno=1062)

            check = mariadb_check.StoreChecks('test_choosing_between_identical_lessons')
            with self.subTest(failing=failing), patch.object(mariadb_check, 'query', query):
                # Not assertRaises: an unexpected SkipTest would skip this test too.
                try:
                    check.test_choosing_between_identical_lessons()
                except (Error, unittest.SkipTest) as error:
                    self.assertIs(type(error), expected)
                else:
                    self.fail('no error')

    def run_main(self, *, cleanup_error=None, passed=True):
        def query(statement, params=()):
            if statement.startswith('SELECT VERSION'):
                return [{'version': '11.4-MariaDB'}]
            if statement.startswith('DROP DATABASE') and cleanup_error:
                raise cleanup_error
            return []

        with patch.object(sys, 'argv', ['mariadb_check.py']), patch.object(mariadb_check, 'settings', {}), \
                patch.dict(os.environ, TEST_DB_HOST='db.invalid', TEST_DB_USER='u', TEST_DB_PASSWORD=''), \
                patch.object(mariadb_check, 'query', query), \
                patch.object(mariadb_check.unittest, 'TextTestRunner') as runner, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            runner.return_value.run.return_value.wasSuccessful.return_value = passed
            return mariadb_check.main()

    def test_exit_code_reports_failed_checks_and_failed_cleanup(self):
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.run_main(passed=False), 1)
        self.assertEqual(self.run_main(cleanup_error=Error('denied')), 1)


class PoolRetryTests(unittest.TestCase):
    def setUp(self):
        self.clock = [1000.0]
        self.pool_class = Mock()
        for item in (patch.object(database, 'db_pool', None), patch.object(database, '_pool_requested', False),
                     patch.object(database, '_pool_failed_at', None), patch.object(bot_logging, 'logger', Mock()),
                     patch.object(database.pooling, 'MySQLConnectionPool', self.pool_class),
                     patch.object(database.time, 'monotonic', side_effect=lambda: self.clock[0])):
            item.start()
            self.addCleanup(item.stop)

    def test_no_pool_without_initialisation(self):
        self.assertIsNone(database.get_db_connection())
        self.pool_class.assert_not_called()

    def test_failed_pool_is_retried_after_cooldown(self):
        pool = Mock()
        self.pool_class.side_effect = [Error('down'), Error('down'), pool]
        database.initialize_database()
        self.assertIsNone(database.get_db_connection())
        self.assertEqual(self.pool_class.call_count, 1)
        self.clock[0] += database.DB_POOL_RETRY_SECONDS
        self.assertIsNone(database.get_db_connection())
        self.assertIsNone(database.get_db_connection())
        self.assertEqual(self.pool_class.call_count, 2)
        self.clock[0] += database.DB_POOL_RETRY_SECONDS
        self.assertIs(database.get_db_connection(), pool.get_connection.return_value)
        database.get_db_connection()
        self.assertEqual(self.pool_class.call_count, 3)

    def test_concurrent_callers_create_one_pool(self):
        self.pool_class.side_effect = Error('down')
        database.initialize_database()
        self.clock[0] += database.DB_POOL_RETRY_SECONDS
        entered, release = threading.Event(), threading.Event()

        def slow_pool(**kwargs):
            entered.set()
            release.wait(5)
            return Mock()

        self.pool_class.reset_mock(side_effect=True)
        self.pool_class.side_effect = slow_pool
        first = threading.Thread(target=database.get_db_connection)
        first.start()
        try:
            self.assertTrue(entered.wait(5))
            # A second caller neither blocks on the attempt nor starts another.
            self.assertIsNone(database.get_db_connection())
        finally:
            release.set()
            first.join(5)
        self.pool_class.assert_called_once()


class StartupOnceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = SimpleNamespace(name='bot')
        self.sync = AsyncMock(return_value=[])
        self.channel = SimpleNamespace(name='tags', history=self.history, send=AsyncMock())
        self.get_channel = Mock(return_value=self.channel)
        for item in (patch.object(app.bot._connection, 'user', self.user),
                     patch.object(app.bot, 'change_presence', AsyncMock()),
                     patch.object(app.bot, 'get_channel', self.get_channel),
                     patch.object(app.bot, 'add_view'),
                     patch.object(app.bot.tree, 'sync', self.sync),
                     patch.object(bot_logging, 'send_log', AsyncMock()), patch.object(bot_logging, 'logger', Mock()),
                     patch.object(events, '_tag_message_ready', False),
                     patch.object(events, '_startup_announced', False),
                     patch.object(events, '_commands_synced', True),
                     patch.object(tutoring.check_expired_tutoring_requests, 'is_running', return_value=True),
                     patch.object(tutoring.delete_archived_tutoring_channels, 'is_running', return_value=True),
                     patch.object(schedule.send_daily_schedule, 'is_running', return_value=True)):
            item.start()
            self.addCleanup(item.stop)

    async def history(self, **kwargs):
        for message in ():
            yield message

    async def test_slow_sync_blocks_neither_startup_nor_ready(self):
        release = asyncio.Event()

        async def rate_limited():
            await release.wait()
            return []

        self.sync.side_effect = rate_limited
        with patch.object(events, '_commands_synced', False):
            await asyncio.wait_for(app.bot.setup_hook(), 1)
            await asyncio.wait_for(events.on_ready(), 1)
            await asyncio.sleep(0)
            await asyncio.wait_for(events.on_ready(), 1)
            self.channel.send.assert_awaited_once()
            self.sync.assert_awaited_once()
            release.set()
            await asyncio.wait_for(events.sync_commands.get_task(), 1)
            await events.on_ready()
        self.sync.assert_awaited_once()

    async def test_slow_startup_log_does_not_delay_sync(self):
        release = asyncio.Event()

        async def slow_log(*args):
            await release.wait()

        bot_logging.send_log.side_effect = slow_log
        with patch.object(events, '_commands_synced', False):
            ready = asyncio.create_task(events.on_ready())
            await asyncio.sleep(0.05)
            self.sync.assert_awaited_once()
            release.set()
            await asyncio.wait_for(ready, 1)
            await asyncio.wait_for(events.sync_commands.get_task(), 1)

    async def test_tag_message_is_checked_once(self):
        await events.on_ready()
        await events.on_ready()
        self.channel.send.assert_awaited_once()

    async def test_concurrent_ready_events_send_one_tag_message(self):
        async def send(**kwargs):
            await asyncio.sleep(0)

        self.channel.send.side_effect = send
        await asyncio.gather(events.on_ready(), events.on_ready())
        self.channel.send.assert_awaited_once()

    async def test_failed_tag_check_is_retried_on_next_ready(self):
        self.channel.send.side_effect = [http_error(), None]
        await events.on_ready()
        await events.on_ready()
        await events.on_ready()
        self.assertEqual(self.channel.send.await_count, 2)

    async def test_missing_tag_channel_is_retried(self):
        self.get_channel.return_value = None
        await events.on_ready()
        self.get_channel.return_value = self.channel
        await events.on_ready()
        self.channel.send.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
