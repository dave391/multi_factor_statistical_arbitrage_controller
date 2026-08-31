import json
import sqlite3
from pathlib import Path
from typing import Dict, Iterable, Optional

import pandas as pd

from .models import SleeveState


class MultiFactorStateStore:
    """SQLite persistence for raw Binance data and idempotent controller state."""

    def __init__(self, path: str):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sleeve_state (
                    name TEXT PRIMARY KEY,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS binance_candles (
                    symbol TEXT NOT NULL,
                    close_ts INTEGER NOT NULL,
                    close REAL NOT NULL,
                    quote_volume REAL NOT NULL,
                    PRIMARY KEY (symbol, close_ts)
                );
                CREATE INDEX IF NOT EXISTS ix_candles_close_ts ON binance_candles(close_ts);
                CREATE TABLE IF NOT EXISTS binance_funding (
                    symbol TEXT NOT NULL,
                    settlement_ts INTEGER NOT NULL,
                    funding_rate REAL NOT NULL,
                    PRIMARY KEY (symbol, settlement_ts)
                );
                CREATE INDEX IF NOT EXISTS ix_funding_ts ON binance_funding(settlement_ts);
                CREATE TABLE IF NOT EXISTS telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_ts INTEGER NOT NULL,
                    close_ts INTEGER,
                    event_type TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                """
            )

    def get_json(self, key: str, default=None):
        with self._connect() as connection:
            row = connection.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
        return default if row is None else json.loads(row[0])

    def set_json(self, key: str, value) -> None:
        payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=True)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO kv_state(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, payload),
            )

    def advance_continuity_token(self, current_token: str, expected_previous_token: str = "") -> dict:
        """Verify that a restart reopened the expected SQLite state generation.

        A normal restart accepts the current token already stored in the database.
        A controlled universe rollover accepts the explicitly declared previous
        token and advances it to the new token. A missing or unrelated token fails
        closed so the controller cannot act on positions with unknown strategy state.
        """
        stored_token = self.get_json("state_continuity_token")
        if stored_token is None and not expected_previous_token:
            status = "INITIALIZED"
            verified = True
        elif stored_token == current_token:
            status = "RESUMED"
            verified = True
        elif expected_previous_token and stored_token == expected_previous_token:
            status = "ROLLOVER_RECOVERED"
            verified = True
        else:
            status = "FAILED"
            verified = False
        if verified:
            self.set_json("state_continuity_token", current_token)
        return {
            "verified": verified,
            "status": status,
            "stored_token": stored_token,
            "current_token": current_token,
            "expected_previous_token": expected_previous_token,
        }

    def load_sleeve(self, name: str) -> SleeveState:
        with self._connect() as connection:
            row = connection.execute("SELECT payload FROM sleeve_state WHERE name = ?", (name,)).fetchone()
        if row is None:
            return SleeveState(name=name)
        payload = json.loads(row[0])
        return SleeveState(**payload)

    def save_sleeve(self, state: SleeveState) -> None:
        payload = json.dumps(state.__dict__, sort_keys=True, separators=(",", ":"), allow_nan=True)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO sleeve_state(name, payload) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET payload = excluded.payload",
                (state.name, payload),
            )

    def upsert_candles(self, symbol: str, rows: Iterable[tuple[int, float, float]]) -> None:
        with self._connect() as connection:
            connection.executemany(
                "INSERT INTO binance_candles(symbol, close_ts, close, quote_volume) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(symbol, close_ts) DO UPDATE SET "
                "close = excluded.close, quote_volume = excluded.quote_volume",
                ((symbol, close_ts, close, quote_volume) for close_ts, close, quote_volume in rows),
            )

    def upsert_funding(self, symbol: str, rows: Iterable[tuple[int, float]]) -> None:
        with self._connect() as connection:
            connection.executemany(
                "INSERT INTO binance_funding(symbol, settlement_ts, funding_rate) VALUES (?, ?, ?) "
                "ON CONFLICT(symbol, settlement_ts) DO UPDATE SET funding_rate = excluded.funding_rate",
                ((symbol, settlement_ts, funding_rate) for settlement_ts, funding_rate in rows),
            )

    def latest_candle_ts(self, symbol: str) -> Optional[int]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT MAX(close_ts) FROM binance_candles WHERE symbol = ?", (symbol,)
            ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def latest_funding_ts(self, symbol: str) -> Optional[int]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT MAX(settlement_ts) FROM binance_funding WHERE symbol = ?", (symbol,)
            ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def symbols_missing_candle_history(
        self, symbols: Iterable[str], start_ts: int, end_ts: int, expected_rows: int
    ) -> list[str]:
        """Return symbols without a contiguous, complete closed-candle history."""
        symbols = list(symbols)
        if not symbols:
            return []
        placeholders = ",".join("?" for _ in symbols)
        query = (
            "SELECT symbol, COUNT(*), MIN(close_ts), MAX(close_ts) FROM binance_candles "
            f"WHERE symbol IN ({placeholders}) AND close_ts BETWEEN ? AND ? GROUP BY symbol"
        )
        with self._connect() as connection:
            rows = connection.execute(query, (*symbols, start_ts, end_ts)).fetchall()
        coverage = {symbol: (int(count), int(first), int(last)) for symbol, count, first, last in rows}
        return [
            symbol for symbol in symbols
            if symbol not in coverage
            or coverage[symbol][0] != expected_rows
            or coverage[symbol][1] != start_ts
            or coverage[symbol][2] != end_ts
        ]

    def load_candle_matrices(
        self, symbols: Iterable[str], start_ts: int, end_ts: int
    ) -> tuple[pd.DataFrame, pd.DataFrame]:
        symbols = list(symbols)
        if not symbols:
            return pd.DataFrame(), pd.DataFrame()
        placeholders = ",".join("?" for _ in symbols)
        query = (
            f"SELECT symbol, close_ts, close, quote_volume FROM binance_candles "
            f"WHERE symbol IN ({placeholders}) AND close_ts BETWEEN ? AND ? ORDER BY close_ts"
        )
        with self._connect() as connection:
            rows = connection.execute(query, (*symbols, start_ts, end_ts)).fetchall()
        if not rows:
            return pd.DataFrame(), pd.DataFrame()
        frame = pd.DataFrame(rows, columns=["symbol", "close_ts", "close", "quote_volume"])
        frame["timestamp"] = pd.to_datetime(frame["close_ts"], unit="s", utc=True)
        closes = frame.pivot(index="timestamp", columns="symbol", values="close").sort_index()
        volumes = frame.pivot(index="timestamp", columns="symbol", values="quote_volume").sort_index()
        return closes, volumes

    def load_funding_matrix(self, symbols: Iterable[str], start_ts: int, end_ts: int) -> pd.DataFrame:
        symbols = list(symbols)
        if not symbols:
            return pd.DataFrame()
        placeholders = ",".join("?" for _ in symbols)
        query = (
            f"SELECT symbol, settlement_ts, funding_rate FROM binance_funding "
            f"WHERE symbol IN ({placeholders}) AND settlement_ts BETWEEN ? AND ? ORDER BY settlement_ts"
        )
        with self._connect() as connection:
            rows = connection.execute(query, (*symbols, start_ts, end_ts)).fetchall()
        if not rows:
            return pd.DataFrame()
        frame = pd.DataFrame(rows, columns=["symbol", "settlement_ts", "funding_rate"])
        frame["timestamp"] = pd.to_datetime(frame["settlement_ts"], unit="s", utc=True)
        return frame.pivot(index="timestamp", columns="symbol", values="funding_rate").sort_index()

    def log_event(self, event_ts: int, event_type: str, payload: Dict, close_ts: Optional[int] = None) -> None:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str, allow_nan=True)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO telemetry(event_ts, close_ts, event_type, payload) VALUES (?, ?, ?, ?)",
                (event_ts, close_ts, event_type, encoded),
            )
