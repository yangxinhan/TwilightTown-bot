"""唯一的 Bot 實例。功能模組由此匯入 bot，不可匯入入口 bot.py。"""

import discord
from discord.ext import commands

# --- Bot 設定 ---
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = commands.Bot(
    command_prefix="!", intents=intents,
    # 訊息含有使用者輸入與暱稱，不允許藉此通知所有人或身分組。
    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
)
