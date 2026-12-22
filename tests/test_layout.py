"""Module-split guards: one bot instance and settings read at call time."""

import ast
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from test_tutoring import CONFIG_IDS, app

import bot_logging
import config
import database
from features import applications, schedule, tag_preference, tutoring

ROOT = Path(app.__file__).resolve().parent


class EntryPointTests(unittest.TestCase):
    def test_no_module_imports_the_entry_point(self):
        for path in ROOT.rglob('*.py'):
            parts = path.relative_to(ROOT).parts
            if 'tests' in parts or any(part.startswith('.') or part == 'venv' for part in parts):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module]
                else:
                    continue
                self.assertNotIn('bot', names, str(path))

    def test_running_as_script_uses_one_bot_and_initialises_in_order(self):
        script = f"""
import runpy, sys
sys.path.insert(0, {str(ROOT)!r})
from unittest.mock import patch
from discord.ext import commands
started = []
with patch('dotenv.load_dotenv'), patch('mysql.connector.pooling.MySQLConnectionPool') as pool, \\
        patch.object(commands.Bot, 'run', lambda self, token: started.append((self, token))):
    main = runpy.run_path({str(ROOT / 'bot.py')!r}, run_name='__main__')
import client
assert 'bot' not in sys.modules
assert started == [(client.bot, 'test-token')], started
assert main['bot'] is client.bot
pool.assert_called_once()
assert len(client.bot.tree.get_commands()) == 5
assert client.bot.setup_hook.__module__ == 'events'
assert client.bot.on_ready.__module__ == client.bot.on_disconnect.__module__ == 'events'
"""
        env = dict.fromkeys(CONFIG_IDS, '1')
        env['DISCORD_BOT_TOKEN'] = 'test-token'
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, '-c', script], cwd=directory,
                                    env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)


class StartupSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_features_use_values_loaded_at_startup(self):
        env = {name: str(100 + index) for index, name in enumerate(CONFIG_IDS)}
        env.update(LOG_CHANNEL_ID='200', DISCORD_BOT_TOKEN='test-token', DB_HOST='db.invalid')
        originals = dict(vars(config))
        self.addCleanup(lambda: vars(config).update(originals))
        with patch.dict(os.environ, env, clear=True):
            config.load_configuration(required=True)

        def expected(name):
            return int(env[name])

        get_channel = Mock(return_value=None)
        interaction = SimpleNamespace(followup=SimpleNamespace(send=AsyncMock()),
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                      user=SimpleNamespace(id=1), guild=Mock())
        with patch.object(app.bot, 'get_channel', get_channel), patch.object(bot_logging, 'logger'):
            await bot_logging.send_log('message')
            get_channel.assert_called_with(expected('LOG_CHANNEL_ID'))
            with patch.object(bot_logging, 'send_log', AsyncMock()):
                await schedule.send_daily_schedule.coro()
                get_channel.assert_called_with(expected('DAILY_SCHEDULE_CHANNEL_ID'))
                await applications.dispatch_official_application(interaction, {})
                get_channel.assert_called_with(expected('ADMIN_CHANNEL_ID'))
                await applications.dispatch_anonymous_report(interaction, 'target', 'reason')
                get_channel.assert_called_with(expected('ADMIN_CHANNEL_ID'))
                await tag_preference.ensure_tag_preference_message()
                get_channel.assert_called_with(expected('TAG_PREFERENCE_CHANNEL_ID'))
                with patch.object(tutoring.tutoring_store, 'expire_requests', return_value=[]):
                    await tutoring.check_expired_tutoring_requests.coro()
                get_channel.assert_called_with(expected('TUTORING_REQUEST_CHANNEL_ID'))

        modal = tutoring.TutoringApplyModal()
        modal.agreement._value = '同意'
        interaction.guild.get_channel.return_value = None
        await modal.on_submit(interaction)
        interaction.guild.get_channel.assert_called_once_with(expected('TUTORING_REQUEST_CHANNEL_ID'))

        with patch.object(database, 'db_pool', None), patch.object(database, '_pool_requested', False), \
                patch.object(bot_logging, 'logger'), \
                patch.object(database.pooling, 'MySQLConnectionPool') as pool:
            database.initialize_database()
        self.assertEqual(pool.call_args.kwargs['host'], 'db.invalid')


if __name__ == '__main__':
    unittest.main()
