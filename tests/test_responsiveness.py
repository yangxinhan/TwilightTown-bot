"""Outage notices and commands answering Discord before slower work."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_tutoring import app, http_error, member

import bot_logging
import config
import events
from features import applications, general, schedule, tag_preference, tutoring


class OutageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.channel = SimpleNamespace(name='alerts', send=AsyncMock())
        for item in (patch.object(app.bot, 'get_channel', return_value=self.channel),
                     # discord.py keeps is_ready() true after a dropped connection.
                     patch.object(app.bot, 'is_ready', return_value=True),
                     patch.object(bot_logging, 'send_log', AsyncMock()),
                     patch.object(bot_logging, 'logger', Mock()),
                     patch.object(events, 'OUTAGE_NOTICE_SECONDS', 0.05, create=True),
                     patch.object(events, '_outage', None, create=True)):
            item.start()
            self.addCleanup(item.stop)

    async def test_lasting_outage_notifies_although_is_ready_stays_true(self):
        await asyncio.wait_for(events.on_disconnect(), 2)
        self.channel.send.assert_awaited_once()
        app.bot.get_channel.assert_called_with(config.DISCONNECTION_NOTIFICATION_CHANNEL_ID)

    async def test_failed_reconnect_attempts_do_not_repeat_the_notice(self):
        await asyncio.gather(*(events.on_disconnect() for _ in range(3)))
        await events.on_disconnect()
        self.channel.send.assert_awaited_once()

    async def test_resume_or_new_session_in_time_prevents_notice(self):
        for name in ('on_resumed', 'on_connect'):
            with self.subTest(event=name):
                waiting = asyncio.create_task(events.on_disconnect())
                await asyncio.sleep(0)
                await getattr(events, name)()
                await waiting
                self.channel.send.assert_not_awaited()

    async def test_next_outage_after_reconnect_notifies_again(self):
        await events.on_disconnect()
        await events.on_resumed()
        await events.on_disconnect()
        self.assertEqual(self.channel.send.await_count, 2)

    async def test_slow_log_send_does_not_hide_a_reconnect(self):
        async def reconnect_while_logging(message, level="INFO"):
            if '已斷線' in message:
                await events.on_resumed()
                await asyncio.sleep(0.1)

        bot_logging.send_log.side_effect = reconnect_while_logging
        await events.on_disconnect()
        self.channel.send.assert_not_awaited()

    async def test_notice_blocked_by_outage_is_sent_after_reconnect(self):
        self.channel.send.side_effect = [http_error(), None]
        waiting = asyncio.create_task(events.on_disconnect())
        await asyncio.sleep(0.1)
        self.channel.send.assert_awaited_once()
        self.assertFalse(waiting.done())
        await events.on_resumed()
        await asyncio.wait_for(waiting, 1)
        self.assertEqual(self.channel.send.await_count, 2)
        self.assertIn('曾經斷線', self.channel.send.call_args.kwargs['embed'].title)

    async def test_failed_late_notice_is_logged_and_nonfatal(self):
        self.channel.send.side_effect = http_error()
        waiting = asyncio.create_task(events.on_disconnect())
        await asyncio.sleep(0.1)
        await events.on_connect()
        await asyncio.wait_for(waiting, 1)
        self.assertEqual(bot_logging.send_log.call_args.args[1], 'ERROR')


class CommandSyncRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_sync_is_retried_until_it_succeeds(self):
        sync = AsyncMock(side_effect=[RuntimeError('startup'), RuntimeError('first'), RuntimeError('second'), []])
        with patch.object(app.bot.tree, 'sync', sync), patch.object(app.bot, 'add_view'), \
                patch.object(events, '_commands_synced', False), \
                patch.object(bot_logging, 'logger', Mock()), \
                patch.object(bot_logging, 'send_log', AsyncMock()) as send_log:
            await events.setup_hook()
            self.assertFalse(events._commands_synced)
            events.retry_command_sync.change_interval(seconds=0.01)
            self.addCleanup(events.retry_command_sync.change_interval, minutes=5)
            await asyncio.wait_for(events.retry_command_sync.start(), 2)
            self.assertTrue(events._commands_synced)
        self.assertEqual(sync.await_count, 4)
        self.assertEqual([call.args[1] for call in send_log.await_args_list], ['ERROR', 'SUCCESS'])

    async def test_ready_starts_retry_only_after_failed_sync(self):
        user = SimpleNamespace(name='bot')
        for synced in (False, True):
            with self.subTest(synced=synced), patch.object(app.bot._connection, 'user', user), \
                    patch.object(app.bot, 'change_presence', AsyncMock()), \
                    patch.object(bot_logging, 'send_log', AsyncMock()), patch.object(bot_logging, 'logger', Mock()), \
                    patch.object(events, '_commands_synced', synced), \
                    patch.object(events, '_startup_announced', True), patch.object(events, '_tag_message_ready', True), \
                    patch.object(tutoring.check_expired_tutoring_requests, 'is_running', return_value=True), \
                    patch.object(tutoring.delete_archived_tutoring_channels, 'is_running', return_value=True), \
                    patch.object(schedule.send_daily_schedule, 'is_running', return_value=True), \
                    patch.object(events.retry_command_sync, 'start') as start:
                await events.on_ready()
                self.assertEqual(start.called, not synced)


class PrivacyAndIdentityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.channel = SimpleNamespace(send=AsyncMock())
        self.interaction = SimpleNamespace(
            user=member(30), response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))
        for item in (patch.object(app.bot, 'get_channel', return_value=self.channel),
                     patch.object(config, 'ADMIN_CHANNEL_ID', 1),
                     patch.object(applications, 'get_user_display_name', AsyncMock(return_value='typed-person')),
                     patch.object(bot_logging, 'send_log', AsyncMock())):
            item.start()
            self.addCleanup(item.stop)

    def logged(self):
        return ' '.join(str(call) for call in bot_logging.send_log.await_args_list)

    async def test_report_logs_reveal_neither_reporter_nor_target(self):
        await applications.official_application.callback(self.interaction)
        await applications.dispatch_anonymous_report(self.interaction, 'typed-person', 'reason')
        self.assertEqual(bot_logging.send_log.await_count, 2)
        for private in ('user-30', 'ID: 30', 'typed-person'):
            self.assertNotIn(private, self.logged())
        self.assertNotIn('30', str(self.channel.send.call_args.kwargs['embed'].to_dict()['fields']))

    async def test_identity_and_permission_requests_show_real_submitter(self):
        for app_type in ('identity_change', 'permission_change'):
            for typed, mismatch in (('30', False), ('99', True)):
                with self.subTest(app_type=app_type, typed=typed):
                    await applications.dispatch_official_application(
                        self.interaction, dict(type=app_type, discord_id=typed, reason='reason'))
                    fields = {f.name: f.value for f in self.channel.send.call_args.kwargs['embed'].fields}
                    self.assertIn('<@30>', fields['實際送出者'])
                    self.assertEqual('不同' in fields['實際送出者'], mismatch)

    async def test_optional_identity_forms_stay_anonymous(self):
        for app_type in ('tech_issue', 'volunteer_contact'):
            await applications.dispatch_official_application(
                self.interaction, dict(type=app_type, discord_id='匿名', is_anonymous=True, issue='i', content='c'))
            fields = self.channel.send.call_args.kwargs['embed'].to_dict()['fields']
            self.assertNotIn('<@30>', str(fields))
            self.assertNotIn('實際送出者', self.logged())

    async def test_nickname_cannot_mention_everyone(self):
        self.assertFalse(app.bot.allowed_mentions.everyone)
        self.assertFalse(app.bot.allowed_mentions.roles)
        self.assertTrue(app.bot.allowed_mentions.users)
        user = member(30)
        with patch.object(tag_preference, 'can_tag_user', return_value=False):
            for name in ('everyone!', 'here', '<@123456789012345678>'):
                user.display_name = name
                text = await tutoring.tutoring_mention(user)
                self.assertNotRegex(text, r'@(everyone|here|\d{17,20})')


class AnswerFirstTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.order = []

        def record(name):
            return AsyncMock(side_effect=lambda *args, **kwargs: self.order.append(name))

        user = member(30)
        user.guild_permissions = SimpleNamespace(administrator=True)
        self.interaction = SimpleNamespace(
            user=user, guild=Mock(),
            response=SimpleNamespace(defer=record('answer'), send_message=record('answer')),
            followup=SimpleNamespace(send=record('followup')))
        self.channel = SimpleNamespace(name='tags', mention='#tags', send=record('publish'))
        for item in (patch.object(bot_logging, 'send_log', record('log')),
                     patch.object(bot_logging, 'logger', Mock()),
                     patch.object(app.bot, 'get_channel', return_value=self.channel)):
            item.start()
            self.addCleanup(item.stop)

    async def test_commands_answer_before_logging(self):
        for command in (applications.official_application, general.rules, tag_preference.setup_tag_preference):
            with self.subTest(command=command.name):
                self.order.clear()
                await command.callback(self.interaction)
                self.assertEqual(self.order[0], 'answer')
                self.assertEqual(self.order.count('answer'), 1)
                self.assertIn('log', self.order)

    async def test_tag_setup_missing_channel_answers_once(self):
        app.bot.get_channel.return_value = None
        await tag_preference.setup_tag_preference.callback(self.interaction)
        self.assertEqual(self.order.count('answer'), 1)
        self.assertIn('找不到', self.interaction.followup.send.call_args.args[0])

    async def test_failed_confirmation_is_not_reported_as_failed_setup(self):
        self.interaction.followup.send.side_effect = http_error()
        await tag_preference.setup_tag_preference.callback(self.interaction)
        self.interaction.followup.send.assert_awaited_once()
        self.channel.send.assert_awaited_once()
        self.assertEqual(bot_logging.send_log.call_args.args[1], 'SUCCESS')


if __name__ == '__main__':
    unittest.main()
