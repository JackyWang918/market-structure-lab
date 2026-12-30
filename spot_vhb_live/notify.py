"""企业微信 Webhook 轻量通知（与项目其他策略保持一致，且避免异常日志泄露 Webhook 密钥）。"""

from __future__ import annotations

import requests


def send_wecom(
    webhook_url: str,
    account: str,
    coin: str,
    text: str,
    *,
    mode: str = "DRY_RUN",
    timeout: int = 10,
) -> bool:
    if not webhook_url:
        return False
    mode_tag = "实盘" if mode.upper() == "LIVE" else "模拟"
    content = f"**[现货价值维持·{mode_tag}]**\n账户: {account}\n币种: {coin}\n{text}"
    try:
        resp = requests.post(
            webhook_url,
            json={"msgtype": "markdown", "markdown": {"content": content}},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return False
        data = resp.json()
        return isinstance(data, dict) and data.get("errcode") == 0
    except Exception:
        return False
