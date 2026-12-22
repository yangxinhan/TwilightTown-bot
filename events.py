"""Bot 生命週期事件與一次性啟動工作。"""

import asyncio
from datetime import datetime, timezone

import discord

import bot_logging
import config
from client import bot
from features import schedule, tag_preference, tutoring


OUTAGE_NOTICE_SECONDS = 30
# 目前斷線的事件，重新連線時觸發；None 代表連線正常。
_outage = None
_startup_announced = False
_tag_message_ready = False
_tag_message_lock = asyncio.Lock()


# --- Bot 事件監聽 ---
@bot.event
async def setup_hook():
    # Register once per process. Each click reloads durable state from the DB.
    bot.add_view(tutoring.TutoringRequestView())
    bot.add_view(tutoring.CloseTutoringChannelView())
    bot.add_view(tag_preference.TagPreferenceView())
    # The channel cache is still empty here, so log locally only.
    try:
        synced = await bot.tree.sync()
        bot_logging.logger.info("✅ 已同步 %d 個指令", len(synced))
    except Exception:
        bot_logging.logger.exception("❌ 指令同步失敗")


@bot.event
async def on_ready():
    """可能因重新連線而多次觸發；一次性工作以旗標控制。"""
    global _startup_announced, _tag_message_ready
    bot_logging.logger.info("Logged in as %s", bot.user.name)
    activity = discord.Activity(name="烤羊羊", type=discord.ActivityType.playing, start=datetime.now())
    await bot.change_presence(activity=activity)
    if not _startup_announced:
        _startup_announced = True
        await bot_logging.send_log(f"✅ Bot 已啟動並就緒。版本：{bot.user.name}", "SUCCESS")

    # 在 Bot 首次啟動時發送 Tag 偏好設置消息
    async with _tag_message_lock:
        if not _tag_message_ready:
            _tag_message_ready = await tag_preference.ensure_tag_preference_message()

    # 啟動檢查過期申請的後台任務
    if not tutoring.check_expired_tutoring_requests.is_running():
        tutoring.check_expired_tutoring_requests.start()
        await bot_logging.send_log("✅ 後台任務「檢查過期申請」已啟動", "SUCCESS")

    # 啟動刪除過期頻道的後台任務
    if not tutoring.delete_archived_tutoring_channels.is_running():
        tutoring.delete_archived_tutoring_channels.start()
        await bot_logging.send_log("✅ 後台任務「刪除過期頻道」已啟動", "SUCCESS")

    # 啟動每日課表傳送任務
    if not schedule.send_daily_schedule.is_running():
        schedule.send_daily_schedule.start()
        await bot_logging.send_log("✅ 後台任務「每日課表傳送」已啟動", "SUCCESS")


def _end_outage():
    global _outage
    if _outage is not None:
        _outage.set()
        _outage = None


@bot.event
async def on_connect():
    _end_outage()


@bot.event
async def on_resumed():
    _end_outage()


@bot.event
async def on_disconnect():
    """持續斷線時發送一次通知。bot.is_ready() 在斷線後仍為 True，不能用來判斷。"""
    global _outage
    if _outage is not None:
        return  # 每次重連失敗都會再觸發本事件，同一次斷線只處理一次。
    _outage = reconnected = asyncio.Event()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + OUTAGE_NOTICE_SECONDS
    await bot_logging.send_log("⚠️ Bot 已斷線", "WARNING")

    try:
        await asyncio.wait_for(reconnected.wait(), max(0, deadline - loop.time()))
    except asyncio.TimeoutError:
        pass
    if reconnected.is_set():
        await bot_logging.send_log("✅ Bot 已成功重新連接，無需發送通知", "SUCCESS")
        return

    await bot_logging.send_log("❌ Bot仍未重新連接，發送斷線通知", "ERROR")
    try:
        # 發送訊息到指定頻道
        notification_channel = bot.get_channel(config.DISCONNECTION_NOTIFICATION_CHANNEL_ID)
        if notification_channel:
            embed = discord.Embed(
                title="🔴 機器人掛掉了",
                description="機器人已持續斷線超過 30 秒，請檢查伺服器狀態。",
                color=discord.Color.red(),
                timestamp=datetime.now(timezone.utc)
            )
            embed.set_footer(text="如果持續無法連接，請聯絡管理員檢查網路或伺服器")
            await notification_channel.send(embed=embed)
            await bot_logging.send_log(f"✅ 斷線通知已發送到 {notification_channel.name}", "SUCCESS")
    except Exception as e:
        await bot_logging.send_log(f"❌ 無法發送斷線訊息: {e}", "ERROR")
