"""Tag 偏好：儲存、按鈕、提示訊息與管理指令。"""

import asyncio

import discord
from discord import app_commands, ui
from mysql.connector import Error

import bot_logging
import config
import database
from client import bot


def set_tag_preference(user_id, accepted):
    with database.database_cursor(write=True) as cursor:
        cursor.execute("SELECT id FROM user_tag_preferences WHERE user_id = %s", (user_id,))
        if cursor.fetchone():
            cursor.execute(
                "UPDATE user_tag_preferences SET tag_accepted = %s, updated_at = NOW() WHERE user_id = %s",
                (accepted, user_id),
            )
        else:
            cursor.execute(
                """INSERT INTO user_tag_preferences (user_id, tag_accepted, created_at, updated_at)
                   VALUES (%s, %s, NOW(), NOW())""", (user_id, accepted),
            )


class TagPreferenceView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _set_preference(self, interaction, accepted):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await asyncio.to_thread(set_tag_preference, interaction.user.id, accepted)
        except Error:
            bot_logging.logger.exception("設定 Tag 偏好失敗 (user_id=%s)", interaction.user.id)
            await interaction.followup.send("❌ 設定失敗，請稍後重試。", ephemeral=True)
            return
        message = "✅ 感謝！您已同意接受 Tag。" if accepted else "❌ 已記錄。您的 Tag 將被設為不接受。"
        await interaction.followup.send(message, ephemeral=True)
        await bot_logging.send_log(f"使用者 {interaction.user.id} 已{'接受' if accepted else '拒絕'} Tag。", "SUCCESS")

    @ui.button(label="✅ 接受 Tag", style=discord.ButtonStyle.success, custom_id="accept_tag")
    async def accept_tag(self, interaction: discord.Interaction, button: ui.Button):
        await self._set_preference(interaction, True)

    @ui.button(label="❌ 拒絕 Tag", style=discord.ButtonStyle.danger, custom_id="decline_tag")
    async def decline_tag(self, interaction: discord.Interaction, button: ui.Button):
        await self._set_preference(interaction, False)


# --- Tag 偏好檢查函數 ---
def can_tag_user(user_id: int) -> bool:
    """
    檢查使用者是否可被 Tag
    - True: 可以 Tag（使用者接受或沒有設定過）
    - False: 不可以 Tag（使用者明確拒絕）
    """
    try:
        with database.database_cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT tag_accepted FROM user_tag_preferences WHERE user_id = %s", (user_id,)
            )
            result = cursor.fetchone()
            return True if result is None else result['tag_accepted']
    except Error:
        bot_logging.logger.warning("檢查 Tag 偏好失敗", exc_info=True)
        return True


def build_tag_preference_embed():
    embed = discord.Embed(
        title="🎯 機器人 Tag 偏好設置",
        description="請選擇您是否願意被本機器人 Tag。\n\n"
                    "✅ **接受 Tag**：機器人可以在任何場合提及您。\n"
                    "❌ **拒絕 Tag**：機器人不會提及您。\n\n"
                    "**默認狀態**：若您未做選擇，將視為可以被 Tag。",
        color=discord.Color.blue()
    )
    embed.set_footer(text="您的選擇將被記錄在系統中")
    return embed


async def ensure_tag_preference_message() -> bool:
    """確認 Tag 偏好設置消息存在；回傳 False 代表下次 on_ready 再試。"""
    try:
        tag_channel = bot.get_channel(config.TAG_PREFERENCE_CHANNEL_ID)
        if not tag_channel:
            bot_logging.logger.warning("找不到 Tag 偏好頻道 (ID: %s)", config.TAG_PREFERENCE_CHANNEL_ID)
            return False
        # 檢查頻道中是否已有機器人發送的消息
        async for message in tag_channel.history(limit=10):
            if message.author == bot.user and message.embeds and "機器人 Tag 偏好設置" in (message.embeds[0].title or ""):
                await bot_logging.send_log(f"ℹ️ Tag 偏好設置消息已存在於 {tag_channel.name}，跳過重複發送。", "INFO")
                return True
        # 沒有找到既有消息，發送新消息
        await tag_channel.send(embed=build_tag_preference_embed(), view=TagPreferenceView())
        await bot_logging.send_log(f"✅ Tag 偏好設置消息已發送到 {tag_channel.name}", "SUCCESS")
        return True
    except Exception as e:
        bot_logging.logger.warning("檢查 Tag 偏好消息失敗", exc_info=True)
        await bot_logging.send_log(f"⚠️ 檢查 Tag 偏好消息時出錯: {e}", "WARNING")
        return False


# 4. Tag 偏好設置指令（管理員用）
@bot.tree.command(name="setup-tag-preference", description="[管理員] 在指定頻道放置 Tag 偏好設置消息")
@app_commands.default_permissions(administrator=True)
async def setup_tag_preference(interaction: discord.Interaction):
    """在 TAG_PREFERENCE_CHANNEL_ID 頻道中放置 Tag 偏好設置消息"""

    if interaction.guild is None:
        await interaction.response.send_message("❌ 請在伺服器中使用此指令。", ephemeral=True)
        return

    # 驗證是否為管理員
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("❌ 只有管理員可以執行此指令。", ephemeral=True)
        await bot_logging.send_log(f"❌ 非管理員 {interaction.user.name} (ID: {interaction.user.id}) 試圖執行管理員指令", "WARNING")
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    # 只寫本機日誌；頻道日誌於回覆結果後發送，不延後設置。
    bot_logging.logger.info("管理員 %s (ID: %s) 開始設置 Tag 偏好", interaction.user.name, interaction.user.id)
    # 取得目標頻道
    target_channel = bot.get_channel(config.TAG_PREFERENCE_CHANNEL_ID)
    if not target_channel:
        await interaction.followup.send(
            f"❌ 找不到 ID 為 {config.TAG_PREFERENCE_CHANNEL_ID} 的頻道。請檢查 TAG_PREFERENCE_CHANNEL_ID 設定。",
            ephemeral=True
        )
        await bot_logging.send_log(f"❌ 找不到 Tag 偏好頻道 (ID: {config.TAG_PREFERENCE_CHANNEL_ID})", "ERROR")
        return

    # 發送消息和按鈕
    try:
        await target_channel.send(embed=build_tag_preference_embed(), view=TagPreferenceView())
    except Exception as e:
        bot_logging.logger.exception("放置 Tag 偏好設置消息失敗")
        await interaction.followup.send("❌ 操作失敗，請稍後重試或聯絡管理員。", ephemeral=True)
        await bot_logging.send_log(f"❌ 放置 Tag 偏好設置消息失敗: {e}", "ERROR")
        return

    try:
        await interaction.followup.send(
            f"✅ Tag 偏好設置消息已成功放置在 {target_channel.mention}。",
            ephemeral=True
        )
    except discord.HTTPException:
        # 消息已放置，回覆失敗不代表設置失敗。
        bot_logging.logger.warning("無法回覆 Tag 偏好設置結果", exc_info=True)
    log_msg = f"✅ 管理員 {interaction.user.name} (ID: {interaction.user.id}) 在頻道 {target_channel.name} 放置了 Tag 偏好設置消息。"
    await bot_logging.send_log(log_msg, "SUCCESS")
