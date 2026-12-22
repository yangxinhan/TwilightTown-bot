"""指令使用指南。"""

import discord

import bot_logging
from client import bot


# 3. 指令使用指南
@bot.tree.command(name="rules", description="顯示微光鎮所有指令的使用方式")
async def rules(interaction: discord.Interaction):
    embed = discord.Embed(
        title="微光鎮指令使用指南",
        description="以下是本伺服器提供的所有指令及其使用方式。",
        color=discord.Color.gold()
    )

    # 課表相關指令
    embed.add_field(
        name="課表指令群組 (`/schedule`)",
        value=(
            "• **`/schedule add`**\n"
            "  新增一堂課至課表。需要提供課程日期 (YYYY-MM-DD)、時間 (HH:MM)、標題、描述。\n\n"
            "• **`/schedule today`**\n"
            "  查詢今日的課表。\n\n"
            "• **`/schedule view`**\n"
            "  查詢指定日期的課表。需要提供日期 (YYYY-MM-DD)。\n\n"
            "• **`/schedule cancel`**\n"
            "  取消一堂課。只能取消自己的課程，需要提供日期和時間；同一時段有多堂時再加上標題。\n\n"
            "• **`/schedule edit`**\n"
            "  編輯一堂課。只能編輯自己的課程，需要提供日期和時間。可選提供新的日期、時間、標題、描述進行修改；同一時段有多堂時再加上標題。"
        ),
        inline=False
    )

    # 輔導相關指令
    embed.add_field(
        name="🎓 一對一輔導 (`/apply-tutoring`)",
        value=(
            "申請一對一線上輔導。執行後會彈出申請表，填寫內容包括：\n"
            "• 想請教的主題\n"
            "• 希望的鎮民 (選填)\n"
            "• 可配合的時段\n"
            "• 同意錄音/陪同條款\n\n"
            "提交後鎮民可接單或婉拒，接單時會建立臨時私人討論頻道。"
        ),
        inline=False
    )

    # 檢舉相關指令
    embed.add_field(
        name="📨 站務申請與回報系統 (`/apply`)",
        value=(
            "微光鎮的統一申請與回報平台。執行後會彈出選單，可選擇以下申請類型：\n\n"
            "🆔 **身分轉換申請**（未成年 → 已滿18歲）\n"
            "   • 需提供 Discord ID 並確認年齡聲明\n\n"
            "🔐 **權限異動申請**\n"
            "   • 提供 Discord ID 和申請原因\n\n"
            "🔧 **技術或制度問題回報**\n"
            "   • 回報系統或制度相關問題\n\n"
            "👥 **聯繫小志工團隊**\n"
            "   • 企畫合作、洽詢其他問題\n\n"
            "⚠️ **匿名檢舉**\n"
            "   • 檢舉違規行為，支援附件上傳\n\n"
            "所有申請均支持選擇是否匿名提交。"
        ),
        inline=False
    )

    # 安全規則
    embed.add_field(
        name="核心互動規則",
        value=(
            "• 所有一對一輔導須透過平台申請，禁止私下約談\n"
            "• 不可私下透過非平台渠道聯繫\n"
            "• 建議所有對談錄音或有第三者陪同以保障雙方權益\n"
            "• 與未成年者互動需更加謹慎，禁止單獨私下見面\n"
            "• 若發現違規行為，可使用 `/apply` → 匿名檢舉進行回報"
        ),
        inline=False
    )

    embed.set_footer(text="微光鎮感謝您的合作 | 如有問題請聯絡管理員")

    await interaction.response.send_message(embed=embed, ephemeral=True)
    await bot_logging.send_log(f"📝 使用者 {interaction.user.name} (ID: {interaction.user.id}) 查詢了使用指南", "INFO")
