"""Versioned Main Paper permissions for exploratory and independently tested rules."""

from datetime import date
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path

from .domain import IST, utcstamp
from .execution.costs import DEPTH_FRACTION, LATENCY_MS, TARIFF
from .journal import Event
from .protection import LIMITS_BPS, CORRELATION
from .signals.entries import PAPER_RULE, RULES, SHADOW

ADAPTIVE = "nse-adaptive-v2"
BASE = {"setup": "both", "exposure": "regimes", "exit": "target", "sessions": 1, "ridge": False}
HISTORICAL = "adaptive-historical"
FORWARD = "adaptive-forward"
APPROVAL = "adaptive-approval"
PAPER_RELEASE = "paper-release-review"
PAPER_ONLY = "paper-only"
COVERAGE = "adaptive-coverage"
CAPITALS = (1_000_000, 100_000_000)  # paise
CHECKS = ("matched_sessions", "positive_net", "primary_returns", "both_halves", "drawdown",
          "down_market", "double_costs", "benchmark", "confidence", "execution", "comparisons")
EXPOSURE = {"strong": 0.95, "moderate": 0.70, "mixed": 0.40, "weak": 0.20, "stress": 0.0}


def digest(item):
    return sha256(json.dumps(item, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


@lru_cache(maxsize=1)
def implementation():
    root = Path(__file__).resolve().parent
    # Normalize Windows CRLF so a packaged Linux copy has the same identity.
    files = ["domain.py", "policy.py", "worker.py", "journal.py", "risk.py", "protection.py",
             "portfolio.py", "runtime.py", "calendar.py", "data/phases.py", "data/snapshots.py",
             "live.py", "broker.py", "dhan_tokens.py", "data/dhan.py", "data/benchmarks.py", "data/swing_financials.py",
             "data/recorder.py", "data/actions.py", "data/stream.py", "data/upstox.py",
             "data/disclosures.py", "data/archive.py", "settings.py", "store.py", "__init__.py",
             "data/final_closes.py", "data/universe.py", "data/swing_context.py",
             "research/validation.py", "research/tape.py", "research/trials.py",
             "research/backtest.py", "research/evaluate.py", "research/entry_lab.py",
             "research/analysts.py", "research/entry_worker.py"]
    files.extend(p.relative_to(root).as_posix() for name in ("execution", "signals")
                 for p in (root / name).glob("*.py"))
    return digest({path: sha256((root / path).read_text(encoding="utf-8").encode()).hexdigest()
                   for path in sorted(files)})


def binding(parameters, dataset, model=None):
    return {"version": ADAPTIVE, "implementation": implementation(), "parameters": parameters,
            "limits": LIMITS_BPS, "exposures": EXPOSURE, "correlation": CORRELATION,
            "dataset": dataset, "model": digest(model), "cost_model": TARIFF,
            "latency_ms": LATENCY_MS, "depth_divisor": DEPTH_FRACTION}


def valid_parameters(params, *, research=False):
    return bool(isinstance(params, dict) and set(params) in (set(BASE), set(BASE) | {"entry"})
                and isinstance(params.get("entry", "baseline"), str)
                and params.get("entry", "baseline") in RULES
                and (research or params.get("entry") not in SHADOW)
                and params["setup"] in (("both", "breakout", "pullback", "vwap", "orb")
                                        if research else ("both", "breakout", "pullback"))
                and params["exposure"] in ("continuous", "regimes")
                and params["exit"] in ("target", "trail")
                and type(params["sessions"]) is int and 1 <= params["sessions"] <= 5
                and type(params["ridge"]) is bool)


def candidate_id(result):
    return digest({k: v for k, v in result.items() if k != "id"})[:20]


def eligible(result, capital):
    if (not result or result.get("passed") is not True or result.get("version") != ADAPTIVE
            or result.get("id") != candidate_id(result) or capital not in CAPITALS):
        return False
    bound = result.get("binding", {})
    params, dataset = bound.get("parameters"), bound.get("dataset")
    if (not valid_parameters(params) or not isinstance(dataset, str) or len(dataset) != 64
            or bound != binding(params, dataset, result.get("model"))
            or result.get("capital_paise") != capital or not result.get("independent")
            or result.get("matched", 0) < 120 or not result.get("complete")):
        return False
    if not all(result.get("checks", {}).get(k) is True for k in CHECKS):
        return False
    by_capital = result.get("comparisons") or {}
    for size in CAPITALS:
        case = by_capital.get(str(size // 100), {})
        if (not case.get("complete") or case.get("matched") != result["matched"]
                or not all(case.get(k) == result.get(k) and case.get(k) for k in ("start", "end"))
                or not case.get("checks", {}).get("comparisons")):
            return False
        if size == capital and (not case.get("passed") or any(
                result.get(k) != case.get(k) for k in ("metrics", "checks", "confidence", "halves"))):
            return False
    if params["ridge"] and (not result.get("model") or not result.get("ridge_validated")
                            or result["model"].get("pilot") or not result["model"].get("calibration")):
        return False
    if params["sessions"] > 1 and not result.get("overnight_validated"):
        return False
    return True


def paper_parameters(selection):
    # The supervised model and analyst suggestions cannot be selected through
    # the exploratory paper-only route. Those require full historical approval.
    params = (selection.get("binding") or {}).get("parameters")
    return params if params in ({**BASE, "entry": PAPER_RULE},
                                {**BASE, "entry": PAPER_RULE, "sessions": 5}) else BASE


def permission(results, capital):
    approval = results[APPROVAL][1]
    if approval and approval.get("kind") == PAPER_ONLY:
        # This is a pinned exploratory selection without a trained model or historical pass.
        # A replay publishing a new result must never replace these rules.
        if (approval.get("id") != candidate_id(approval)
                or approval.get("capital_paise") != capital
                or not approval.get("approved_day")
                or approval["approved_day"] >= approval.get("start_day", "")):
            return None
        expected = binding(paper_parameters(approval), None)
        if approval.get("binding") != expected:
            # A maintenance review pins the complete new build before deployment.
            # Keep the original start, opening inventory and trial ID. A changed
            # rule, tariff, capital, model or historical approval cannot use it.
            review = results.get(PAPER_RELEASE, (0, None))[1] or {}
            if (not review.get("reason") or review.get("id") != candidate_id(review)
                    or review.get("selection") != approval["id"] or review.get("binding") != expected
                    or not review.get("original_build") or approval.get("binding") != {
                        **expected, "implementation": review["original_build"]}):
                return None
            return {**approval, "binding": expected, "release_review": review["id"]}
        return approval
    historical = results[HISTORICAL][1]
    if (not approval or not eligible(historical, capital) or approval.get("id") != historical["id"]
            or approval.get("binding") != historical["binding"]):
        return None
    return {**approval, "model": historical.get("model")}


def review_paper_release(store, selection, original_build, new_build, reason, now, capital):
    """Explicit private release review. Never invoked by the worker or a replay."""
    records = store.read_many((APPROVAL, PAPER_RELEASE, FORWARD, "paper", "operator-mode"))
    approval = records[APPROVAL][1] or {}
    state = records["paper"][1] or {}
    forward = records[FORWARD][1] or {}
    if (not reason.strip() or approval.get("kind") != PAPER_ONLY or approval.get("id") != selection
            or new_build != implementation() or original_build == new_build
            or (approval.get("binding") or {}).get("implementation") != original_build
            or state.get("initial") != capital or state.get("breakout_approval") not in (None, selection)
            or (records["operator-mode"][1] or {}).get("mode", "paper") != "paper"
            or (forward.get("id") == selection and forward.get("complete") and not forward.get("passed"))):
        raise ValueError("Review the selected paper version, account and both builds.")
    rev, prior = records[PAPER_RELEASE]
    if prior and permission(records, capital):
        return prior
    review = {"selection": selection, "original_build": original_build,
              "binding": binding(paper_parameters(approval), None),
              "at": utcstamp(now), "reason": reason.strip()}
    review["id"] = candidate_id(review)
    if not permission({**records, PAPER_RELEASE: (rev + 1, review)}, capital):
        raise ValueError("The existing intraday rules and cost model must match.")
    event = Event.make("paper_release_reviewed", now, **review)
    if not store.commit(PAPER_RELEASE, rev, review, [event]):
        raise ValueError("Another release was reviewed. Check the current selection.")
    return review


def schedule_paper(store, build, start_day: date, now, capital, *, entry=None, sessions=1):
    """Record the owner's choice once. The exchange clock controls actual activation."""
    records = store.read_many(("paper", APPROVAL, HISTORICAL, PAPER_RELEASE, "operator-mode"))
    if entry not in (None, PAPER_RULE) or (records["operator-mode"][1] or {}).get("mode", "paper") != "paper":
        raise ValueError("Select a supported paper-only configuration while in Paper mode.")
    if type(sessions) is not int or sessions != 1 and (sessions != 5 or entry != PAPER_RULE):
        raise ValueError("Only the approved paper entry rules support conditional five-session holds.")
    params = {**BASE, "entry": entry, "sessions": sessions} if entry else BASE
    state = records["paper"][1] or {}
    if build != implementation() or state.get("initial") != capital:
        raise ValueError("Review the current strategy build and Main Paper capital.")
    rev, previous = records[APPROVAL]
    if previous:
        if previous.get("kind") != PAPER_ONLY:
            raise ValueError("Main Paper already has an approved research version.")
        if permission(records, capital):
            if previous["start_day"] == str(start_day) and paper_parameters(previous) == params:
                return previous
            raise ValueError("Main Paper already has a scheduled start.")
    today = now.astimezone(IST).date()
    if start_day <= today:
        raise ValueError("Choose a future start date in India.")
    if state.get("orders") or any(not p.get("inherited") for p in state.get("positions", {}).values()):
        raise ValueError("Finish outstanding paper orders and strategy positions before switching.")
    value = {
        "kind": PAPER_ONLY, "binding": binding(params, None), "capital_paise": capital,
        "at": utcstamp(now), "approved_day": str(today), "start_day": str(start_day),
        "reason": ("Owner requested improved paper entries and conditional holds up to five sessions"
                   if sessions == 5 else "Owner requested simulated intraday trading during historical verification"),
    }
    value["id"] = candidate_id(value)
    event = Event.make("paper_start_scheduled", now, selection=value)
    if not store.commit(APPROVAL, rev, value, [event]):
        raise ValueError("The paper selection changed. Refresh the dashboard.")
    return value


def approve(store, requested, reason, now):
    records = store.read_many(("paper", HISTORICAL, APPROVAL, FORWARD))
    state = records["paper"][1] or {}
    result = records[HISTORICAL][1]
    if (not eligible(result, state.get("initial")) or result["id"] != requested
            or not reason.strip() or result["end"] >= str(now.astimezone(IST).date())):
        raise ValueError("A current passing independent historical result and a reason are required")
    rev, existing = records[APPROVAL]
    trial = records[FORWARD][1] or {}
    if trial.get("id") == requested and trial.get("complete") and not trial.get("passed"):
        raise ValueError("The failed version needs fresh independent validation")
    if existing and existing.get("id") == requested:
        return existing
    if existing and (state.get("orders") or any(not p.get("inherited") for p in state["positions"].values())):
        raise ValueError("Finish outstanding paper orders and trial positions before changing versions")
    value = {"id": requested, "binding": result["binding"], "reason": reason.strip(),
             "at": utcstamp(now), "approved_day": str(now.astimezone(IST).date())}
    event = Event.make("version_approved", now, candidate=requested, binding=result["binding"])
    if not store.commit(APPROVAL, rev, value, [event]):
        raise ValueError("The evaluation changed. Reload Research.")
    return value
