import json
import sqlite3
from bisect import bisect_left
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from .cases import cases_before
from .config import DISPLAY_ZONE, PROJECT_DIR
from .data import Candle, completed_daily_window, replay_window
from .deepseek import (
    POSITION_ACTIONS, Assessment, CandleReference, DeepSeekConfig, DeepSeekError, EntrySetup, Position, Review,
    candle_time, market_payload, parse_reference, parse_review, request_review,
)
from .evidence import check_reference_range

LEDGER_PATH = PROJECT_DIR / "data" / "simulation.sqlite3"
ACTION_TARGETS = {
    "开多": (Position.LONG, "普通"),
    "轻仓开多": (Position.LONG, "轻仓"),
    "开空": (Position.SHORT, "普通"),
    "轻仓开空": (Position.SHORT, "轻仓"),
    "平多观望": (Position.FLAT, ""),
    "平空观望": (Position.FLAT, ""),
    "平多后轻仓开空": (Position.SHORT, "轻仓"),
    "平空后轻仓开多": (Position.LONG, "轻仓"),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL, start TEXT NOT NULL, live INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS live_source ON runs (source) WHERE live = 1;
CREATE TABLE IF NOT EXISTS decisions (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    stamp TEXT NOT NULL,
    holding TEXT NOT NULL, review TEXT NOT NULL,
    fill_time TEXT, fill_price REAL,
    PRIMARY KEY (run_id, stamp)
);
"""


class SimulationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Run:
    id: int
    source: str
    start: datetime
    live: bool


@dataclass(frozen=True)
class Holding:
    position: Position = Position.FLAT
    size: str = ""
    entry_time: str | None = None
    entry_price: float | None = None
    entry_setup: EntrySetup | None = None


@dataclass(frozen=True)
class Decision:
    stamp: datetime
    holding: Holding
    review: Review
    fill_time: datetime | None
    fill_price: float | None

    @property
    def order(self) -> tuple[Position, str] | None:
        return ACTION_TARGETS.get(self.review.assessment.action)

    @property
    def after_fill(self) -> Holding:
        if self.order is None or self.fill_time is None:
            return self.holding
        position, size = self.order
        if position == Position.FLAT:
            return Holding()
        return Holding(position, size, self.fill_time.isoformat(), self.fill_price, self.review.assessment.entry_setup)


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=3)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(SCHEMA)
    except sqlite3.Error:
        db.close()
        raise
    return db


def list_runs(source: Path, *, live: bool = False, path: Path = LEDGER_PATH) -> list[Run]:
    with closing(connect(path)) as db:
        rows = db.execute(
            "SELECT * FROM runs WHERE source = ? AND live = ? ORDER BY id DESC",
            (str(source.resolve()), live),
        )
        return [Run(row["id"], row["source"], datetime.fromisoformat(row["start"]), bool(row["live"])) for row in rows]


def create_run(source: Path, start: datetime, *, live: bool = False, path: Path = LEDGER_PATH) -> Run:
    source_name = str(source.resolve())
    with closing(connect(path)) as db, db:
        if live:
            db.execute(
                "INSERT INTO runs (source, start, live) VALUES (?, ?, 1) "
                "ON CONFLICT (source) WHERE live = 1 DO NOTHING",
                (source_name, start.isoformat()),
            )
            row = db.execute("SELECT * FROM runs WHERE source = ? AND live = 1", (source_name,)).fetchone()
            return Run(row["id"], row["source"], datetime.fromisoformat(row["start"]), True)
        cursor = db.execute(
            "INSERT INTO runs (source, start, live) VALUES (?, ?, 0)", (source_name, start.isoformat()),
        )
        return Run(cursor.lastrowid, source_name, start, False)


def read_decision(row: sqlite3.Row) -> Decision:
    holding = json.loads(row["holding"])
    holding["position"] = Position(holding["position"])
    if setup := holding.get("entry_setup"):
        holding["entry_setup"] = EntrySetup(setup["kind"], parse_reference(setup["invalidation"]))
    return Decision(
        datetime.fromisoformat(row["stamp"]), Holding(**holding), parse_review(json.loads(row["review"])),
        datetime.fromisoformat(row["fill_time"]) if row["fill_time"] else None, row["fill_price"],
    )


def recent_decisions(run: Run, *, path: Path = LEDGER_PATH, limit: int = 72) -> list[Decision]:
    with closing(connect(path)) as db:
        return [
            read_decision(row) for row in db.execute(
                "SELECT * FROM decisions WHERE run_id = ? ORDER BY stamp DESC LIMIT ?", (run.id, limit),
            )
        ]


def apply_exit_rules(review: Review, holding: Holding, candle: Candle) -> Review:
    setup = holding.entry_setup
    if setup is None:
        return review
    assessment = review.assessment
    level = setup.invalidation
    long = holding.position == Position.LONG
    invalidated = candle.close < level.price if long else candle.close > level.price
    if invalidated and assessment.action == ("持有多单" if long else "持有空单"):
        action = "平多观望" if long else "平空观望"
        verb = "跌破" if long else "升破"
        structure = "收盘越过原入场失效位"
        reason = f"当前收于 {candle.close}，{verb}「{setup.kind}」入场时记录的失效位 {level.price}，按原结构平仓。"
    elif (long and setup.kind in {"区间两根反弹", "急跌后反抽"} and not invalidated
          and holding.entry_time == candle.open_time.isoformat() and candle.close < candle.open
          and assessment.action == "平多观望"):
        action = "持有多单"
        structure = "反弹多单首次回撤，入场结构仍成立"
        reason = f"开仓后首根收于 {candle.close}，仍守住「{setup.kind}」的原失效位 {level.price}，观察下一根。"
    else:
        return review
    reference = CandleReference(candle_time(candle), "收", candle.close)
    return replace(review, structure=structure, highlight="", assessment=Assessment(action, reason, (reference, level)))


def advance(
    run: Run, candles: tuple[Candle, ...], config: DeepSeekConfig, *, path: Path = LEDGER_PATH,
) -> Decision | None:
    """Use the next bar's open for the preceding order, then decide at this bar's close."""
    with closing(connect(path)) as db, db:
        # Hold the write reservation through the model call to prevent two sessions from advancing the same bar.
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM decisions WHERE run_id = ? ORDER BY stamp DESC LIMIT 1", (run.id,),
        ).fetchone()
        prior = read_decision(row) if row else None
        anchor = prior.stamp if prior else run.start
        cursor = bisect_left(candles, anchor, key=lambda candle: candle.close_time)
        if cursor == len(candles) or candles[cursor].close_time != anchor:
            raise SimulationError("行情文件缺少此模拟的起点或最新决策 K 线。")
        if prior:
            cursor += 1
        if cursor == len(candles):
            return None

        candle = candles[cursor]
        if prior and prior.order and prior.fill_time is None:
            if candle.open_time != prior.stamp:
                raise SimulationError("下一根 K 线缺失，模拟暂停。")
            prior = replace(prior, fill_time=candle.open_time, fill_price=candle.open)
            db.execute(
                "UPDATE decisions SET fill_time = ?, fill_price = ? WHERE run_id = ? AND stamp = ?",
                (candle.open_time.isoformat(), candle.open, run.id, prior.stamp.isoformat()),
            )

        holding = prior.after_fill if prior else Holding()
        window = replay_window(candles, cursor)
        context = {
            "用户回放案例": cases_before(candle_time(candle)),
            "当前仓位档位": holding.size or None,
            "开仓价": holding.entry_price,
            "开仓时间（北京时间）": (
                datetime.fromisoformat(holding.entry_time).astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M")
                if holding.entry_time else None
            ),
            "上根决策": prior.review.assessment.action if prior else None,
        }
        if holding.entry_setup:
            context["原入场结构"] = {
                "类型": holding.entry_setup.kind,
                "失效位": asdict(holding.entry_setup.invalidation),
                "是否开仓后首根": holding.entry_time == candle.open_time.isoformat(),
            }
        market = market_payload(
            window, check_reference_range(window), position=holding.position,
            daily=completed_daily_window(candles, cursor), simulation=context,
        )
        try:
            review = request_review(config, market)
            if review.assessment is None or review.assessment.action not in POSITION_ACTIONS[holding.position]:
                raise DeepSeekError("模拟动作与成交后的仓位不匹配。")
            review = apply_exit_rules(review, holding, candle)
        except DeepSeekError:
            # The prior order's fill is independent of today's model response.
            db.commit()
            raise
        db.execute(
            "INSERT INTO decisions (run_id, stamp, holding, review) VALUES (?, ?, ?, ?)",
            (run.id, candle.close_time.isoformat(), json.dumps(asdict(holding)), json.dumps(asdict(review))),
        )
        return Decision(candle.close_time, holding, review, None, None)
