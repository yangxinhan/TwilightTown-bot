"""Bot 生命週期事件與一次性啟動工作。"""

import asyncio
from datetime import datetime, timezone

import discord
from discord.ext import tasks

import bot_logging
import config
from client import bot
from features import schedule, tag_preference, tutoring


OUTAGE_NOTICE_SECONDS = 30
# 目前斷線的 Future，重新連線時填入恢復時間；None 代表連線正常。
_outage = None
_commands_synced = False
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


@tasks.loop(minutes=5)
async def sync_commands():
    """在背景同步指令，失敗則重試，成功後停止。

    不可在 setup_hook 等待：被限速時 discord.py 會一直等到解除，使 bot 無法上線。
    """
    global _commands_synced
    try:
        synced = await bot.tree.sync()
    except Exception as e:
        bot_logging.logger.exception("❌ 指令同步失敗")
        # 只在第一次通知頻道，後續失敗記錄於本機日誌。
        if sync_commands.current_loop == 0:
            await bot_logging.send_log(f"❌ 指令同步失敗，將每 5 分鐘重試: {e}", "ERROR")
        return
    _commands_synced = True
    sync_commands.stop()
    await bot_logging.send_log(f"已同步 {len(synced)} 個指令", "SUCCESS")


@bot.event
async def on_ready():
    """可能因重新連線而多次觸發；一次性工作以旗標控制。"""
    global _startup_announced, _tag_message_ready
    bot_logging.logger.info("Logged in as %s", bot.user.name)
    activity = discord.Activity(name="烤羊羊", type=discord.ActivityType.playing, start=datetime.now())
    await bot.change_presence(activity=activity)
    # 先啟動同步，不等待下方的頻道日誌。
    if not _commands_synced and not sync_commands.is_running():
        sync_commands.start()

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
        if not _outage.done():  # 等待中的工作被取消時，Future 也會結束。
            _outage.set_result(datetime.now(timezone.utc))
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
    _outage = reconnected = asyncio.get_running_loop().create_future()
    started_at = datetime.now(timezone.utc)
    # 頻道日誌可能很慢，不可影響計時與通知。
    disconnect_log = asyncio.create_task(bot_logging.send_log("⚠️ Bot 已斷線", "WARNING"))

    await asyncio.wait({reconnected}, timeout=OUTAGE_NOTICE_SECONDS)
    if reconnected.done():
        await disconnect_log
        await bot_logging.send_log("✅ Bot 已成功重新連接，無需發送通知", "SUCCESS")
        return

    bot_logging.logger.error("❌ Bot 仍未重新連接，發送斷線通知")
    # 發送訊息到指定頻道
    notification_channel = bot.get_channel(config.DISCONNECTION_NOTIFICATION_CHANNEL_ID)
    if not notification_channel:
        await disconnect_log
        await bot_logging.send_log(
            f"❌ Bot 仍未重新連接，且找不到斷線通知頻道 (ID: {config.DISCONNECTION_NOTIFICATION_CHANNEL_ID})", "ERROR")
        return
    embed = discord.Embed(
        title="🔴 機器人掛掉了",
        description="機器人已持續斷線超過 30 秒，請檢查伺服器狀態。",
        color=discord.Color.red(),
        timestamp=datetime.now(timezone.utc)
    )
    embed.set_footer(text="如果持續無法連接，請聯絡管理員檢查網路或伺服器")
    if not await _send_outage_notice(notification_channel, embed):
        # 主機本身斷網時送不出去，恢復連線後補發。
        ended_at = await reconnected
        await _send_outage_notice(notification_channel, discord.Embed(
            title="🟠 機器人曾經斷線",
            description=f"機器人於 {discord.utils.format_dt(started_at)} 至 {discord.utils.format_dt(ended_at)} 斷線，"
                        "當時無法發送通知，現已恢復連線。",
            color=discord.Color.orange(),
            timestamp=ended_at
        ))
    await disconnect_log  # 保留參照直到送完，避免背景工作中途被回收。


async def _send_outage_notice(channel, embed) -> bool:
    try:
        await channel.send(embed=embed)
    except Exception as e:
        await bot_logging.send_log(f"❌ 無法發送斷線訊息: {e}", "ERROR")
        return False
    await bot_logging.send_log(f"✅ 斷線通知已發送到 {channel.name}", "SUCCESS")
    return True
