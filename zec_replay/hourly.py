import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Lock, Thread

from .config import BAR_DURATION, CACHE_PATH, PROJECT_DIR
from .data import DataError, EPOCH, refresh_market_cache
from .deepseek import DeepSeekError, read_config
from .simulator import SimulationError, advance, create_run

HOURLY_LEDGER_PATH = PROJECT_DIR / "data" / "hourly_simulation.sqlite3"
POLL_SECONDS = 30


class HourlySimulation:
    def __init__(self, source: Path, ledger: Path) -> None:
        self.source = source
        self.ledger = ledger
        self._stop = Event()
        self._lock = Lock()
        self._thread: Thread | None = None
        self._error: str | None = None

    def status(self) -> tuple[bool, bool, str | None]:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            return running, running and self._stop.is_set(), self._error

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._error = None
            self._thread = Thread(target=self._monitor, name="hourly-simulation", daemon=True)
            self._thread.start()

    def pause(self) -> None:
        self._stop.set()

    def _monitor(self) -> None:
        try:
            config = read_config()
            if not config.api_key:
                raise DeepSeekError("请先在 .env 填写 DEEPSEEK_API_KEY。")
            candles = ()
            run = None
            while not self._stop.is_set():
                now = datetime.now(UTC) - timedelta(seconds=10)
                cutoff = now - (now - EPOCH) % BAR_DURATION
                if not candles or candles[-1].close_time < cutoff:
                    candles = refresh_market_cache(self.source)
                if candles[-1].close_time >= cutoff and not self._stop.is_set():
                    if run is None:
                        run = create_run(self.source, candles[-1].close_time, live=True, path=self.ledger)
                    advance(run, candles, config, path=self.ledger)
                self._stop.wait(POLL_SECONDS)
        except (DataError, DeepSeekError, SimulationError, OSError, sqlite3.Error) as exc:
            with self._lock:
                self._error = str(exc)


hourly_simulation = HourlySimulation(CACHE_PATH, HOURLY_LEDGER_PATH)
