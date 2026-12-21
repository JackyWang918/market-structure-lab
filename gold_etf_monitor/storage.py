"""本地可回溯数据落盘：黄金日K CSV、简报与AI分析 JSONL、当日槽位去重状态。"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import BJ_TZ
from .market_data import DailyBar, EtfQuote

KLINE_FIELDNAMES = ["date", "open", "high", "low", "close", "volume", "source"]


@dataclass
class GoldStorage:
    data_dir: Path

    def __post_init__(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)

    @property
    def kline_csv_path(self) -> Path:
        return self.data_dir / "kline_daily.csv"

    @property
    def briefings_jsonl_path(self) -> Path:
        return self.data_dir / "briefings.jsonl"

    @property
    def state_json_path(self) -> Path:
        return self.data_dir / "state.json"

    def load_kline_bars(self) -> list[DailyBar]:
        if not self.kline_csv_path.exists():
            return []
        bars: list[DailyBar] = []
        with self.kline_csv_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                date_str = (row.get("date") or "").strip()
                if not date_str:
                    continue
                bars.append(
                    DailyBar(
                        date=date_str,
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        volume=float(row["volume"]),
                        source=row.get("source") or "archive",
                    )
                )
        bars.sort(key=lambda b: b.date)
        return bars

    def upsert_kline_bars(
        self,
        historical_bars: list[DailyBar],
        quote: EtfQuote | None = None,
    ) -> int:
        """
        将历史日 K 与当日 3 位小数实时报价合并落盘到 kline_daily.csv（按日期去重排序）。
        返回落盘后的总天数。
        """
        merged: dict[str, DailyBar] = {bar.date: bar for bar in self.load_kline_bars()}
        for bar in historical_bars:
            if quote is not None and bar.date == quote.trade_date:
                # 跳过日 K 接口可能存在的当日 2 位小数未收盘条，改由实时 3 位小数写入
                continue
            merged[bar.date] = bar

        if quote is not None:
            merged[quote.trade_date] = DailyBar(
                date=quote.trade_date,
                open=round(quote.open or quote.price, 3),
                high=round(max(quote.high, quote.price), 3),
                low=round(min(quote.low, quote.price) if quote.low > 0 else quote.price, 3),
                close=round(quote.price, 3),
                volume=round(quote.volume, 2),
                source=f"realtime:{quote.source}",
            )

        ordered = [merged[d] for d in sorted(merged.keys())]
        with self.kline_csv_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=KLINE_FIELDNAMES)
            writer.writeheader()
            for bar in ordered:
                writer.writerow(
                    {
                        "date": bar.date,
                        "open": f"{bar.open:.3f}",
                        "high": f"{bar.high:.3f}",
                        "low": f"{bar.low:.3f}",
                        "close": f"{bar.close:.3f}",
                        "volume": f"{bar.volume:.2f}",
                        "source": bar.source,
                    }
                )
        return len(ordered)

    def append_briefing(self, record: dict[str, Any]) -> None:
        """追加保存单次简报的完整可回溯记录（含行情、位置、原始快讯、AI解读与推送状态）。"""
        line = json.dumps(record, ensure_ascii=False)
        with self.briefings_jsonl_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def _load_state(self) -> dict[str, Any]:
        if not self.state_json_path.exists():
            return {"sent_slots": {}}
        try:
            data = json.loads(self.state_json_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("sent_slots"), dict):
                return data
        except Exception:
            pass
        return {"sent_slots": {}}

    def _save_state(self, state: dict[str, Any]) -> None:
        self.state_json_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def is_slot_sent(self, trade_date: str, slot: str) -> bool:
        state = self._load_state()
        return f"{trade_date}:{slot}" in state["sent_slots"]

    def mark_slot_sent(self, trade_date: str, slot: str, sent_at: datetime | None = None) -> None:
        now = (sent_at or datetime.now(BJ_TZ)).astimezone(BJ_TZ)
        state = self._load_state()
        sent_slots: dict[str, str] = state["sent_slots"]
        sent_slots[f"{trade_date}:{slot}"] = now.isoformat(timespec="seconds")

        # 清理 30 天前的历史记录，防止状态文件无限增长
        cutoff_date = (now - timedelta(days=30)).strftime("%Y-%m-%d")
        state["sent_slots"] = {
            k: v for k, v in sent_slots.items() if k.split(":", 1)[0] >= cutoff_date
        }
        self._save_state(state)
