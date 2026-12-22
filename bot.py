"""TwilightTown Bot 入口：組裝各模組並啟動。"""

from dotenv import load_dotenv

import bot_logging
import config
import database
import events  # noqa: F401  匯入即註冊事件
from client import bot
from features import applications, general, schedule, tag_preference, tutoring  # noqa: F401  匯入即註冊指令

# --- 啟動 Bot ---
if __name__ == '__main__':
    load_dotenv()
    config.load_configuration(required=True)
    bot_logging.configure_logging()
    database.initialize_database()
    bot.run(config.DISCORD_BOT_TOKEN)
