"""企业微信 Webhook 轻量通知（[山寨破位纯空·模拟] 前缀，与其他实盘/模拟服务区分）。"""

from __future__ import annotations

import requests


def send_wecom(webhook_url: str, title: str, lines: list[str], mode: str = "DRY_RUN") -> bool:
    if not webhook_url:
        return False
    mode_tag = "实盘" if mode.upper() == "LIVE" else "模拟"
    content = f"**[山寨破位纯空·{mode_tag}] {title}**\n" + "\n".join(f"> {line}" for line in lines)
    try:
        resp = requests.post(
            webhook_url,
            json={"msgtype": "markdown", "markdown": {"content": content}},
            timeout=8,
        )
        return resp.status_code == 200
    except requests.RequestException:
        return False
