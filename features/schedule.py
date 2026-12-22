"""課表指令與每日課表推送。"""

import asyncio
from datetime import datetime, timedelta, timezone, time as dt_time

import discord
from discord import app_commands
from discord.ext import tasks
from mysql.connector import Error

import bot_logging
import config
import database
import schedule_store as schedule_results
from client import bot
from formatting import embed_field_value
from schedule_store import ScheduleStore
from tutoring_store import DatabaseUnavailable


schedule_store = ScheduleStore(database.get_db_connection)


def format_lesson_time(value):
    """MariaDB TIME 欄位回傳 timedelta（例如 9:00:00），顯示時去掉秒。"""
    text = str(value)
    return text.rsplit(':', 1)[0] if text.count(':') >= 2 else text


def build_lesson_embeds(lessons, *, title, color, empty_text):
    """建立課表 Embed；超過 Discord 的欄位數或總字數上限時分成多個。"""
    embed = discord.Embed(title=title, color=color)
    embeds = [embed]
    if not lessons:
        embed.description = empty_text
    for lesson in lessons:
        name = (f"⏰ {format_lesson_time(lesson['stime'])}~{format_lesson_time(lesson['etime'])} "
                f"{lesson['title']}")[:256]
        value = embed_field_value(f"**知識分享者:** {lesson['teacher']}\n**內容:** {lesson['description']}")
        # 上限為 25 欄與 6000 字；預留空間給頁尾。
        if len(embed.fields) == 25 or len(embed) + len(name) + len(value) > 5900:
            embed = discord.Embed(title=title, color=color)
            embeds.append(embed)
        embed.add_field(name=name, value=value, inline=False)
    return embeds


# 每日早上 10 點傳送今日課表
@tasks.loop(time=dt_time(hour=10, minute=0, tzinfo=timezone(timedelta(hours=8))))
async def send_daily_schedule():
    """每天早上 10 點傳送今日課表"""
    try:
        # 使用 UTC+8 日期查詢當日課表
        tz = timezone(timedelta(hours=8))
        now = datetime.now(tz)

        # 取得課表頻道
        schedule_channel = bot.get_channel(config.DAILY_SCHEDULE_CHANNEL_ID)
        if not schedule_channel:
            await bot_logging.send_log(f"⚠️ 找不到課表頻道 (ID: {config.DAILY_SCHEDULE_CHANNEL_ID})", "WARNING")
            return

        # 查詢今日課表
        today_str = now.strftime("%Y-%m-%d")
        try:
            lessons = await asyncio.to_thread(schedule_store.list_lessons, today_str)
        except DatabaseUnavailable:
            await bot_logging.send_log("⚠️ 無法連接資料庫進行課表查詢", "WARNING")
            return
        except Error as e:
            bot_logging.logger.exception("查詢今日課表失敗")
            await bot_logging.send_log(f"❌ 查詢課表失敗: {e}", "ERROR")
            return

        for embed in build_lesson_embeds(
                lessons, title=f"📅 今日課表 ({today_str})", color=discord.Color.green(),
                empty_text="今天沒有安排任何課程喔！"):
            embed.set_footer(text=f"生成時間：{now.strftime('%H:%M')}")
            await schedule_channel.send(embed=embed)
        await bot_logging.send_log(f"✅ 已於 {now.strftime('%Y-%m-%d %H:%M')} 傳送今日課表到頻道", "SUCCESS")

    except Exception as e:
        bot_logging.logger.exception("傳送每日課表失敗")
        await bot_logging.send_log(f"❌ 傳送每日課表時出錯: {e}", "ERROR")


@send_daily_schedule.before_loop
async def before_send_daily_schedule():
    """在啟動後台任務前等待 bot 完全就緒"""
    await bot.wait_until_ready()


# --- 斜線指令定義 ---

