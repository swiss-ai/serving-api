"""Per-user token accounting.

Every request contributes; the numbers are small integers kept forever. This
is deliberately separate from Langfuse tracing, which records prompts and
completions for a named user over a bounded period: at expected traffic,
routing accounting through Langfuse costs ~11 KB of blob storage per request
to record four integers (>1 TB/day), so the two now use different stores.

Writes are aggregated in-process and flushed as UPSERTs, the same shape
MetricsCollector uses for perf_benchmark: a burst of a million calls from one
user against one model collapses into a single row. The buffer is per uvicorn
worker, so several may flush the same key — the UPSERT adds rather than
replaces, so they merge correctly.

Known limit: an unflushed buffer is lost when a pod restarts, which with
`maxSurge: 0` deploys happens regularly. Moving the accumulator to Redis
fixes that and lets pods share one counter; the table and read paths do not
change when we do. See docs 07-usage-admin.
"""

import logging
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy import func, select as sa_select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session

from backend.config import get_settings
from backend.models.entities import UsageDaily

logger = logging.getLogger(__name__)

# Requests buffered since the last flush before one is triggered. Counted per
# request, not per distinct (day, user, model) key — a burst from a single
# user must flush just as promptly as scattered traffic. Low enough that a
# quiet instance still persists promptly, high enough that a busy one is not
# writing per request.
FLUSH_THRESHOLD = 25
# A buffered count never waits longer than this for the threshold, bounding
# what a pod restart can lose on a quiet instance.
FLUSH_MAX_AGE_S = 60.0

