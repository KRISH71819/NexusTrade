import asyncio
from datetime import datetime, timedelta
import json

import httpx

from ..domain import IST

REPORT_OUTPUT_TOKENS = 2_000
FREEMODEL_PLAN_BUDGET = 440_000


def attempt_key(day, role):
    return f"research-attempt/{day}/{role}"


def retry_due(attempt, now):
    return not attempt or datetime.fromisoformat(attempt["retry_at"]) <= now


class Research:
    def __init__(self, http, keys, store):
        self.http, self.keys, self.store = http, keys, store

    def reserve_freemodel(self, day, prompt):
        session = str(day)
        ledger = "freemodel-budget/" + session[:7]
        # Count UTF-8 bytes conservatively and allow for message framing and output.
        reserve = 2 * (len(prompt.encode()) + 256 + REPORT_OUTPUT_TOKENS)
        for _ in range(5):
            revision, state = self.store.read(ledger)
            state = state or {"reserved": 0, "sessions": {}}
            if session in state["sessions"]:
                return "daily allocation already used"
            if state["reserved"] + reserve > FREEMODEL_PLAN_BUDGET:
                return "monthly allocation exhausted"
            state["reserved"] += reserve
            state["sessions"][session] = reserve
            if self.store.commit(ledger, revision, state, []):
                return None
        return "budget ledger busy"

    async def note(self, day, evidence, weekly=False):
        role = "weekly" if weekly else "daily"
        cache = f"research/{day}/{role}"
        existing = await asyncio.to_thread(self.store.get, cache)
        if existing:
            return existing
        progress = attempt_key(day, role)
        revision, previous = await asyncio.to_thread(self.store.read, progress)
        if not retry_due(previous, datetime.now(IST)):
            return previous
        prompt = (
            "Review these aggregate paper results independently. Check the arithmetic, flag "
            "missing evidence, and propose one falsifiable test. Filled, partial and "
            "unfilled are disjoint counts of submissions. Cancelled may overlap partial "
            "and unfilled. Label inferences. Use only these aggregates. "
            "Return a JSON object with review (a brief explanation) and proposal (null "
            "or exactly guidance-pause-3 or confirmation-volume-2).\n"
            + json.dumps(evidence, allow_nan=False, separators=(",", ":"))
        )
        routes = [("groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b")]
        if not weekly:
            routes.insert(0, ("freemodel", "https://freemodel.in/v1", "gpt-6.2-astra"))
        attempts = list((previous or {}).get("attempts", []))
        for provider, base, model in routes:
            key = self.keys.get(provider)
            if not key:
                reason = "API key unavailable"
            elif provider == "freemodel":
                reason = await asyncio.to_thread(self.reserve_freemodel, day, prompt)
            else:
                reason = None
            if reason:
                self.add_attempt(attempts, provider, reason)
                continue
            try:
                res = await self.http.post(
                    base + "/chat/completions",
                    headers={"Authorization": "Bearer " + key},
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": prompt}],
                        "max_tokens": REPORT_OUTPUT_TOKENS,
                    },
                    timeout=55,
                )
                res.raise_for_status()
                body = res.json()
                content = body["choices"][0]["message"]["content"]
                if not isinstance(content, str) or not content.strip():
                    raise ValueError("Empty report")
                try:
                    structured = json.loads(content)
                except ValueError:
                    structured = None
                proposal = None
                if isinstance(structured, dict) and isinstance(structured.get("review"), str):
                    proposed = structured.get("proposal")
                    proposal = proposed[:120] if isinstance(proposed, str) else None
                    content = structured["review"]
                if not content.strip():
                    raise ValueError("Empty review")
                result = {
                    "day": str(day),
                    "role": role,
                    "model": model,
                    "provider": provider,
                    "text": content,
                    "proposal": proposal,
                    "earlier_attempts": attempts,
                    "usage": body.get("usage", {}),
                    "status": "available",
                }
                await asyncio.to_thread(self.store.put, cache, result)
                return await asyncio.to_thread(self.store.get, cache)
            except httpx.HTTPStatusError as exc:
                self.add_attempt(attempts, provider, f"HTTP {exc.response.status_code}")
            except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
                self.add_attempt(attempts, provider, type(exc).__name__)
        now = datetime.now(IST)
        deferred = {
            "day": str(day),
            "role": role,
            "status": "deferred",
            "attempted_at": now.isoformat(),
            "retry_at": (now + timedelta(minutes=15)).isoformat(),
            "attempts": attempts,
        }
        await asyncio.to_thread(self.store.commit, progress, revision, deferred, [])
        return deferred

    @staticmethod
    def add_attempt(attempts, provider, reason):
        attempt = {"provider": provider, "reason": reason}
        if attempt not in attempts:
            attempts.append(attempt)

    async def filing(self, page: str, page_number: int):
        from ..signals.filings import classify

        return await classify(
            page, page_number, self.keys.get("gemini"), self.http, self.store
        )