async def report_schedule_db_error(interaction, action, error, *, connect_action=None):
    """記錄課表資料庫錯誤，只回覆使用者一般性訊息（呼叫前必須已 defer）。"""
    if isinstance(error, DatabaseUnavailable):
        await interaction.followup.send("❌ 無法連接資料庫，請稍後重試。", ephemeral=True)
        await bot_logging.send_log(f"❌ 無法連接資料庫以{connect_action or action} (使用者: {interaction.user.name})", "ERROR")
        return
    bot_logging.logger.error("%s失敗", action, exc_info=error)
    await interaction.followup.send(f"❌ {action}失敗，請稍後重試。", ephemeral=True)
    await bot_logging.send_log(f"❌ {action}失敗: {error}", "ERROR")


def lesson_choice(lesson):
    """同時段課程的選項；換行與過長的內容會縮短。"""
    title = " ".join((lesson['title'] or '（無標題）').split())[:50]
    description = " ".join((lesson['description'] or '').split())[:40]
    end = "未設定" if lesson['etime'] is None else str(lesson['etime'])
    if end.endswith(':00'):  # 秒數不為零時保留，才能分辨只差秒數的舊課。
        end = format_lesson_time(end)
    return f"• 編號 `{lesson['id']}`：「{title}」結束時間 {end}，內容：{description or '無'}"


def schedule_refusal(status, verb, date, stime, lessons=None):
    """修改／取消被拒絕時的回覆，為一或多則訊息。"""
    if status == schedule_results.AMBIGUOUS:
        messages = [f"❌ 在 {date} {stime} 有多堂課程，尚未{verb}任何課程。請在 `lesson_id` 填入編號，指定其中一堂："]
        for choice in map(lesson_choice, lessons):
            # 每則上限 2000 字；分則發送，不省略任何編號。
            if len(messages[-1]) + 1 + len(choice) > 2000:
                messages.append(choice)
            else:
                messages[-1] += f"\n{choice}"
        return messages
    if status == schedule_results.NOT_OWNER:
        return [f"❌ 您只能{verb}自己的課程。"]
    if status == schedule_results.OWNER_MISSING:
        return [f"❌ 此時段有尚未登記擁有者 ID 的舊課程，請聯絡管理員回填後再{verb}。"]
    return [f"❌ 在 {date} {stime} 沒有找到課程。"]


# 課表指令群組
schedule_group = app_commands.Group(name="schedule", description="課表相關功能")

@schedule_group.command(name="add", description="新增一堂課至課表")
@app_commands.describe(
    date="課程日期 (格式：YYYY-MM-DD)",
    stime="課程時間 (格式：HH:MM)",
    etime="課程結束時間 (格式：HH:MM)",
    title="課程標題",
    description="課程內容的詳細說明"
)
async def add_class(interaction: discord.Interaction, date: str, stime: str, etime: str, title: str, description: str):
    if interaction.guild is None:
        await interaction.response.send_message("❌ 請在伺服器中使用此指令。", ephemeral=True)
        return
    # 簡易的權限檢查，只允許有 "鎮民" 角色的使用者操作
    if not any(role.name == '鎮民' for role in interaction.user.roles):
        await interaction.response.send_message("抱歉，只有鎮民才能新增課程。", ephemeral=True)
        await bot_logging.send_log(f"❌ 使用者 {interaction.user.name} (ID: {interaction.user.id}) 試圖新增課程但權限不足", "WARNING")
        return

    try:
        # 驗證日期與時間格式
        datetime.strptime(date, "%Y-%m-%d")
        datetime.strptime(stime, "%H:%M")
        datetime.strptime(etime, "%H:%M")
    except ValueError:
        await interaction.response.send_message("日期或時間格式錯誤！請使用 `YYYY-MM-DD` 和 `HH:MM` 格式。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        status = await asyncio.to_thread(
            schedule_store.add_lesson, date, stime, etime, title, description,
            interaction.user.id, interaction.user.display_name,
        )
    except Error as e:
        await report_schedule_db_error(interaction, "新增課程", e)
        return
    if status == schedule_results.DUPLICATE:
        await interaction.followup.send("❌ 此課程已存在，請勿重複新增。", ephemeral=True)
        return

    await interaction.followup.send(f"✅ 課程 **{title}** 已成功新增至 **{date}** {stime}-{etime} 的課表。", ephemeral=True)
    log_msg = f"✅ {interaction.user.display_name} (ID: {interaction.user.id}) 新增了課程：{date} {stime}-{etime} - {title}"
    await bot_logging.send_log(log_msg, "SUCCESS")

