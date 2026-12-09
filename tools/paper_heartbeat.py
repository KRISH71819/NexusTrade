"""Check the paper worker from a separate runner."""

from datetime import datetime, timedelta, timezone
import json
import os
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def health_issue(state, now):
    if state.get("storage") != "connected":
        return "Durable journal unavailable."

    def age(stamp):
        return now - datetime.fromisoformat(stamp) if stamp else timedelta.max

    if (
        not timedelta(seconds=-15)
        <= age(state.get("last_cycle"))
        <= timedelta(minutes=2)
    ):
        return "Scheduler heartbeat is missing or stale."
    session = state.get("session")
    if session:
        opens = datetime.fromisoformat(session["opens"])
        closes = datetime.fromisoformat(session["closes"])
        overdue = [
            name for name, review in (state.get("review_progress") or {}).items()
            if review.get("due")
            and now >= datetime.fromisoformat(review.get("recovery_closes") or review["closes"])
        ]
        reports = state.get("report_progress") or {}
        roles = ("daily", "weekly") if session.get("week_last") else ("daily",)
        pending = [role for role in roles if reports.get(role) != "available"]
        issues = []
        if overdue:
            issues.append(f"Paper allocation window closed for {', '.join(overdue)}.")
        if state.get("report_due") and pending and now >= (
            datetime.fromisoformat(state["report_due"]) + timedelta(minutes=20)
        ):
            issues.append(f"AI research still pending for {', '.join(pending)}.")
        if issues:
            return " ".join(issues)
        if opens + timedelta(minutes=15) <= now < closes:
            if state.get("snapshot") not in {"ready", "restored"}:
                return "The session snapshot is unavailable or incomplete."
            if min(
                age(state.get("last_frame")), age(state.get("last_rest"))
            ) > timedelta(minutes=1):
                return "Live market quotes are stale."
            holdings = state.get("holdings_feed") or {}
            if holdings.get("fresh", 0) < holdings.get("total", 0):
                return "Some held instruments lack fresh quotes."
    return None


def main():
    url = os.environ["NEXUS_PAPER_HEALTH_URL"]
    token = os.environ["NEXUS_MONITOR_TOKEN"]
    target = urlparse(url)
    if not token or target.scheme != "https" or target.path != "/ops/heartbeat":
        raise SystemExit("Configure the HTTPS paper heartbeat URL and monitor token.")
    headers = {"X-Nexus-Monitor-Token": token}
    if hf_token := os.getenv("NEXUS_HF_READ_TOKEN"):
        headers["Authorization"] = f"Bearer {hf_token}"

    opener = build_opener(NoRedirect())
    try:
        with opener.open(Request(url, headers=headers), timeout=20) as response:
            issue = health_issue(json.load(response), datetime.now(timezone.utc))
    except (OSError, ValueError, TypeError, KeyError):
        issue = "Unable to authenticate or read the paper heartbeat."
    if not issue:
        print("Paper heartbeat and storage are current.")
        return

    bot, chat = (
        os.getenv("NEXUS_TELEGRAM_BOT_TOKEN"),
        os.getenv("NEXUS_TELEGRAM_CHAT_ID"),
    )
    if bot and chat:
        body = json.dumps(
            {"chat_id": chat, "text": f"NexusTrade paper pilot. {issue}"}
        ).encode()
        request = Request(
            f"https://api.telegram.org/bot{bot}/sendMessage",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            with opener.open(request, timeout=15) as response:
                if not json.load(response).get("ok"):
                    issue += " Telegram delivery failed."
        except (OSError, ValueError, TypeError):
            issue += " Telegram delivery failed."
    raise SystemExit(issue)


if __name__ == "__main__":
    main()
