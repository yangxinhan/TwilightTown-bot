"""一對一輔導：申請、接單、關閉、過期與封存清理。"""

import asyncio
from weakref import WeakValueDictionary

import discord
from discord import ui
from discord.ext import tasks
from mysql.connector import Error

import bot_logging
import config
import database
from client import bot
from features import tag_preference
from tutoring_store import TutoringStore


tutoring_store = TutoringStore(database.get_db_connection)


_tutoring_locks = WeakValueDictionary()


def tutoring_lock(kind, record_id):
    key = (kind, record_id)
    lock = _tutoring_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _tutoring_locks[key] = lock
    return lock


async def tutoring_mention(user):
    if await asyncio.to_thread(tag_preference.can_tag_user, user.id):
        return user.mention
    # 暱稱可自訂，避免組成 @everyone 或其他人的提及。
    return discord.utils.escape_mentions(f"@{user.display_name}")


async def notify_tutoring_user(user_id, content=None, *, embed=None):
    try:
        user = bot.get_user(user_id) or await bot.fetch_user(user_id)
        await user.send(content, embed=embed)
    except discord.HTTPException:
        bot_logging.logger.warning("無法發送輔導通知給使用者 %s", user_id, exc_info=True)


class TutoringOutcomeUnknown(Exception):
    """The DB cannot confirm whether a Discord channel was recorded."""


