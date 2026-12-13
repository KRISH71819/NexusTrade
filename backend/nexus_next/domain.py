from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from market_time import IST

Positive = Annotated[float, Field(gt=0)]
Size = Annotated[int, Field(ge=0)]


def paise(amount: float) -> int:
    return int(
        (Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )


def utcstamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("Timezone required")
    return value.astimezone(timezone.utc).isoformat()


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)


class Member(Record):
    key: str
    symbol: str
    sector: str
    isin: str
    tick: Positive = 0.05


class Bar(Record):
    day: date
    close: Positive
    volume: Size
    adjusted: Positive
    open: Positive | None = None


class IntradayBar(Record):
    at: AwareDatetime
    open: Positive
    high: Positive
    low: Positive
    close: Positive
    volume: Size

    @model_validator(mode="after")
    def ordered(self):
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise ValueError("Invalid intraday bar")
        return self


class Quote(Record):
    at: AwareDatetime
    last: Positive
    bid: Positive
    ask: Positive
    bid_size: Size
    ask_size: Size
    lower: float = Field(default=0, ge=0)
    upper: float = Field(default=0, ge=0)

    @model_validator(mode="after")
    def ordered(self):
        if self.ask < self.bid or (self.upper and self.lower > self.upper):
            raise ValueError("Invalid market depth")
        return self

    def fresh(self, now: datetime) -> bool:
        return 0 <= (now - self.at).total_seconds() <= 20


class Session(Record):
    day: date
    prior: date
    opens: AwareDatetime
    closes: AwareDatetime
    month_first: bool
    week_first: bool
    week_last: bool

    @model_validator(mode="after")
    def coherent(self):
        if (
            self.prior >= self.day
            or self.opens >= self.closes
            or any(
                x.astimezone(IST).date() != self.day for x in (self.opens, self.closes)
            )
        ):
            raise ValueError("Invalid market session")
        return self

    def continuous(self, now: datetime) -> bool:
        # End before the closing auction for any instrument in this portfolio.
        return self.opens <= now < self.closes - timedelta(minutes=15)

    def observing(self, now: datetime) -> bool:
        return self.opens <= now < self.closes + timedelta(minutes=5)

    @property
    def review_opens(self) -> datetime:
        return self.opens + timedelta(minutes=15)

    @property
    def review_closes(self) -> datetime:
        return min(self.opens + timedelta(minutes=45), self.closes - timedelta(minutes=15))

    def window(self, now: datetime) -> bool:
        return self.review_opens <= now < self.review_closes


class Candidate(Record):
    member: Member
    rank: int
    score: float
    six: float
    twelve: float
    volatility: Positive
    daily_value: Positive


class Snapshot(Record):
    id: str
    day: date
    prior: date
    observed: AwareDatetime
    expected: int
    rows: list[Candidate]
    index_close: float
    exclusions: dict[str, str] = Field(default_factory=dict)
    source: str

    def issues(self, session: Session, now: datetime, holdings: set[str]) -> list[str]:
        reasons = []
        if (self.day, self.prior) != (
            session.day,
            session.prior,
        ) or self.observed > now:
            reasons.append("snapshot outside information cutoff")
        names = {c.member.key for c in self.rows}
        if len(names) != len(self.rows) or len(names) < max(40, self.expected * 0.95):
            reasons.append("insufficient eligible universe coverage")
        if not holdings <= names:
            reasons.append("missing held securities")
        if self.index_close <= 0:
            reasons.append("missing reference index")
        return reasons
