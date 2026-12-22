"""Outage notices and commands answering Discord before slower work."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_tutoring import app, http_error, member

import bot_logging
import config
import events
from features import applications, general, tag_preference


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

    async def test_failed_notice_is_logged_and_nonfatal(self):
        self.channel.send.side_effect = http_error()
        await events.on_disconnect()
        self.assertEqual(bot_logging.send_log.call_args.args[1], 'ERROR')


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
