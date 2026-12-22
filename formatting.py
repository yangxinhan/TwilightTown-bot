"""共用的 Discord 顯示格式。"""


def embed_field_value(value):
    return str(value or "無提供")[:1024]
