from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path

from dotenv import dotenv_values


@dataclass
class Settings:
    token: str = field(default="", repr=False)
    monitor_token: str = field(default="", repr=False)
    upstox: str = field(default="", repr=False)
    freemodel: str = field(default="", repr=False)
    groq: str = field(default="", repr=False)
    gemini: str = field(default="", repr=False)
    mongo: str = field(default="", repr=False)
    database: str = "nexus_redesign"
    sqlite: str = ".nexus/paper.db"
    capital: int = 100_000_000
    basis: str = "split_adjusted"
    origins: tuple = ("http://localhost:5173", "http://127.0.0.1:5173")
    hosted: bool = False
    scheduler: bool = True
    single_paper: bool = True
    recording_dir: str = ""
    entry_reviews: bool = False

    @property
    def review_after_close(self):
        return self.hosted and self.scheduler and self.single_paper and self.entry_reviews

    @classmethod
    def load(cls):
        env = {
            **dotenv_values(Path(__file__).resolve().parents[1] / ".env"),
            **os.environ,
        }
        hosted = bool(env.get("SPACE_ID"))
        default_path = (
            "/data/nexus-paper.db" if hosted and os.path.ismount("/data") else ""
        )
        sqlite = env.get("NEXUS_SQLITE_PATH") or (
            default_path if hosted else ".nexus/paper.db"
        )
        basis = env.get("NEXUS_CANDLE_BASIS", "split_adjusted")
        if basis not in {"unverified", "raw", "split_adjusted", "total_return"}:
            raise ValueError("Invalid historical candle adjustment basis")
        capital = int(env.get("NEXUS_PAPER_CAPITAL_INR", "1000000")) * 100
        if capital <= 0:
            raise ValueError("Opening virtual capital must be positive")
        return cls(
            token=env.get("NEXUS_OPERATOR_TOKEN", ""),
            monitor_token=env.get("NEXUS_MONITOR_TOKEN", ""),
            upstox=env.get("UPSTOX_ANALYTICS_TOKEN", ""),
            freemodel=env.get("FREEMODEL_API_KEY", ""),
            groq=env.get("GROQ_API_KEY", ""),
            gemini=env.get("GEMINI_API_KEY", ""),
            mongo=env.get("NEXUS_MONGO_URI", ""),
            database=env.get("NEXUS_DATABASE", "nexus_redesign"),
            sqlite=sqlite,
            capital=capital,
            basis=basis,
            hosted=hosted,
            entry_reviews=env.get("NEXUS_ENTRY_REVIEWS") == "1",
            recording_dir=env.get("NEXUS_RECORDING_DIR", "/nexus-tape" if hosted else ".nexus/tape"),
            origins=tuple(
                x.strip()
                for x in env.get(
                    "FRONTEND_URL",
                    "http://127.0.0.1:5173,http://localhost:5173,https://nexus-trade-gamma.vercel.app",
                ).split(",")
            ),
            scheduler=env.get("NEXUS_SCHEDULER", "1") == "1",
        )

    def open_store(self):
        from .store import MongoStore, SQLiteStore

        if self.mongo:
            return MongoStore(self.mongo, self.database)
        if not self.sqlite:
            raise ValueError(
                "Configure NEXUS_MONGO_URI or a persistent volume for the hosted paper journal"
            )
        path = Path(self.sqlite)
        if self.hosted and (
            not path.resolve().is_relative_to("/data") or not os.path.ismount("/data")
        ):
            raise ValueError("Hosted SQLite requires a mounted /data volume")
        path.parent.mkdir(parents=True, exist_ok=True)
        return SQLiteStore(path)
