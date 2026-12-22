"""站務申請與匿名檢舉。"""

import asyncio
from datetime import datetime, timezone
from typing import List, Optional

import aiohttp
import discord
from discord import ui

import bot_logging
import config
from client import bot
from formatting import embed_field_value

# discord.py 不會包裝連線中斷與逾時的例外。
CONNECTION_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError, OSError)


# 檢舉文件確認按鈕 View
class ConfirmReportView(ui.View):
    def __init__(self, report_data: dict):
        super().__init__(timeout=600)  # 10 分鐘逾時
        self.report_data = report_data

    @ui.button(label="📎 新增附件並提交", style=discord.ButtonStyle.primary, custom_id="add_attachments_submit")
    async def add_attachments(self, interaction: discord.Interaction, button: ui.Button):
        """開啟檔案上傳對話"""
        await interaction.response.send_modal(AttachmentUploadModal(report_data=self.report_data))
        self.stop()

    @ui.button(label="✅ 直接提交 (無附件)", style=discord.ButtonStyle.success, custom_id="direct_submit")
    async def direct_submit(self, interaction: discord.Interaction, button: ui.Button):
        """直接提交檢舉，不附加檔案"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        await dispatch_anonymous_report(
            interaction=interaction,
            target_user=self.report_data["target_user"],
            reason=self.report_data["reason"],
            additional_context=self.report_data.get("additional_context"),
            attachments=[]
        )
        self.stop()


# 2. 站務申請系統流程
# 2.1 申請類型選擇 Select 菜單
class ApplicationTypeSelect(ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label="身分轉換申請（未成年 → 已滿18歲）", value="identity_change", emoji="🆔"),
            discord.SelectOption(label="權限異動申請", value="permission_change", emoji="🔐"),
            discord.SelectOption(label="技術或制度問題回報", value="tech_issue", emoji="🔧"),
            discord.SelectOption(label="聯繫小志工團隊", value="volunteer_contact", emoji="👥"),
            discord.SelectOption(label="匿名檢舉", value="anonymous_report", emoji="⚠️"),
        ]
        super().__init__(
            placeholder="請選擇申請類型...",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="application_type_select"
        )

    async def callback(self, interaction: discord.Interaction):
        app_type = self.values[0]

        if app_type == "identity_change":
            await interaction.response.send_modal(IdentityChangeModal())
        elif app_type == "permission_change":
            await interaction.response.send_modal(PermissionChangeModal())
        elif app_type == "tech_issue":
            await interaction.response.send_modal(TechIssueModal())
        elif app_type == "volunteer_contact":
            await interaction.response.send_modal(VolunteerContactModal())
        elif app_type == "anonymous_report":
            await interaction.response.send_modal(AnonymousReportModal())

class ApplicationTypeView(ui.View):
    def __init__(self):
        super().__init__(timeout=300)
        self.add_item(ApplicationTypeSelect())

# 2.2 身分轉換申請 Modal
class IdentityChangeModal(ui.Modal):
    def __init__(self):
        super().__init__(title="🆔 身分轉換申請")

        self.discord_id_input = ui.TextInput(
            label="Discord ID",
            placeholder="輸入您的 Discord ID（右鍵複製個人資料中的ID）",
            required=True,
            max_length=1024
        )
        self.add_item(self.discord_id_input)

        self.age_confirm_input = ui.TextInput(
            label="確認聲明（請輸入「我確認已年滿 18 歲」以表同意）",
            placeholder="我確認已年滿 18 歲，並理解若虛假申報，將永久失去微光鎮參與資格。",
            required=True,
            max_length=1024
        )
        self.add_item(self.age_confirm_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        confirmation = self.age_confirm_input.value
        if "確認" not in confirmation and "同意" not in confirmation and "已滿" not in confirmation:
            await interaction.response.send_message(
                "❌ 您必須同意年齡聲明才能提交申請。",
                ephemeral=True
            )
            return

        app_data = {
            "type": "identity_change",
            "discord_id": self.discord_id_input.value,
            "is_anonymous": False,
            "current_roles": "未來由系統自動抓取"
        }

        await dispatch_official_application(interaction, app_data)

# 2.3 權限異動申請 Modal
class PermissionChangeModal(ui.Modal):
    def __init__(self):
        super().__init__(title="🔐 權限異動申請")

        self.discord_id_input = ui.TextInput(
            label="Discord ID",
            placeholder="輸入您的 Discord ID",
            required=True,
            max_length=1024
        )
        self.add_item(self.discord_id_input)

        self.reason_input = ui.TextInput(
            label="申請原因/說明",
            style=discord.TextStyle.paragraph,
            placeholder="請詳細說明需要權限異動的原因...",
            required=True,
            max_length=1024
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        app_data = {
            "type": "permission_change",
            "discord_id": self.discord_id_input.value,
            "reason": self.reason_input.value,
            "is_anonymous": False
        }

        await dispatch_official_application(interaction, app_data)

# 2.4 技術或制度問題回報 Modal
class TechIssueModal(ui.Modal):
    def __init__(self):
        super().__init__(title="🔧 技術或制度問題回報")

        self.discord_id_input = ui.TextInput(
            label="Discord ID (選填)",
            placeholder="輸入您的 Discord ID（若想匿名則可不填）",
            required=False,
            max_length=1024
        )
        self.add_item(self.discord_id_input)

        self.issue_input = ui.TextInput(
            label="問題說明",
            style=discord.TextStyle.paragraph,
            placeholder="請詳細描述遇到的技術或制度問題...",
            required=True,
            max_length=1024
        )
        self.add_item(self.issue_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        app_data = {
            "type": "tech_issue",
            "discord_id": self.discord_id_input.value.strip() or "匿名",
            "issue": self.issue_input.value,
            "is_anonymous": not self.discord_id_input.value.strip() or self.discord_id_input.value.strip() == "匿名"
        }

        await dispatch_official_application(interaction, app_data)

# 2.5 聯繫小志工團隊 Modal
class VolunteerContactModal(ui.Modal):
    def __init__(self):
        super().__init__(title="👥 聯繫小志工團隊")

        self.discord_id_input = ui.TextInput(
            label="Discord ID (選填)",
            placeholder="輸入您的 Discord ID（若想匿名則可不填）",
            required=False,
            max_length=1024
        )
        self.add_item(self.discord_id_input)

        self.content_input = ui.TextInput(
            label="企畫內容與說明",
            style=discord.TextStyle.paragraph,
            placeholder="請放上企畫內容、推廣理由、想合作的內容、時間長短等詳細資訊...",
            required=True,
            max_length=1024
        )
        self.add_item(self.content_input)

        self.document_link_input = ui.TextInput(
            label="文件超連結 (選填)",
            style=discord.TextStyle.paragraph,
            placeholder="可貼上相關文件的超連結...",
            required=False,
            max_length=1024
        )
        self.add_item(self.document_link_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        app_data = {
            "type": "volunteer_contact",
            "discord_id": self.discord_id_input.value.strip() or "匿名",
            "content": self.content_input.value,
            "document_link": self.document_link_input.value,
            "is_anonymous": not self.discord_id_input.value.strip() or self.discord_id_input.value.strip() == "匿名"
        }

        await dispatch_official_application(interaction, app_data)

# 2.6 匿名檢舉 Modal (升級版)
class AnonymousReportModal(ui.Modal):
    def __init__(self):
        super().__init__(title="⚠️ 匿名檢舉")

        self.target_user_input = ui.TextInput(
            label="檢舉對象的使用者名稱或ID",
            placeholder="請輸入對方的暱稱或 Discord ID",
            required=True,
            max_length=1024
        )
        self.add_item(self.target_user_input)

        self.reason_input = ui.TextInput(
            label="事由",
            style=discord.TextStyle.paragraph,
            placeholder="請詳細說明事發經過...",
            required=True,
            max_length=1024
        )
        self.add_item(self.reason_input)

        self.additional_context_input = ui.TextInput(
            label="補充說明 / 證據連結 (選填)",
            style=discord.TextStyle.paragraph,
            placeholder="可貼上圖片連結、訊息連結或補充資訊",
            required=False,
            max_length=1024
        )
        self.add_item(self.additional_context_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        report_data = {
            "type": "anonymous_report",
            "target_user": self.target_user_input.value,
            "reason": self.reason_input.value,
            "additional_context": self.additional_context_input.value
        }

        await interaction.response.send_message(
            "檢舉資訊已確認。請選擇是否新增檔案證據：",
            view=ConfirmReportView(report_data=report_data),
            ephemeral=True
        )


# 檔案上傳對話 Modal
class AttachmentUploadModal(ui.Modal):
    def __init__(self, report_data: dict):
        super().__init__(title="上傳檢舉證據")
        self.report_data = report_data

        self.note_input = ui.TextInput(
            label="附件說明 (選填)",
            style=discord.TextStyle.paragraph,
            placeholder="請說明這些附件代表的內容\n附件說明的內容可不打，提交後機器人會私訊您，請在私訊框中提交附件",
            required=False,
            max_length=1024
        )
        self.add_item(self.note_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)

        # 提示使用者開啟 DM 上傳檔案
        try:
            dm_channel = await interaction.user.create_dm()
            await dm_channel.send(
                "👋 請在此 DM 中回覆並附上檔案。\n"
                "點擊訊息框旁的「➕」按鈕，選擇「上傳檔案」來附加圖片或其他檔案。\n"
                "完成後傳送訊息即可，系統會自動將您的檢舉送出。\n\n"
                "⏱️ 請在 10 分鐘內完成上傳。\n"
                "請一次上傳完畢所有附件，並在同一則訊息中傳送。\n"
                "如檔案太多請分兩次檢舉"
            )
        except discord.HTTPException:
            await interaction.followup.send(
                "❌ 無法傳送私訊給您。請先開啟伺服器中其他成員的 DM，或檢查隱私設定。",
                ephemeral=True
            )
            return

        def check(msg: discord.Message) -> bool:
            return (msg.author == interaction.user and
                    msg.channel.type == discord.ChannelType.private and
                    len(msg.attachments) > 0)

        try:
            message = await bot.wait_for("message", check=check, timeout=600)
            attachments = message.attachments
        except asyncio.TimeoutError:
            try:
                await dm_channel.send("⏱️ 上傳超時，檢舉已取消。若需重新檢舉請使用 `/apply` → 匿名檢舉。")
            except discord.HTTPException:
                bot_logging.logger.warning("無法發送附件上傳逾時通知", exc_info=True)
            await interaction.followup.send("⏱️ 上傳超時，已取消檢舉。", ephemeral=True)
            return

        additional_context = self.report_data.get("additional_context", "")
        if self.note_input.value:
            if additional_context:
                additional_context += f"\n附件說明：{self.note_input.value}"
            else:
                additional_context = f"附件說明：{self.note_input.value}"

        delivered = await dispatch_anonymous_report(
            interaction=interaction,
            target_user=self.report_data["target_user"],
            reason=self.report_data["reason"],
            additional_context=additional_context,
            attachments=list(attachments)
        )

        try:
            if delivered:
                await dm_channel.send("✅ 您的檢舉已送出，感謝您的回報！")
            elif delivered is None:
                await dm_channel.send("⚠️ 無法確認您的檢舉是否送達，請先詢問管理員，不要重複送出。")
            else:
                await dm_channel.send("❌ 您的檢舉未送出，請稍後重試或直接聯絡管理員。若伺服器中有回覆訊息，可查看原因。")
        except (discord.HTTPException, *CONNECTION_ERRORS) as e:
            bot_logging.logger.warning("無法發送檢舉提交私訊確認（%s）", _error_summary(e))



async def get_user_display_name(bot: discord.Client, user_id_str: str) -> str:
    """將 Discord ID 轉換為用戶名稱。若無法獲取則返回 ID。"""
    if user_id_str == "匿名":
        return "匿名提交"

    try:
        user_id = int(user_id_str)
        user = await bot.fetch_user(user_id)
        if user:
            return f"{user.name}（ID: {user_id}）"
        else:
            return f"未知用戶（ID: {user_id}）"
    except (ValueError, discord.HTTPException, *CONNECTION_ERRORS):
        return f"ID: {user_id_str}"


def _error_summary(error: Exception) -> str:
    """只取錯誤代碼或類型；錯誤原文與堆疊可能帶有使用者填寫的內容。"""
    if isinstance(error, discord.HTTPException):
        return f"HTTP {error.status}，錯誤代碼 {error.code}"
    return type(error).__name__


async def _reply_result(interaction: discord.Interaction, content: str) -> None:
    """回覆處理結果。回覆失敗（例如互動過期或斷線）不影響已確定的結果與後續處理。"""
    try:
        await interaction.followup.send(content, ephemeral=True)
    except (discord.HTTPException, *CONNECTION_ERRORS) as e:
        bot_logging.logger.warning("無法回覆申請或檢舉結果（%s）", _error_summary(e))


async def _send_to_admins(interaction: discord.Interaction, admin_channel, kind: str, log_name: str,
                          **message) -> Optional[bool]:
    """送至管理員頻道。已送達回傳 True，未送出 False，無法確認 None；後兩者會回覆並記錄。"""
    try:
        await admin_channel.send(**message)
        return True
    except (discord.HTTPException, *CONNECTION_ERRORS) as e:
        # 連線中斷或 Discord 伺服器錯誤時，訊息可能已經送達。
        refused = isinstance(e, discord.HTTPException) and not isinstance(e, discord.DiscordServerError)
        error = _error_summary(e)
    if refused:
        await _reply_result(interaction, f"❌ {kind}未送出：無法傳送至管理員頻道，請稍後重試或直接聯絡管理員。")
        await bot_logging.send_log(f"❌ {log_name}無法送達管理員頻道：{error}", "ERROR")
        return False
    await _reply_result(interaction, f"⚠️ 無法確認{kind}是否送達，請先詢問管理員，不要重複送出。")
    await bot_logging.send_log(f"⚠️ 無法確認{log_name}是否送達管理員頻道：{error}", "ERROR")
    return None


async def dispatch_official_application(
    interaction: discord.Interaction,
    app_data: dict
) -> None:
    """將站務申請送至管理員頻道。根據申請類型顯示不同的 Embed。"""
    await interaction.response.defer(ephemeral=True, thinking=True)
    admin_channel_id = config.ADMIN_CHANNEL_ID
    if not admin_channel_id:
        await interaction.followup.send("錯誤：未設定管理員頻道ID，請聯絡管理員。", ephemeral=True)
        return

    admin_channel = bot.get_channel(int(admin_channel_id))
    if not admin_channel:
        await interaction.followup.send("錯誤：找不到管理員頻道，請聯絡管理員。", ephemeral=True)
        return

    app_type = app_data.get("type")
    is_anonymous = app_data.get("is_anonymous", False)

    # 獲取用戶顯示名稱
    discord_id_display = await get_user_display_name(bot, app_data.get("discord_id", ""))

    # 根據申請類型生成不同的 Embed
    if app_type == "identity_change":
        embed = discord.Embed(
            title="🆔 身分轉換申請",
            color=discord.Color.blurple()
        )
        embed.add_field(name="申請人", value=embed_field_value(discord_id_display), inline=False)
        embed.add_field(name="申請事由", value="年齡身分轉換（未成年 → 已滿 18）", inline=False)
        embed.add_field(name="聲明", value="申請人已確認聲明內容", inline=False)

    elif app_type == "permission_change":
        embed = discord.Embed(
            title="🔐 權限異動申請",
            color=discord.Color.green()
        )
        embed.add_field(name="申請人", value=embed_field_value(discord_id_display), inline=False)
        embed.add_field(name="申請原因", value=embed_field_value(app_data.get("reason")), inline=False)

    elif app_type == "tech_issue":
        embed = discord.Embed(
            title="🔧 技術或制度問題回報",
            color=discord.Color.gold()
        )
        # 如果有 discord_id 且不是空字符串，顯示用戶名稱
        if app_data.get("discord_id"):
            embed.add_field(name="回報人", value=embed_field_value(discord_id_display), inline=False)
        embed.add_field(name="問題說明", value=embed_field_value(app_data.get("issue")), inline=False)

    elif app_type == "volunteer_contact":
        embed = discord.Embed(
            title="👥 聯繫小志工團隊",
            color=discord.Color.purple()
        )
        # 如果有 discord_id 且不是空字符串，顯示用戶名稱
        if app_data.get("discord_id"):
            embed.add_field(name="聯繫人", value=embed_field_value(discord_id_display), inline=False)
        embed.add_field(name="企畫內容與說明", value=embed_field_value(app_data.get("content")), inline=False)
        if app_data.get("document_link"):
            embed.add_field(name="文件超連結", value=embed_field_value(app_data.get("document_link")), inline=False)

    else:
        # 不應該執行到這裡，但為了安全起見
        embed = discord.Embed(title="站務申請", color=discord.Color.default())

    # 身分與權限申請以實際送出者為準，表單內的 ID 可能是別人的。
    submitter_note = ""
    if app_type in ("identity_change", "permission_change"):
        submitter = f"<@{interaction.user.id}>（ID: {interaction.user.id}）"
        if str(app_data.get("discord_id", "")).strip() != str(interaction.user.id):
            submitter += "\n⚠️ 與填寫的 Discord ID 不同，請先確認身分。"
        embed.insert_field_at(1, name="實際送出者", value=submitter, inline=False)
        submitter_note = f"，實際送出者 ID：{interaction.user.id}"

    # 添加匿名標籤
    if is_anonymous:
        embed.add_field(name="提交方式", value="✅ 匿名提交", inline=False)
    else:
        embed.add_field(name="提交方式", value="❌ 非匿名提交", inline=False)

    embed.set_footer(text="📨 微光鎮｜站務申請與回報系統")
    embed.timestamp = datetime.now(timezone.utc)

    # 申請可能是匿名的，未送達的日誌不記錄送出者。
    if not await _send_to_admins(interaction, admin_channel, "申請", f"站務申請（{app_type}）", embed=embed):
        return
    await _reply_result(interaction, "✅ 您的申請已成功提交，感謝您的支持！")
    log_msg = f"✅ 收到一則站務申請：{app_type}，提交方式：{'匿名' if is_anonymous else '非匿名'}，提交人：{discord_id_display}{submitter_note}"
    await bot_logging.send_log(log_msg, "SUCCESS")


async def dispatch_anonymous_report(
    interaction: discord.Interaction,
    target_user: str,
    reason: str,
    additional_context: Optional[str] = None,
    attachments: Optional[List[discord.Attachment]] = None
) -> Optional[bool]:
    """將匿名檢舉送至管理員頻道，並處理附件下載。回傳值同 _send_to_admins。"""
    admin_channel_id = config.ADMIN_CHANNEL_ID
    if not admin_channel_id:
        await _reply_result(interaction, "❌ 檢舉未送出：未設定管理員頻道ID，請聯絡管理員。")
        return False

    admin_channel = bot.get_channel(int(admin_channel_id))
    if not admin_channel:
        await _reply_result(interaction, "❌ 檢舉未送出：找不到管理員頻道，請聯絡管理員。")
        return False

    # 嘗試將檢舉對象轉換為用戶名稱
    target_user_display = await get_user_display_name(bot, target_user)

    embed = discord.Embed(
        title="⚠️ 收到新的匿名檢舉",
        color=discord.Color.orange()
    )
    embed.add_field(name="檢舉對象", value=embed_field_value(target_user_display), inline=False)
    embed.add_field(name="事由", value=embed_field_value(reason), inline=False)

    evidence_lines = []
    if additional_context:
        evidence_lines.append(additional_context)
    if attachments:
        evidence_lines.append(f"附件數量：{len(attachments)}")

    embed.add_field(name="證據/補充", value=embed_field_value("\n".join(evidence_lines) if evidence_lines else "無提供"), inline=False)
    embed.set_footer(text="此為匿名檢舉，請管理員謹慎處理。")

    files_to_forward = []
    for attachment in attachments or []:
        try:
            files_to_forward.append(await attachment.to_file())
        except (discord.HTTPException, *CONNECTION_ERRORS) as fetch_error:
            await _reply_result(
                interaction,
                f"❌ 檢舉未送出：無法取得附件 `{attachment.filename}`，請稍後重試或改以其他方式提供。\n錯誤：{str(fetch_error) or type(fetch_error).__name__}"
            )
            return False

    send_kwargs = {"embed": embed}
    if files_to_forward:
        send_kwargs["files"] = files_to_forward

    delivered = await _send_to_admins(interaction, admin_channel, "檢舉", "匿名檢舉", **send_kwargs)
    if not delivered:
        return delivered
    await _reply_result(interaction, "您的檢舉已匿名送出，管理團隊將會進行處理，感謝您的回報。")
    # 日誌不記錄對象，也不記錄誰開啟 /apply，避免由時間推測檢舉人。
    log_msg = f"⚠️ 收到一則匿名檢舉，附件數量：{len(files_to_forward)}"
    await bot_logging.send_log(log_msg, "WARNING")
    return True


# 2. 匿名檢舉指令
@bot.tree.command(name="apply", description="📨 微光鎮｜站務申請與回報系統")
async def official_application(interaction: discord.Interaction):
    """開啟站務申請系統，允許使用者選擇申請類型"""
    await interaction.response.send_message(
        "👋 歡迎使用微光鎮站務申請與回報系統\n\n"
        "請選擇您的申請類型：",
        view=ApplicationTypeView(),
        ephemeral=True
    )
    await bot_logging.send_log("📝 有使用者開啟了站務申請系統", "INFO")
