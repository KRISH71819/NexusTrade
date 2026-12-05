import json

import httpx

REPORT_OUTPUT_TOKENS = 2_000
FREEMODEL_PLAN_BUDGET = 440_000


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
        existing = self.store.get(cache)
        if existing:
            return existing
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
        attempts = []
        for provider, base, model in routes:
            key = self.keys.get(provider)
            if not key:
                continue
            if provider == "freemodel" and (
                reason := self.reserve_freemodel(day, prompt)
            ):
                attempts.append({"provider": provider, "reason": reason})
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
                self.store.put(cache, result)
                return self.store.get(cache)
            except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
                attempts.append({"provider": provider, "reason": type(exc).__name__})
        return {
            "day": str(day),
            "role": role,
            "status": "deferred",
            "attempts": attempts,
        }

    async def filing(self, page: str, page_number: int):
        from ..signals.filings import classify

        return await classify(
            page, page_number, self.keys.get("gemini"), self.http, self.store
        )