@schedule_group.command(name="today", description="查詢今日課表")
async def today_schedule(interaction: discord.Interaction):
    await interaction.response.defer()
    # 使用 UTC+8 時區
    tz = timezone(timedelta(hours=8))
    today_str = datetime.now(tz).strftime("%Y-%m-%d")

    try:
        lessons = await asyncio.to_thread(schedule_store.list_lessons, today_str)
    except Error as e:
        await report_schedule_db_error(interaction, "查詢課表", e, connect_action="查詢今日課表")
        return

    for embed in build_lesson_embeds(
            lessons, title=f"📅 今日課表 ({today_str})", color=discord.Color.green(),
            empty_text="今天沒有安排任何課程喔！"):
        await interaction.followup.send(embed=embed)
    await bot_logging.send_log(f"✅ {interaction.user.name} (ID: {interaction.user.id}) 查詢了今日課表", "SUCCESS")

@schedule_group.command(name="view", description="查詢指定日期的課表")
@app_commands.describe(date="要查詢的日期 (格式：YYYY-MM-DD)")
async def view_schedule(interaction: discord.Interaction, date: str):
    await interaction.response.defer()
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        await interaction.followup.send("日期格式錯誤！請使用 `YYYY-MM-DD` 格式。", ephemeral=True)
        return

    try:
        lessons = await asyncio.to_thread(schedule_store.list_lessons, date)
    except Error as e:
        await report_schedule_db_error(interaction, "查詢課表", e)
        return

    for embed in build_lesson_embeds(
            lessons, title=f"📅 {date} 課表", color=discord.Color.blue(),
            empty_text=f"在 {date} 沒有安排任何課程。"):
        await interaction.followup.send(embed=embed)
    await bot_logging.send_log(f"✅ {interaction.user.name} (ID: {interaction.user.id}) 查詢了 {date} 的課表", "SUCCESS")