# 1. 一對一輔導申請表單 (Modal)
class TutoringApplyModal(ui.Modal, title="一對一輔導申請"):
    topic = ui.TextInput(label="想請教的主題", style=discord.TextStyle.short, placeholder="例如：Python 函式庫使用", required=True, max_length=255)
    tutor = ui.TextInput(label="希望的鎮民 (選填)", style=discord.TextStyle.short, placeholder="請輸入鎮民的 Discord ID 或留空", required=False)
    schedule = ui.TextInput(label="可配合的時段", style=discord.TextStyle.paragraph, placeholder="例如：平日晚上 8-10 點、週末下午", required=True, max_length=1024)
    agreement = ui.TextInput(label="請輸入「同意」以接受錄音/陪同條款", style=discord.TextStyle.short, placeholder="同意", required=True)

    async def on_submit(self, interaction: discord.Interaction):
        if self.agreement.value.strip() != "同意":
            await interaction.response.send_message("您必須輸入「同意」才能提交申請。", ephemeral=True)
            return
        if interaction.guild is None:
            await interaction.response.send_message("請在伺服器內提交輔導申請。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        request_channel = interaction.guild.get_channel(config.TUTORING_REQUEST_CHANNEL_ID)
        if request_channel is None:
            await interaction.followup.send("❌ 找不到輔導申請頻道，請聯絡管理員。", ephemeral=True)
            return

        preferred_tutor = None
        tutor_value = self.tutor.value.strip()
        if tutor_value:
            if tutor_value.isdigit():
                preferred_tutor = interaction.guild.get_member(int(tutor_value))
                if preferred_tutor is None:
                    try:
                        preferred_tutor = await interaction.guild.fetch_member(int(tutor_value))
                    except discord.NotFound:
                        pass
                    except discord.HTTPException:
                        await interaction.followup.send("❌ 無法查詢指定鎮民，請稍後重試。", ephemeral=True)
                        return
            else:
                matches = [member for member in interaction.guild.members
                           if tutor_value.casefold() in (member.display_name.casefold(), member.name.casefold())]
                if len(matches) == 1:
                    preferred_tutor = matches[0]
            if preferred_tutor is None:
                await interaction.followup.send("❌ 找不到唯一的指定鎮民，請改用 Discord ID，或留空讓其他鎮民接單。", ephemeral=True)
                return
            if preferred_tutor.id == interaction.user.id or not any(role.name == '鎮民' for role in preferred_tutor.roles):
                await interaction.followup.send("❌ 請指定自己以外、具有鎮民身分的導師。", ephemeral=True)
                return

        applicant_mention = await tutoring_mention(interaction.user)
        tutor_display = await tutoring_mention(preferred_tutor) if preferred_tutor else "無指定"
        embed = discord.Embed(title="新的輔導申請", description=f"申請人：{applicant_mention}", color=discord.Color.blue())
        embed.add_field(name="主題", value=self.topic.value, inline=False)
        embed.add_field(name="偏好鎮民", value=tutor_display, inline=False)
        embed.add_field(name="可配合時段", value=self.schedule.value, inline=False)
        embed.set_footer(text=f"申請人 ID: {interaction.user.id} | ⏰ 24 小時內回應")

        request_id = None
        message = None
        published = False
        try:
            request_id = await asyncio.to_thread(tutoring_store.create_request, interaction.user, self.topic.value, preferred_tutor, self.schedule.value)
            # Publish buttons only after the message ID is durable.
            message = await request_channel.send(embed=embed)
            try:
                await asyncio.to_thread(tutoring_store.attach_message, request_id, message.id)
            except Error:
                # A commit may succeed even when its response is lost. Do not
                # delete the message until a fresh read confirms the outcome.
                try:
                    recorded = await asyncio.to_thread(tutoring_store.get_request, message.id)
                except Error:
                    await interaction.followup.send(
                        "⚠️ 無法確認申請結果，請聯絡管理員核對，暫勿重複提交。", ephemeral=True
                    )
                    bot_logging.logger.exception("無法確認申請 %s 的訊息是否已記錄", request_id)
                    return
                if recorded is None:
                    raise
            published = True
            await message.edit(view=TutoringRequestView())
        except (Error, discord.HTTPException):
            bot_logging.logger.exception("發布輔導申請失敗 (request_id=%s)", request_id)
            if published:
                # The request is durable; an administrator can restore the buttons.
                await interaction.followup.send("⚠️ 申請已記錄，但按鈕顯示失敗；請聯絡管理員，無須重複提交。", ephemeral=True)
                return
            if message is not None:
                try:
                    await message.delete()
                except discord.HTTPException:
                    bot_logging.logger.exception("無法移除未發布的輔導訊息 %s", message.id)
            if request_id is not None:
                try:
                    await asyncio.to_thread(tutoring_store.discard_unpublished_request, request_id)
                except Error:
                    bot_logging.logger.exception("無法清理未發布的申請 %s", request_id)
            await interaction.followup.send("❌ 申請未完成，請稍後重試；若頻道留有無按鈕訊息，請通知管理員。", ephemeral=True)
            return

        await interaction.followup.send("您的輔導申請已成功送出，請靜候回覆。", ephemeral=True)
        if preferred_tutor:
            try:
                await request_channel.send(f"📢 {tutor_display}，有一則輔導申請指定了您！")
            except discord.HTTPException:
                bot_logging.logger.warning("輔導申請 %s 的指定導師通知失敗", request_id, exc_info=True)
        await bot_logging.send_log(f"✅ 使用者 {interaction.user.name} (ID: {interaction.user.id}) 提交輔導申請 (ID: {request_id})", "SUCCESS")


class CloseTutoringChannelView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="🔒 關閉輔導", style=discord.ButtonStyle.danger, custom_id="close_tutoring_channel")
    async def close_channel(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.guild is None:
            await interaction.followup.send("❌ 請在輔導頻道使用此按鈕。", ephemeral=True)
            return
        async with tutoring_lock('channel', interaction.channel_id):
            try:
                record = await asyncio.to_thread(tutoring_store.get_channel, interaction.channel_id)
                if record is None or interaction.user.id not in (record['applicant_id'], record['tutor_id']):
                    await interaction.followup.send("❌ 只有該輔導的申請人或導師可以關閉頻道。", ephemeral=True)
                    return
                if record['status'] != 'active':
                    try:
                        await interaction.message.edit(view=None)
                    except discord.HTTPException:
                        pass
                    await interaction.followup.send("ℹ️ 此輔導已關閉。", ephemeral=True)
                    return
                channel = interaction.channel
                archive_category = interaction.guild.get_channel(config.TUTORING_ARCHIVE_CATEGORY_ID)
                if not isinstance(archive_category, discord.CategoryChannel):
                    await interaction.followup.send("❌ 找不到頻道存放區類別，請聯絡管理員。", ephemeral=True)
                    return
                # Apply permissions and category in one Discord operation. Keep the
                # bot writable so it can finish posting the archive confirmation.
                overwrites = channel.overwrites
                overwrites[interaction.guild.default_role] = discord.PermissionOverwrite(view_channel=False, send_messages=False)
                for user_id in (record['applicant_id'], record['tutor_id']):
                    member = interaction.guild.get_member(user_id)
                    target = member or discord.Object(id=user_id, type=discord.Member)
                    overwrite = overwrites.get(target, discord.PermissionOverwrite())
                    overwrite.view_channel = True
                    overwrite.send_messages = False
                    overwrites[target] = overwrite
                overwrites[interaction.guild.me] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
                new_name = channel.name if channel.name.startswith("已關閉-") else f"已關閉-{channel.name}"
                await channel.edit(category=archive_category, name=new_name[:100], overwrites=overwrites, sync_permissions=False)
                try:
                    await asyncio.to_thread(tutoring_store.close_channel, channel.id)
                except Error:
                    # A lost commit response may still have persisted the close.
                    confirmed = await asyncio.to_thread(tutoring_store.get_channel, channel.id)
                    if confirmed is None or confirmed['status'] != 'closed':
                        raise
            except (Error, discord.HTTPException):
                bot_logging.logger.exception("關閉輔導頻道失敗 %s", interaction.channel_id)
                await interaction.followup.send("❌ 關閉未完成，請重試或聯絡管理員。", ephemeral=True)
                return
            try:
                await interaction.message.edit(view=None)
                await channel.send(embed=discord.Embed(title="📋 輔導已結束", description="此頻道已封存。申請人與導師可查看紀錄，無法繼續發言。", color=discord.Color.greyple()))
            except discord.HTTPException:
                bot_logging.logger.warning("輔導已關閉，但封存通知未完成 %s", channel.id, exc_info=True)
            await interaction.followup.send("✅ 輔導已關閉並封存。", ephemeral=True)
            await bot_logging.send_log(f"✅ 輔導頻道 {channel.id} 已由 {interaction.user.id} 關閉。", "SUCCESS")


class TutoringRequestView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _get_actionable_request(self, interaction):
        if interaction.guild is None or interaction.channel_id != config.TUTORING_REQUEST_CHANNEL_ID:
            await interaction.followup.send("❌ 請在輔導申請頻道操作。", ephemeral=True)
            return None
        request = await asyncio.to_thread(tutoring_store.get_request, interaction.message.id)
        if request is None:
            await interaction.followup.send("❌ 找不到此申請紀錄，請聯絡管理員。", ephemeral=True)
            return None
        if request['status'] != 'pending' or request['expired']:
            await interaction.followup.send("ℹ️ 此申請已處理或超過 24 小時期限。", ephemeral=True)
            return None
        if interaction.user.id == request['applicant_id'] or not any(role.name == '鎮民' for role in interaction.user.roles):
            await interaction.followup.send("❌ 只有申請人以外、具有鎮民身分的導師可以處理申請。", ephemeral=True)
            return None
        if request['preferred_tutor_id'] and interaction.user.id != request['preferred_tutor_id']:
            await interaction.followup.send("❌ 只有指定的鎮民可以接受或婉拒此申請。", ephemeral=True)
            return None
        return request

    async def _mark_message(self, interaction, text, color):
        embed = interaction.message.embeds[0].copy() if interaction.message.embeds else discord.Embed(title="輔導申請")
        embed.description = text
        embed.color = color
        try:
            await interaction.message.edit(embed=embed, view=None)
        except discord.HTTPException:
            # Durable status prevents another action even if Discord cannot edit.
            bot_logging.logger.warning("無法更新輔導訊息 %s", interaction.message.id, exc_info=True)

    @ui.button(label="✅ 接單", style=discord.ButtonStyle.success, custom_id="accept_tutoring")
    async def accept(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with tutoring_lock('request', interaction.message.id):
            temp_channel = None
            try:
                request = await self._get_actionable_request(interaction)
                if request is None:
                    return
                guild = interaction.guild
                category = guild.get_channel(config.TUTORING_CATEGORY_ID)
                if not isinstance(category, discord.CategoryChannel):
                    await interaction.followup.send("❌ 找不到輔導頻道類別，請聯絡管理員。", ephemeral=True)
                    return
                applicant = guild.get_member(request['applicant_id'])
                if applicant is None:
                    try:
                        applicant = await guild.fetch_member(request['applicant_id'])
                    except discord.NotFound:
                        await interaction.followup.send("❌ 申請人已離開伺服器，無法接受此輔導申請。", ephemeral=True)
                        return
                tutor = interaction.user
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    applicant: discord.PermissionOverwrite(view_channel=True, send_messages=True),
                    tutor: discord.PermissionOverwrite(view_channel=True, send_messages=True),
                    guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True),
                }
                temp_channel = await guild.create_text_channel(f"輔導-{applicant.name}-{tutor.name}"[:100], overwrites=overwrites, category=category)
                # Include the close control before committing success. If posting
                # fails, the channel is removed and the request stays pending.
                applicant_mention, tutor_mention = await asyncio.gather(tutoring_mention(applicant), tutoring_mention(tutor))
                await temp_channel.send(
                    f"歡迎 {applicant_mention} 與 {tutor_mention}！\n這裡是你們的專屬討論區。\n\n"
                    "**提醒**：輔導結束後，請在此頻道簡要回報討論摘要與花費時間，以作為平台存證。",
                    view=CloseTutoringChannelView(),
                )
                completed = await self._record_acceptance(request, temp_channel, applicant, tutor)
                if not completed:
                    await self._remove_uncommitted_channel(temp_channel)
                    await interaction.followup.send("ℹ️ 此申請已處理或過期，未建立新的輔導。", ephemeral=True)
                    return
            except TutoringOutcomeUnknown:
                bot_logging.logger.exception("接單提交結果無法確認，保留頻道 %s 供管理員核對", temp_channel.id)
                await interaction.followup.send("⚠️ 頻道已建立，但無法確認資料庫結果；請聯絡管理員核對，暫勿重複操作。", ephemeral=True)
                return
            except (Error, discord.HTTPException):
                bot_logging.logger.exception("接受輔導申請失敗 (message_id=%s)", interaction.message.id)
                if temp_channel is not None:
                    await self._remove_uncommitted_channel(temp_channel)
                await interaction.followup.send("❌ 接單未完成，請重試；若出現殘留頻道，請通知管理員。", ephemeral=True)
                return
            await self._mark_message(interaction, f"申請人：{applicant_mention}\n**由 {tutor_mention} 已接單**", discord.Color.green())
            await interaction.followup.send(f"✅ 已接受輔導申請，請至 {temp_channel.mention}。", ephemeral=True)
            await notify_tutoring_user(applicant.id, f"好消息！您的輔導申請已被 {tutor_mention} 接受。\n請至頻道 {temp_channel.mention} 開始討論。")
            await bot_logging.send_log(f"✅ 導師 {tutor.id} 接受申請 {request['id']}，已建立頻道 {temp_channel.id}。", "SUCCESS")

    async def _record_acceptance(self, request, channel, applicant, tutor):
        try:
            return await asyncio.to_thread(
                tutoring_store.finish_request, request['id'], 'accepted',
                (channel.id, channel.name, applicant.id, applicant.display_name, tutor.id, tutor.display_name),
            )
        except Error as commit_error:
            # A dropped commit response can still mean success on the server.
            # Confirm on a fresh connection before deleting a recorded channel.
            try:
                recorded = await asyncio.to_thread(tutoring_store.get_channel, channel.id)
            except Error as lookup_error:
                raise TutoringOutcomeUnknown() from lookup_error
            if recorded is not None:
                return True
            raise commit_error

    async def _remove_uncommitted_channel(self, channel):
        try:
            await channel.delete(reason="輔導接單未完成，清理未記錄頻道")
        except discord.HTTPException:
            bot_logging.logger.exception("需要管理員清理未完成的輔導頻道 %s", channel.id)

    @ui.button(label="❌ 婉拒", style=discord.ButtonStyle.danger, custom_id="decline_tutoring")
    async def decline(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with tutoring_lock('request', interaction.message.id):
            try:
                request = await self._get_actionable_request(interaction)
                if request is None:
                    return
                completed = await asyncio.to_thread(tutoring_store.finish_request, request['id'], 'declined')
            except Error:
                bot_logging.logger.exception("婉拒輔導申請失敗 %s", interaction.message.id)
                await interaction.followup.send("❌ 處理失敗，請稍後重試。", ephemeral=True)
                return
            if not completed:
                await interaction.followup.send("ℹ️ 此申請已處理或過期。", ephemeral=True)
                return
            description = interaction.message.embeds[0].description if interaction.message.embeds else None
            applicant_line = next((line for line in (description or '').splitlines() if line.startswith('申請人：')), None)
            if applicant_line is None:
                applicant = interaction.guild.get_member(request['applicant_id'])
                applicant_display = await tutoring_mention(applicant) if applicant else '（已離開伺服器）'
                applicant_line = f"申請人：{applicant_display}"
            await self._mark_message(interaction, f"{applicant_line}\n**此申請已婉拒**", discord.Color.red())
            await interaction.followup.send("✅ 已婉拒此申請。", ephemeral=True)
            await notify_tutoring_user(request['applicant_id'], "很遺憾，您的輔導申請已被婉拒。若有疑問請聯繫管理員。")
            await bot_logging.send_log(f"ℹ️ 導師 {interaction.user.id} 婉拒申請 {request['id']}。", "INFO")


# 定期檢查過期輔導申請
@tasks.loop(hours=1)
async def check_expired_tutoring_requests():
    """先提交過期狀態，再通知；私訊失敗不影響其他申請。"""
    try:
        expired_requests = await asyncio.to_thread(tutoring_store.expire_requests)
    except Error:
        bot_logging.logger.exception("檢查過期輔導申請失敗")
        return
    request_channel = bot.get_channel(config.TUTORING_REQUEST_CHANNEL_ID)
    for request in expired_requests:
        if request['message_id'] is None:
            continue
        if request_channel is not None and request['message_id']:
            try:
                message = await request_channel.fetch_message(request['message_id'])
                await message.edit(view=None)
            except discord.HTTPException:
                bot_logging.logger.warning("無法移除過期申請按鈕 %s", request['id'], exc_info=True)
        embed = discord.Embed(
            title="⏰ 輔導申請已過期",
            description=f"您的輔導申請「**{request['topic']}**」已超過 24 小時未被回應。若仍需要輔導，請重新提交申請。",
            color=discord.Color.orange(),
        )
        embed.set_footer(text=f"申請 ID: {request['id']}")
        await notify_tutoring_user(request['applicant_id'], embed=embed)
    if expired_requests:
        await bot_logging.send_log(f"⏰ 已將 {len(expired_requests)} 個輔導申請標記為過期。", "INFO")


@check_expired_tutoring_requests.before_loop
async def before_check_expired_tutoring_requests():
    """在啟動後台任務前等待 bot 完全就緒"""
    await bot.wait_until_ready()


def get_archived_tutoring_channels():
    with database.database_cursor(dictionary=True) as cursor:
        cursor.execute(
            """SELECT id, channel_id, channel_name FROM tutoring_channels
               WHERE status = 'closed' AND closed_at < DATE_SUB(NOW(), INTERVAL 30 DAY)"""
        )
        return cursor.fetchall()


def mark_tutoring_channel_deleted(record_id):
    with database.database_cursor(write=True) as cursor:
        cursor.execute(
            "UPDATE tutoring_channels SET status = %s, deleted_at = NOW() WHERE id = %s",
            ('deleted', record_id),
        )


# 定期刪除 30 天前關閉的輔導頻道
@tasks.loop(hours=6)
async def delete_archived_tutoring_channels():
    """Release DB connections before awaiting any Discord operations."""
    try:
        channels = await asyncio.to_thread(get_archived_tutoring_channels)
    except Error:
        bot_logging.logger.exception("檢查過期頻道失敗")
        return
    for record in channels:
        try:
            channel = bot.get_channel(record['channel_id'])
            if channel is not None:
                try:
                    await channel.delete()
                except discord.NotFound:
                    pass  # Already deleted on Discord; finish updating the DB.
            await asyncio.to_thread(mark_tutoring_channel_deleted, record['id'])
            await bot_logging.send_log(f"✅ 已清理過期頻道 {record['channel_name']} (ID: {record['channel_id']})", "SUCCESS")
        except (Error, discord.HTTPException):
            bot_logging.logger.exception("刪除過期頻道失敗 (ID: %s)", record['channel_id'])


@delete_archived_tutoring_channels.before_loop
async def before_delete_archived_tutoring_channels():
    """在啟動後台任務前等待 bot 完全就緒"""
    await bot.wait_until_ready()


@bot.tree.command(name="apply-tutoring", description="申請一對一線上輔導")
async def apply_tutoring(interaction: discord.Interaction):
    await interaction.response.send_modal(TutoringApplyModal())
    await bot_logging.send_log(f"📝 使用者 {interaction.user.name} (ID: {interaction.user.id}) 開啟了輔導申請表", "INFO")
