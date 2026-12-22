"""檔案／終端日誌與 Discord 日誌頻道。"""

import logging
import os
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler

import discord

import config
from client import bot


logger = logging.getLogger('TwilightTown-Bot')
logger.addHandler(logging.NullHandler())


def configure_logging():
    """Create file/console handlers only when starting the bot."""
    if any(isinstance(handler, RotatingFileHandler) for handler in logger.handlers):
        return
    os.makedirs('logs', exist_ok=True)
    file_handler = RotatingFileHandler(
        'logs/bot.log', maxBytes=10 * 1024 * 1024, backupCount=5, encoding='utf-8'
    )
    file_handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
    logger.setLevel(logging.INFO)
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)


# --- 日志發送函數 ---
async def send_log(message: str, level: str = "INFO", embed: discord.Embed = None):
    """
    將日志發送到Discord頻道和文件日志
    :param message: 日志消息
    :param level: 日志級別 (INFO, WARNING, ERROR, SUCCESS)
    :param embed: 可選的Discord Embed對象
    """
    # 記錄到文件和控制台
    if level == "ERROR":
        logger.error(message)
    elif level == "WARNING":
        logger.warning(message)
    elif level == "SUCCESS":
        logger.info(f"✅ {message}")
    else:
        logger.info(message)

    # 發送到Discord頻道
    try:
        if config.LOG_CHANNEL_ID and config.LOG_CHANNEL_ID != 0:
            log_channel = bot.get_channel(config.LOG_CHANNEL_ID)
            if log_channel:
                if embed:
                    await log_channel.send(embed=embed)
                else:
                    # 根據日志級別選擇顏色
                    color_map = {
                        "ERROR": discord.Color.red(),
                        "WARNING": discord.Color.orange(),
                        "SUCCESS": discord.Color.green(),
                        "INFO": discord.Color.blue()
                    }

                    embed = discord.Embed(
                        title=f"📝 {level}",
                        description=message,
                        color=color_map.get(level, discord.Color.default()),
                        timestamp=datetime.now(timezone.utc)
                    )
                    await log_channel.send(embed=embed)
    except Exception as e:
        logger.warning(f"無法發送日志到Discord: {e}")