@schedule_group.command(name="edit", description="修改一堂課的資訊")
@app_commands.describe(
    date="課程日期 (格式：YYYY-MM-DD)",
    stime="課程開始時間 (格式：HH:MM)",
    new_date="新的課程日期 (格式：YYYY-MM-DD，留空則不改)",
    new_stime="新的課程開始時間 (格式：HH:MM，留空則不改)",
    new_etime="新的課程結束時間 (格式：HH:MM，留空則不改)",
    new_title="新的課程標題 (留空則不改)",
    new_description="新的課程內容說明 (留空則不改)",
    lesson_id="要修改的課程編號 (同一時段有多堂課時，依回覆的清單填寫)"
)
async def edit_class(interaction: discord.Interaction, date: str, stime: str,
                     new_date: str = None, new_stime: str = None, new_etime: str = None,
                     new_title: str = None, new_description: str = None,
                     lesson_id: int = None):
    if interaction.guild is None:
        await interaction.response.send_message("❌ 請在伺服器中使用此指令。", ephemeral=True)
        return
    # 權限檢查
    if not any(role.name == '鎮民' for role in interaction.user.roles):
        await interaction.response.send_message("抱歉，只有鎮民才能修改課程。", ephemeral=True)
        await bot_logging.send_log(f"❌ 使用者 {interaction.user.name} (ID: {interaction.user.id}) 試圖修改課程但權限不足", "WARNING")
        return

    try:
        # 驗證原始日期與時間格式
        datetime.strptime(date, "%Y-%m-%d")
        datetime.strptime(stime, "%H:%M")

        # 驗證新的日期與時間格式（如果提供）
        if new_date:
            datetime.strptime(new_date, "%Y-%m-%d")
        if new_stime:
            datetime.strptime(new_stime, "%H:%M")
        if new_etime:
            datetime.strptime(new_etime, "%H:%M")
    except ValueError:
        await interaction.response.send_message("日期或時間格式錯誤！請使用 `YYYY-MM-DD` 和 `HH:MM` 格式。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        status, lessons = await asyncio.to_thread(
            schedule_store.edit_lesson, date, stime, interaction.user.id,
            new_date=new_date, new_stime=new_stime, new_etime=new_etime,
            new_title=new_title, new_description=new_description, lesson_id=lesson_id,
        )
    except Error as e:
        await report_schedule_db_error(interaction, "修改課程", e)
        return
    if status == schedule_results.CONFLICT:
        await interaction.followup.send("❌ 修改後的課程與其他課程衝突，請檢查時間。", ephemeral=True)
        return
    if status != schedule_results.OK:
        for message in schedule_refusal(status, "修改", date, stime, lessons):
            await interaction.followup.send(message, ephemeral=True)
        return
    course = lessons[0]

    # 構建修改摘要
    changes = []
    if new_date and new_date != date:
        changes.append(f"日期：{date} → {new_date}")
    if new_stime and new_stime != stime:
        changes.append(f"開始時間：{stime} → {new_stime}")
    if new_etime:
        changes.append(f"結束時間：{course['etime']} → {new_etime}")
    if new_title:
        changes.append(f"標題：{course['title']} → {new_title}")
    if new_description:
        changes.append(f"描述已更新")

    change_summary = "\n".join(changes) if changes else "沒有進行任何修改"

    await interaction.followup.send(
        f"✅ 課程 **{course['title']}** 已成功修改。\n\n修改內容：\n{change_summary}",
        ephemeral=True
    )
    log_msg = f"✅ {interaction.user.display_name} (ID: {interaction.user.id}) 修改了課程 (ID: {course['id']})：\n{change_summary}"
    await bot_logging.send_log(log_msg, "SUCCESS")


@schedule_group.command(name="cancel", description="取消一堂課")
@app_commands.describe(
    date="課程日期 (格式：YYYY-MM-DD)",
    time="課程時間 (格式：HH:MM)",
    lesson_id="要取消的課程編號 (同一時段有多堂課時，依回覆的清單填寫)"
)
async def cancel_class(interaction: discord.Interaction, date: str, time: str,
                       lesson_id: int = None):
    if interaction.guild is None:
        await interaction.response.send_message("❌ 請在伺服器中使用此指令。", ephemeral=True)
        return
    # 權限檢查
    if not any(role.name == '鎮民' for role in interaction.user.roles):
        await interaction.response.send_message("抱歉，只有鎮民才能取消課程。", ephemeral=True)
        await bot_logging.send_log(f"❌ 使用者 {interaction.user.name} (ID: {interaction.user.id}) 試圖取消課程但權限不足", "WARNING")
        return

    try:
        datetime.strptime(date, "%Y-%m-%d")
        datetime.strptime(time, "%H:%M")
    except ValueError:
        await interaction.response.send_message("日期或時間格式錯誤！請使用 `YYYY-MM-DD` 和 `HH:MM` 格式。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        status, lessons = await asyncio.to_thread(
            schedule_store.cancel_lesson, date, time, interaction.user.id, lesson_id=lesson_id
        )
    except Error as e:
        await report_schedule_db_error(interaction, "取消課程", e)
        return
    if status != schedule_results.OK:
        for message in schedule_refusal(status, "取消", date, time, lessons):
            await interaction.followup.send(message, ephemeral=True)
        return
    course = lessons[0]

    await interaction.followup.send(
        f"✅ 課程 **{course['title']}** (於 {date} {time}) 已成功取消。",
        ephemeral=True
    )
    log_msg = f"✅ {interaction.user.display_name} (ID: {interaction.user.id}) 取消了課程 (ID: {course['id']})：{date} {time} - {course['title']}"
    await bot_logging.send_log(log_msg, "SUCCESS")

bot.tree.add_command(schedule_group)
