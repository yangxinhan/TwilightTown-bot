"""環境設定。使用端一律以 config.名稱 讀取，啟動時重新載入的值才會生效。"""

import os


# --- 環境變數與常數定義 ---
CHANNEL_ID_SETTINGS = (
    'ADMIN_CHANNEL_ID', 'TUTORING_REQUEST_CHANNEL_ID', 'TUTORING_CATEGORY_ID',
    'TUTORING_ARCHIVE_CATEGORY_ID', 'TAG_PREFERENCE_CHANNEL_ID',
    'DAILY_SCHEDULE_CHANNEL_ID', 'DISCONNECTION_NOTIFICATION_CHANNEL_ID',
)


def load_configuration(*, required=False):
    """Allow offline imports; validate required settings at process startup."""
    settings = {}
    for name in (*CHANNEL_ID_SETTINGS, 'LOG_CHANNEL_ID'):
        raw = os.getenv(name, '0')
        try:
            value = int(raw)
        except ValueError:
            if required:
                raise ValueError(f"請設定有效的 {name}") from None
            value = 0
        if required and ((name in CHANNEL_ID_SETTINGS and value <= 0)
                         or (name == 'LOG_CHANNEL_ID' and value < 0)):
            raise ValueError(f"請設定有效的 {name}")
        settings[name] = value
    token = os.getenv('DISCORD_BOT_TOKEN')
    if required and not token:
        raise ValueError("請設定 DISCORD_BOT_TOKEN")
    globals().update(settings)
    globals()['DISCORD_BOT_TOKEN'] = token
    globals()['DB_CONFIG'] = {
        'host': os.getenv('DB_HOST'), 'user': os.getenv('DB_USER'),
        'password': os.getenv('DB_PASSWORD'), 'database': os.getenv('DB_NAME'),
        'charset': 'utf8mb4', 'use_unicode': True,
    }


load_configuration()