_buffer: dict[tuple[date, str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
_buffer_lock = threading.Lock()
_requests_since_flush = 0
_last_flush = time.monotonic()
_flush_inflight = False
_engine = None


def _get_engine():
    """Lazy: this module is imported long before settings/DB are ready."""
    global _engine
    if _engine is None:
        from sqlmodel import create_engine

        settings = get_settings()
        if not settings.database_url:
            return None
        _engine = create_engine(settings.database_url, pool_pre_ping=True)
    return _engine


def record_usage(
    owner_email: str,
    model: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    engine=None,
) -> None:
    """Count one request. Never raises — accounting must not break serving."""
    global _requests_since_flush, _flush_inflight
    try:
        if not owner_email or not model:
            return
        key = (date.today(), owner_email, model)
        with _buffer_lock:
            entry = _buffer[key]
            entry[0] += 1
            entry[1] += int(prompt_tokens or 0)
            entry[2] += int(completion_tokens or 0)
            _requests_since_flush += 1
            # At most one background flush at a time; without the guard,
            # every request past the threshold would spawn a thread until
            # the first one swapped the buffer out.
            due = not _flush_inflight and (
                _requests_since_flush >= FLUSH_THRESHOLD
                or time.monotonic() - _last_flush >= FLUSH_MAX_AGE_S
            )
            if due:
                _flush_inflight = True
        if due:
            threading.Thread(target=flush, args=(engine,), daemon=True).start()
    except Exception:
        logger.warning("record_usage failed", exc_info=True)


def flush(engine=None) -> int:
    """Persist and clear the buffer. Returns the number of rows written.

    The buffer is swapped out under the lock before any I/O, so requests
    arriving mid-flush accumulate into a fresh buffer instead of being lost
    or double counted.
    """
    global _buffer, _requests_since_flush, _last_flush, _flush_inflight
    with _buffer_lock:
        # Counters reset at swap time, and the inflight guard drops with
        # them: once the buffer is swapped there is nothing further for a
        # concurrent flush to double-write (the UPSERT adds), so the guard
        # only needs to cover the record→swap window where thread spam
        # was possible.
        _requests_since_flush = 0
        _last_flush = time.monotonic()
        _flush_inflight = False
        if not _buffer:
            return 0
        pending, _buffer = _buffer, defaultdict(lambda: [0, 0, 0])

    engine = engine or _get_engine()
    if engine is None:
        return 0
    now = datetime.now()
    rows = [
        {
            "day": day,
            "owner_email": email,
            "model": model,
            "requests": counts[0],
            "prompt_tokens": counts[1],
            "completion_tokens": counts[2],
            "updated_at": now,
        }
        for (day, email, model), counts in pending.items()
    ]
    # Deterministic row order so concurrent flushes (other workers, other
    # pods) acquire row locks in the same sequence; unordered batches
    # deadlock against each other under load (2026-08-09 prod incident).
    rows.sort(key=lambda r: (r["day"], r["owner_email"], r["model"]))
    try:
        stmt = pg_insert(UsageDaily).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=["day", "owner_email", "model"],
            set_={
                "requests": UsageDaily.__table__.c.requests + stmt.excluded.requests,
                "prompt_tokens": UsageDaily.__table__.c.prompt_tokens
                + stmt.excluded.prompt_tokens,
                "completion_tokens": UsageDaily.__table__.c.completion_tokens
                + stmt.excluded.completion_tokens,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        with Session(engine) as session:
            session.exec(stmt)
            session.commit()
        return len(rows)
    except Exception:
        # Put the counts back so the next flush retries them rather than
        # silently dropping a window of usage.
        logger.warning("usage flush failed; re-buffering", exc_info=True)
        with _buffer_lock:
            for (day, email, model), counts in pending.items():
                entry = _buffer[(day, email, model)]
                entry[0] += counts[0]
                entry[1] += counts[1]
                entry[2] += counts[2]
            # Deliberately not re-armed toward the threshold: when the DB is
            # unhealthy, counting the failed batch again turns every incoming
            # request into another flush attempt, and the retry storm holds
            # connections the rest of the system needs. The max-age timer
            # retries within FLUSH_MAX_AGE_S regardless.
        return 0


def _window_start(days: int) -> date:
    return date.today() - timedelta(days=max(1, days) - 1)


def _totals(engine, days: int, group_col, owner_email: Optional[str] = None):
    """Aggregate the window, grouped by the given column."""
    flush(engine)  # so the caller's own just-made requests are included
    since = _window_start(days)
    query = (
        sa_select(
            group_col,
            func.sum(UsageDaily.requests),
            func.sum(UsageDaily.prompt_tokens),
            func.sum(UsageDaily.completion_tokens),
            func.max(UsageDaily.updated_at),
        )
        .where(UsageDaily.day >= since)
        .group_by(group_col)
    )
    if owner_email is not None:
        query = query.where(UsageDaily.owner_email == owner_email)
    with Session(engine) as session:
        return session.exec(query).all()


def _shape(rows, key_name):
    out = [
        {
            key_name: key,
            "requests": int(reqs or 0),
            "prompt_tokens": int(pin or 0),
            "completion_tokens": int(pout or 0),
            "total_tokens": int(pin or 0) + int(pout or 0),
            "last_active": last.isoformat() if last else None,
        }
        for key, reqs, pin, pout, last in rows
    ]
    out.sort(key=lambda r: -r["requests"])
    return out


def usage_by_user(engine, days: int = 30) -> list[dict]:
    return _shape(_totals(engine, days, UsageDaily.owner_email), "user")


def usage_by_model(engine, days: int = 30) -> list[dict]:
    return _shape(_totals(engine, days, UsageDaily.model), "model")


def usage_for_user(engine, owner_email: str, days: int = 30) -> list[dict]:
    """One user's own usage, broken down by model."""
    return _shape(
        _totals(engine, days, UsageDaily.model, owner_email=owner_email), "model"
    )


# ---------- institution and platform-wide views ----------

# An institution is the registrable domain of the account's email address.
# Names for the domains we expect; any other domain is shown as itself.
INSTITUTION_NAMES = {
    "ethz.ch": "ETH Zurich",
    "epfl.ch": "EPFL",
    "cscs.ch": "CSCS",
    "uzh.ch": "University of Zurich",
    "unibe.ch": "University of Bern",
    "unibas.ch": "University of Basel",
    "unil.ch": "University of Lausanne",
    "unige.ch": "University of Geneva",
    "usi.ch": "USI",
    "hevs.ch": "HES-SO Valais-Wallis",
    "zhaw.ch": "ZHAW",
    "psi.ch": "PSI",
}
# Mail providers say nothing about where someone works.
PERSONAL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "yahoo.com",
        "icloud.com",
        "proton.me",
        "protonmail.com",
        "gmx.ch",
        "bluewin.ch",
    }
)
# Second-level suffixes under which the organisation is the third label.
_TWO_LABEL_SUFFIXES = frozenset({"ac.uk", "co.uk", "ac.at", "ac.jp", "edu.au"})
# The institution leaderboard is public. A domain with fewer users than this
# would publish what is close to one person's usage, so it is folded into
# "Other" together with the personal mail providers.
INSTITUTION_MIN_USERS = 3
OTHER_INSTITUTION = "Other"


def institution_domain(email: str) -> str:
    """Registrable domain of an address: a@student.ethz.ch -> ethz.ch."""
    labels = (email or "").rpartition("@")[2].lower().strip(".").split(".")
    keep = 3 if ".".join(labels[-2:]) in _TWO_LABEL_SUFFIXES else 2
    return ".".join(labels[-keep:])


def usage_by_institution(engine, days: int = 30) -> list[dict]:
    """Usage grouped by the users' institution, ranked by total tokens."""
    groups: dict[str, dict] = {}
    for row in usage_by_user(engine, days):
        domain = institution_domain(row["user"])
        group = groups.setdefault(
            domain,
            {
                "users": 0,
                "requests": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "last_active": None,
            },
        )
        _add(group, row)
        group["users"] += 1

    out: dict[str, dict] = {}
    for domain, group in groups.items():
        named = (
            domain
            and domain not in PERSONAL_DOMAINS
            and group["users"] >= INSTITUTION_MIN_USERS
        )
        name = INSTITUTION_NAMES.get(domain, domain) if named else OTHER_INSTITUTION
        if name in out:
            _add(out[name], group)
            out[name]["users"] += group["users"]
        else:
            out[name] = {"institution": name, "domain": domain if named else None}
            out[name].update(group)
    rows = list(out.values())
    for row in rows:
        row["total_tokens"] = row["prompt_tokens"] + row["completion_tokens"]
    rows.sort(key=lambda r: -r["total_tokens"])
    return rows


def _add(target: dict, source: dict) -> None:
    for key in ("requests", "prompt_tokens", "completion_tokens"):
        target[key] += source[key]
    # ISO timestamps from one clock compare correctly as strings.
    target["last_active"] = max(
        filter(None, (target["last_active"], source["last_active"])), default=None
    )


def platform_usage(engine, days: int = 30) -> dict:
    """Whole-platform totals: one entry per calendar day, oldest first, plus
    totals for today, the last 7 days and the last 30 days.

    usage_daily is aggregated by day, so a day is the finest resolution.
    """
    flush(engine)
    sums = (
        func.sum(UsageDaily.requests),
        func.sum(UsageDaily.prompt_tokens),
        func.sum(UsageDaily.completion_tokens),
        func.count(func.distinct(UsageDaily.owner_email)),
    )

    def shape(reqs, pin, pout, users) -> dict:
        return {
            "requests": int(reqs or 0),
            "prompt_tokens": int(pin or 0),
            "completion_tokens": int(pout or 0),
            "total_tokens": int(pin or 0) + int(pout or 0),
            "active_users": int(users or 0),
        }

    since = _window_start(days)
    with Session(engine) as session:
        by_day = {
            day: shape(*rest)
            for day, *rest in session.exec(
                sa_select(UsageDaily.day, *sums)
                .where(UsageDaily.day >= since)
                .group_by(UsageDaily.day)
            ).all()
        }
        # Distinct users cannot be summed across days, so each window is
        # counted by its own query.
        windows = {
            name: shape(
                *session.exec(
                    sa_select(*sums).where(UsageDaily.day >= _window_start(span))
                ).one()
            )
            for name, span in (("day", 1), ("week", 7), ("month", 30))
        }
    series = []
    for offset in range((date.today() - since).days + 1):
        day = since + timedelta(days=offset)
        series.append({"day": day.isoformat(), **by_day.get(day, shape(0, 0, 0, 0))})
    return {"days": days, "series": series, "windows": windows}
