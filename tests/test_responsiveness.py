"""Outage notices and commands answering Discord before slower work."""

import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import discord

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

    async def test_slow_log_send_neither_hides_nor_delays_the_notice(self):
        release = asyncio.Event()

        async def slow_log(*args):
            await release.wait()

        bot_logging.send_log.side_effect = slow_log
        waiting = asyncio.create_task(events.on_disconnect())
        await asyncio.sleep(0.1)
        self.channel.send.assert_awaited_once()
        await events.on_resumed()
        release.set()
        await asyncio.wait_for(waiting, 1)
        self.channel.send.assert_awaited_once()

    async def test_disconnect_log_is_not_abandoned(self):
        finished = []

        async def slow_log(message, level='INFO'):
            if level == 'WARNING':
                await asyncio.sleep(0.15)
                finished.append(message)

        bot_logging.send_log.side_effect = slow_log
        await asyncio.wait_for(events.on_disconnect(), 1)
        self.channel.send.assert_awaited_once()
        self.assertEqual(len(finished), 1)

    async def test_late_notice_shows_when_the_connection_returned(self):
        async def slow_failure_log(message, level='INFO'):
            if '無法發送斷線訊息' in message:
                await events.on_resumed()
                self.resumed_at = datetime.now(timezone.utc)
                await asyncio.sleep(1.1)

        bot_logging.send_log.side_effect = slow_failure_log
        self.channel.send.side_effect = [http_error(), None]
        await asyncio.wait_for(events.on_disconnect(), 3)
        shown = self.channel.send.call_args.kwargs['embed'].timestamp
        self.assertLess(abs((shown - self.resumed_at).total_seconds()), 0.5)

    async def test_missing_notice_channel_is_logged(self):
        app.bot.get_channel.return_value = None
        await asyncio.wait_for(events.on_disconnect(), 1)
        self.assertEqual(bot_logging.send_log.call_args.args[1], 'ERROR')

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
        sync = AsyncMock(side_effect=[RuntimeError('first'), RuntimeError('second'), []])
        with patch.object(app.bot.tree, 'sync', sync), \
                patch.object(events, '_commands_synced', False), \
                patch.object(bot_logging, 'logger', Mock()), \
                patch.object(bot_logging, 'send_log', AsyncMock()) as send_log:
            events.sync_commands.change_interval(seconds=0.01)
            self.addCleanup(events.sync_commands.change_interval, minutes=5)
            await asyncio.wait_for(events.sync_commands.start(), 2)
            self.assertTrue(events._commands_synced)
        self.assertEqual(sync.await_count, 3)
        self.assertEqual([call.args[1] for call in send_log.await_args_list], ['ERROR', 'SUCCESS'])

    async def test_ready_starts_sync_only_until_it_succeeded(self):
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
                    patch.object(events.sync_commands, 'start') as start:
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

    async def test_undelivered_report_is_not_confirmed(self):
        attachment = SimpleNamespace(filename='a.png', to_file=AsyncMock(side_effect=http_error()))
        for case in ('attachment', 'no channel', 'delivered'):
            with self.subTest(case=case):
                dm = SimpleNamespace(send=AsyncMock())
                self.interaction.user.create_dm = AsyncMock(return_value=dm)
                self.channel.send.reset_mock()
                app.bot.get_channel.return_value = None if case == 'no channel' else self.channel
                attachment.to_file.side_effect = http_error() if case == 'attachment' else None
                modal = applications.AttachmentUploadModal(dict(target_user='target', reason='reason'))
                message = SimpleNamespace(attachments=[attachment])
                with patch.object(app.bot, 'wait_for', AsyncMock(return_value=message)):
                    await modal.on_submit(self.interaction)
                delivered = case == 'delivered'
                self.assertEqual(self.channel.send.await_count, int(delivered))
                self.assertEqual('檢舉已送出' in dm.send.call_args.args[0], delivered)
                self.assertEqual('未送出' in dm.send.call_args.args[0], not delivered)

    async def test_report_refused_by_admin_channel_is_answered(self):
        self.channel.send.side_effect = http_error()
        delivered = await applications.dispatch_anonymous_report(self.interaction, 'typed-person', 'reason')
        self.assertIs(delivered, False)
        self.assertIn('未送出', self.interaction.followup.send.call_args.args[0])
        self.assertEqual(bot_logging.send_log.call_args.args[1], 'ERROR')
        self.assertNotIn('typed-person', self.logged())
        self.assertNotIn('user-30', self.logged())

    async def test_delivered_report_stays_delivered_when_reply_fails(self):
        self.interaction.followup.send.side_effect = http_error()
        self.assertIs(await applications.dispatch_anonymous_report(self.interaction, 'typed-person', 'reason'), True)
        self.channel.send.assert_awaited_once()

    async def test_identity_and_permission_requests_show_real_submitter(self):
        for app_type in ('identity_change', 'permission_change'):
            for typed, mismatch in (('30', False), ('99', True)):
                with self.subTest(app_type=app_type, typed=typed):
                    await applications.dispatch_official_application(
                        self.interaction, dict(type=app_type, discord_id=typed, reason='reason'))
                    fields = {f.name: f.value for f in self.channel.send.call_args.kwargs['embed'].fields}
                    self.assertIn('<@30>', fields['實際送出者'])
                    self.assertEqual('不同' in fields['實際送出者'], mismatch)

    def refuse_with_form_values(self):
        """Discord validation errors may quote what the user typed."""
        self.channel.send.side_effect = discord.HTTPException(SimpleNamespace(status=400, reason='Bad Request'), {
            'code': 50035, 'message': 'typed-person', 'errors': {'embeds': {'_errors': [
                {'code': 'INVALID', 'message': 'typed-person'}]}}})

    async def test_refusal_logs_only_error_codes(self):
        self.refuse_with_form_values()
        with patch.object(bot_logging, 'logger', Mock()) as logger:
            await applications.dispatch_anonymous_report(self.interaction, 'typed-person', 'reason')
            await applications.dispatch_official_application(
                self.interaction, dict(type='tech_issue', discord_id='匿名', is_anonymous=True, issue='i', content='c'))
        self.assertEqual(bot_logging.send_log.await_count, 2)
        for call in bot_logging.send_log.await_args_list:
            self.assertIn('400', call.args[0])
            self.assertIn('50035', call.args[0])
        self.assertNotIn('typed-person', self.logged() + str(logger.mock_calls))

    async def test_failed_reply_hides_neither_refusal_nor_result(self):
        self.interaction.followup.send.side_effect = http_error()
        attachment = SimpleNamespace(filename='a.png', to_file=AsyncMock())
        for case in ('refused', 'no channel', 'attachment'):
            with self.subTest(case=case):
                dm = SimpleNamespace(send=AsyncMock())
                self.interaction.user.create_dm = AsyncMock(return_value=dm)
                bot_logging.send_log.reset_mock()
                self.channel.send.side_effect = http_error() if case == 'refused' else None
                app.bot.get_channel.return_value = None if case == 'no channel' else self.channel
                attachment.to_file.side_effect = http_error() if case == 'attachment' else None
                modal = applications.AttachmentUploadModal(dict(target_user='typed-person', reason='reason'))
                message = SimpleNamespace(attachments=[attachment])
                with patch.object(app.bot, 'wait_for', AsyncMock(return_value=message)):
                    await modal.on_submit(self.interaction)
                self.assertIn('未送出', dm.send.call_args.args[0])
                self.assertEqual(bot_logging.send_log.await_count, int(case == 'refused'))
        app.bot.get_channel.return_value = self.channel
        self.channel.send.side_effect = http_error()
        await applications.dispatch_official_application(
            self.interaction, dict(type='tech_issue', discord_id='匿名', is_anonymous=True, issue='i', content='c'))
        self.assertEqual(bot_logging.send_log.call_args.args[1], 'ERROR')

    async def test_connection_loss_while_replying_keeps_the_result(self):
        application = dict(type='tech_issue', discord_id='匿名', is_anonymous=True, issue='i', content='c')
        message = SimpleNamespace(attachments=[SimpleNamespace(filename='a.png', to_file=AsyncMock())])
        for error in (asyncio.TimeoutError(), ConnectionResetError(), aiohttp.ServerDisconnectedError()):
            for refused in (True, False):
                with self.subTest(error=type(error).__name__, refused=refused):
                    self.interaction.followup.send.side_effect = error
                    self.channel.send.side_effect = http_error() if refused else None
                    bot_logging.send_log.reset_mock()
                    dm = SimpleNamespace(send=AsyncMock())
                    self.interaction.user.create_dm = AsyncMock(return_value=dm)
                    modal = applications.AttachmentUploadModal(dict(target_user='typed-person', reason='reason'))
                    with patch.object(app.bot, 'wait_for', AsyncMock(return_value=message)):
                        await modal.on_submit(self.interaction)
                    self.assertIn('未送出' if refused else '已送出', dm.send.call_args.args[0])
                    await applications.dispatch_official_application(self.interaction, application)
                    self.assertEqual([call.args[1] for call in bot_logging.send_log.await_args_list],
                                     ['ERROR', 'ERROR'] if refused else ['WARNING', 'SUCCESS'])

    async def test_unconfirmed_delivery_asks_not_to_resend(self):
        server_error = discord.DiscordServerError(SimpleNamespace(status=504, reason='Gateway Timeout'), 'typed-person')
        application = dict(type='tech_issue', discord_id='匿名', is_anonymous=True, issue='i', content='c')
        message = SimpleNamespace(attachments=[SimpleNamespace(filename='a.png', to_file=AsyncMock())])
        for error in (asyncio.TimeoutError(), ConnectionResetError('typed-person'), aiohttp.ServerDisconnectedError(),
                      server_error):
            with self.subTest(error=type(error).__name__):
                self.channel.send.side_effect = error
                bot_logging.send_log.reset_mock()
                self.interaction.followup.send.reset_mock()
                dm = SimpleNamespace(send=AsyncMock())
                self.interaction.user.create_dm = AsyncMock(return_value=dm)
                modal = applications.AttachmentUploadModal(dict(target_user='typed-person', reason='reason'))
                with patch.object(app.bot, 'wait_for', AsyncMock(return_value=message)):
                    await modal.on_submit(self.interaction)
                await applications.dispatch_official_application(self.interaction, application)
                replies = [call.args[0] for call in self.interaction.followup.send.await_args_list]
                self.assertEqual(len(replies), 2)
                for text in (dm.send.call_args.args[0], *replies):
                    self.assertIn('無法確認', text)
                    self.assertIn('不要重複送出', text)
                    self.assertNotIn('未送出', text)
                self.assertEqual([call.args[1] for call in bot_logging.send_log.await_args_list], ['ERROR', 'ERROR'])
                self.assertNotIn('typed-person', self.logged())
                self.assertNotIn('user-30', self.logged())

    async def test_failed_result_dm_logs_only_the_error_type(self):
        message = SimpleNamespace(attachments=[SimpleNamespace(filename='a.png', to_file=AsyncMock())])
        forbidden = discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'typed-person')
        for error, summary in ((ConnectionResetError('typed-person'), 'ConnectionResetError'), (forbidden, '403')):
            with self.subTest(summary=summary), self.assertLogs(bot_logging.logger, 'WARNING') as logs:
                dm = SimpleNamespace(send=AsyncMock(side_effect=[None, error]))
                self.interaction.user.create_dm = AsyncMock(return_value=dm)
                modal = applications.AttachmentUploadModal(dict(target_user='typed-person', reason='reason'))
                with patch.object(app.bot, 'wait_for', AsyncMock(return_value=message)):
                    await modal.on_submit(self.interaction)
            self.assertEqual(len(logs.output), 1)
            self.assertIn(summary, logs.output[0])
            self.assertNotIn('typed-person', logs.output[0])
            self.assertNotIn('Traceback', logs.output[0])

    async def test_connection_loss_before_sending_is_answered(self):
        attachment = SimpleNamespace(filename='a.png', to_file=AsyncMock(side_effect=asyncio.TimeoutError()))
        self.assertIs(await applications.dispatch_anonymous_report(
            self.interaction, 'typed-person', 'reason', attachments=[attachment]), False)
        self.assertIn('檢舉未送出', self.interaction.followup.send.call_args.args[0])
        self.channel.send.assert_not_awaited()

    async def test_every_undelivered_report_reply_says_so(self):
        attachment = SimpleNamespace(filename='a.png', to_file=AsyncMock(side_effect=http_error()))
        for admin_id, channel, attachments in ((0, self.channel, []), (1, None, []), (1, self.channel, [attachment])):
            with self.subTest(admin_id=admin_id, channel=channel), patch.object(config, 'ADMIN_CHANNEL_ID', admin_id):
                app.bot.get_channel.return_value = channel
                self.interaction.followup.send.reset_mock()
                self.assertIs(await applications.dispatch_anonymous_report(
                    self.interaction, 'typed-person', 'reason', attachments=attachments), False)
                self.interaction.followup.send.assert_awaited_once()
                self.assertIn('檢舉未送出', self.interaction.followup.send.call_args.args[0])

    async def test_application_refused_by_admin_channel_is_answered(self):
        self.channel.send.side_effect = http_error()
        await applications.dispatch_official_application(
            self.interaction, dict(type='tech_issue', discord_id='匿名', is_anonymous=True, issue='i', content='c'))
        self.interaction.followup.send.assert_awaited_once()
        self.assertIn('未送出', self.interaction.followup.send.call_args.args[0])
        self.assertEqual([call.args[1] for call in bot_logging.send_log.await_args_list], ['ERROR'])
        for private in ('user-30', '30', 'typed-person'):
            self.assertNotIn(private, bot_logging.send_log.call_args.args[0])

    async def test_delivered_application_is_logged_when_reply_fails(self):
        self.interaction.followup.send.side_effect = http_error()
        await applications.dispatch_official_application(
            self.interaction, dict(type='permission_change', discord_id='30', reason='reason'))
        self.channel.send.assert_awaited_once()
        self.assertEqual(bot_logging.send_log.call_args.args[1], 'SUCCESS')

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


class DisplayNameTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_lookup_falls_back_to_the_id(self):
        for error in (http_error(), asyncio.TimeoutError(), aiohttp.ServerDisconnectedError()):
            with self.subTest(error=type(error).__name__):
                client = SimpleNamespace(fetch_user=AsyncMock(side_effect=error))
                self.assertEqual(await applications.get_user_display_name(client, '20'), 'ID: 20')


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

    async def test_tag_setup_publishes_and_answers_before_logging(self):
        await tag_preference.setup_tag_preference.callback(self.interaction)
        self.assertEqual(self.order, ['answer', 'publish', 'followup', 'log'])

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
