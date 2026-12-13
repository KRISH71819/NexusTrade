"""Continuous cash trading and closing-auction boundaries, in exchange time."""

from datetime import date, timedelta

FIRST_CAS = date(2026, 8, 3)
REVISED_CAS = date(2026, 12, 7)


def continuous_end(session, key, auction_keys=None):
    # Before CAS 2.0 the eligible cash shares stopped trading 15 minutes early.
    # If membership is unknown, use the earlier boundary for all cash shares.
    if (FIRST_CAS <= session.day < REVISED_CAS
            and (auction_keys is None or key in auction_keys)
            and session.closes - session.opens == timedelta(minutes=375)):
        return session.closes - timedelta(minutes=15)
    return session.closes


def phase(session, instant, key, auction_keys=None):
    if instant < session.opens:
        return "preopen"
    if instant < continuous_end(session, key, auction_keys):
        return "continuous"
    if (session.day >= FIRST_CAS and (auction_keys is None or key in auction_keys)
            and instant < session.closes + timedelta(minutes=10 if session.day >= REVISED_CAS else 5)):
        return "auction"
    return "closed"


def exit_start(session):
    # Allow a buffer ahead of the broker's intraday square-off. No auction fills.
    return session.closes - timedelta(minutes=30)
