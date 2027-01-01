"""企业微信 Webhook 轻量通知（带 [截面动量轮动] 前缀与脉冲主线/H3b 区分）。"""

from __future__ import annotations

import requests


def send_wecom(webhook_url: str, title: str, lines: list[str], mode: str = "DRY_RUN") -> bool:
    if not webhook_url or mode.upper() != "LIVE":
        return False
    content = f"**[截面动量轮动·实盘] {title}**\n" + "\n".join(f"> {line}" for line in lines)
    try:
        resp = requests.post(
            webhook_url,
            json={"msgtype": "markdown", "markdown": {"content": content}},
            timeout=8,
        )
        return resp.status_code == 200
    except requests.RequestException:
        return False
