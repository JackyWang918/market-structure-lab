"""企业微信 Webhook 轻量通知（带 [H3b均值回归] 前缀与脉冲主线区分）。"""

from __future__ import annotations

import requests


def send_wecom(webhook_url: str, title: str, lines: list[str]) -> bool:
    if not webhook_url:
        return False
    content = f"**[H3b均值回归] {title}**\n" + "\n".join(f"> {line}" for line in lines)
    try:
        resp = requests.post(
            webhook_url,
            json={"msgtype": "markdown", "markdown": {"content": content}},
            timeout=8,
        )
        return resp.status_code == 200
    except requests.RequestException:
        return False
