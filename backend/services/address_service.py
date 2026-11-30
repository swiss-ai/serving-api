"""Where a user's API key was used from.

An account-activity record, like a list of recent sign-in locations: for
each user, the network addresses their key made inference requests from,
with a request count and first/last time seen per day. Users read their own
list on the usage page (GET /v1/profile/addresses).

Same design as usage_service, which this module follows closely: hits are
aggregated in-process and flushed as UPSERTs, so a burst of a million
requests from one address is a single row. The buffer is per uvicorn worker,
so several may flush the same key; the UPSERT adds counts and widens the
first/last-seen range rather than replacing, so they merge correctly. As
there, an unflushed buffer is lost when a pod restarts.

What is stored is deliberately coarse and bounded:

- IPv4 addresses as they are; IPv6 as the /64 prefix (client_address).
- At most MAX_ADDRESSES_PER_DAY distinct addresses per user per day, the
  rest folded into one "other" row (record_address).
- Rows are kept for RETENTION_DAYS (365) days, then deleted
  (purge_older_than, run from flush at most once a day per process).
"""

import ipaddress
import logging
import threading
import time
from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy import delete as sa_delete, func, select as sa_select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session

from backend.config import get_settings
from backend.models.entities import KeyAddressDaily
from backend.services.usage_service import _get_engine

logger = logging.getLogger(__name__)

# Same meaning and values as in usage_service: hits buffered since the last
# flush before one is triggered, and the longest a buffered hit waits.
FLUSH_THRESHOLD = 25
FLUSH_MAX_AGE_S = 60.0

RETENTION_DAYS = 365

# Distinct addresses kept per user per day; further ones are counted under
# OTHER_ADDRESS. Far above what one person's devices and jobs produce, low
# enough that a key used from a very large number of addresses cannot grow
# the table without bound.
MAX_ADDRESSES_PER_DAY = 200
OTHER_ADDRESS = "other"

# (day, owner_email, address) -> [requests, first_seen, last_seen]
_buffer: dict[tuple[date, str, str], list] = {}
_buffer_lock = threading.Lock()
_requests_since_flush = 0
_last_flush = time.monotonic()
_flush_inflight = False
# The cap's bookkeeping: the distinct addresses this process has counted for
# each user today. Kept across flushes (the cap covers what is already
# written, not only what is buffered) and dropped when the day changes.
# Approximate by design: it is per process and starts empty, so N workers
# can together store up to N x the cap for a user, and a restart resets it.
# That keeps the cap off the database; the bound it gives is still fixed.
_seen_day: Optional[date] = None
_seen: dict[str, set[str]] = {}
_last_purge_day: Optional[date] = None


def client_address(request) -> Optional[str]:
    """The address a request came from, in the form it is stored.

    The first entry of X-Forwarded-For when present: the ingress overwrites
    that header with the address it saw, so the first entry is the client
    as seen at the edge. Without the header (no proxy in front, e.g. local
    development) the peer address of the connection.

    IPv6 is reduced to its /64 prefix, e.g. ``2001:db8:1:2::/64``. Privacy
    extensions rotate the low 64 bits, so one laptop would otherwise show
    up as a new address every day. Returns None when there is nothing
    parsable, in which case nothing is recorded.
    """
    raw = ""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        raw = forwarded.split(",")[0].strip()
    elif request.client is not None:
        raw = request.client.host or ""
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if ip.version == 6:
        # An IPv4 client reported in IPv6 notation (::ffff:192.0.2.1) is
        # the IPv4 address, not a member of one shared /64.
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def network_label(address: str) -> str:
    """The name of the configured network (settings.known_networks) that
    contains this address, or "" when none does. Accepts the stored forms:
    an IPv4 address, an IPv6 /64 prefix, or "other"."""
    try:
        net = ipaddress.ip_network(address, strict=False)
    except ValueError:
        return ""
    for label, cidrs in get_settings().known_networks.items():
        for cidr in cidrs:
            try:
                known = ipaddress.ip_network(cidr, strict=False)
            except ValueError:
                continue  # a typo in configuration must not break the page
            if known.version == net.version and net.subnet_of(known):
                return label
    return ""


def record_address(owner_email: str, address: str, engine=None) -> None:
    """Count one request from this address. Never raises: this is a side
    record and must not break serving."""
    global _requests_since_flush, _flush_inflight, _seen_day, _seen
    try:
        if not owner_email or not address:
            return
        now = datetime.now()
        day = now.date()
        with _buffer_lock:
            if _seen_day != day:
                _seen_day, _seen = day, {}
            seen = _seen.setdefault(owner_email, set())
            if address not in seen:
                if len(seen) >= MAX_ADDRESSES_PER_DAY:
                    address = OTHER_ADDRESS
                else:
                    seen.add(address)
            entry = _buffer.get((day, owner_email, address))
            if entry is None:
                _buffer[(day, owner_email, address)] = [1, now, now]
            else:
                entry[0] += 1
                entry[2] = now
            _requests_since_flush += 1
            # At most one background flush at a time, as in usage_service.
            due = not _flush_inflight and (
                _requests_since_flush >= FLUSH_THRESHOLD
                or time.monotonic() - _last_flush >= FLUSH_MAX_AGE_S
            )
            if due:
                _flush_inflight = True
        if due:
            threading.Thread(target=flush, args=(engine,), daemon=True).start()
    except Exception:
        logger.warning("record_address failed", exc_info=True)


def flush(engine=None) -> int:
    """Persist and clear the buffer. Returns the number of rows written.

    The buffer is swapped out under the lock before any I/O, so requests
    arriving mid-flush accumulate into a fresh buffer instead of being lost
    or double counted.
    """
    global _buffer, _requests_since_flush, _last_flush, _flush_inflight
    with _buffer_lock:
        _requests_since_flush = 0
        _last_flush = time.monotonic()
        _flush_inflight = False
        if not _buffer:
            return 0
        pending, _buffer = _buffer, {}

    engine = engine or _get_engine()
    if engine is None:
        return 0
    rows = [
        {
            "day": day,
            "owner_email": email,
            "address": address,
            "requests": entry[0],
            "first_seen": entry[1],
            "last_seen": entry[2],
        }
        for (day, email, address), entry in pending.items()
    ]
    # Deterministic row order so concurrent flushes (other workers, other
    # pods) acquire row locks in the same sequence; unordered batches
    # deadlock against each other under load (see the same sort in
    # usage_service.flush).
    rows.sort(key=lambda r: (r["day"], r["owner_email"], r["address"]))
    try:
        table = KeyAddressDaily.__table__
        stmt = pg_insert(KeyAddressDaily).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=["day", "owner_email", "address"],
            set_={
                "requests": table.c.requests + stmt.excluded.requests,
                # least/greatest rather than keep/overwrite: workers flush
                # in no particular order, and a re-buffered batch can land
                # after a newer one.
                "first_seen": func.least(table.c.first_seen, stmt.excluded.first_seen),
                "last_seen": func.greatest(table.c.last_seen, stmt.excluded.last_seen),
            },
        )
        with Session(engine) as session:
            session.exec(stmt)
            session.commit()
    except Exception:
        # Put the hits back so the next flush retries them. Deliberately
        # not re-armed toward the threshold, for the reason given in
        # usage_service.flush: against an unhealthy DB that turns every
        # request into another flush attempt. The max-age timer retries.
        logger.warning("address flush failed; re-buffering", exc_info=True)
        with _buffer_lock:
            for key, entry in pending.items():
                current = _buffer.get(key)
                if current is None:
                    _buffer[key] = entry
                else:
                    current[0] += entry[0]
                    current[1] = min(current[1], entry[1])
                    current[2] = max(current[2], entry[2])
        return 0
    _purge_if_due(engine)
    return len(rows)


def _purge_if_due(engine) -> None:
    """Apply retention at most once a day per process, on the back of a
    flush that just succeeded (so the DB is known to be reachable)."""
    global _last_purge_day
    today = date.today()
    with _buffer_lock:
        if _last_purge_day == today:
            return
        _last_purge_day = today
    try:
        purge_older_than(engine)
    except Exception:
        logger.warning("address retention purge failed", exc_info=True)


def purge_older_than(engine, days: int = RETENTION_DAYS) -> int:
    """Delete rows for days more than `days` back. Returns the number of
    rows deleted."""
    cutoff = date.today() - timedelta(days=days)
    with Session(engine) as session:
        result = session.exec(
            sa_delete(KeyAddressDaily).where(KeyAddressDaily.day < cutoff)
        )
        session.commit()
        return result.rowcount or 0


_geo_reader = None
_geo_reader_path = None


def _geo_lookup():
    """The country database reader, opened once, or None when no database is
    configured or it cannot be opened. Optional by design: without it the
    page simply shows no country."""
    global _geo_reader, _geo_reader_path
    path = get_settings().geoip_db_path
    if not path:
        return None
    if _geo_reader is not None and _geo_reader_path == path:
        return _geo_reader
    try:
        import maxminddb

        _geo_reader = maxminddb.open_database(path)
        _geo_reader_path = path
    except Exception:
        logger.warning("country database %s could not be opened", path, exc_info=True)
        _geo_reader, _geo_reader_path = None, path
        return None
    return _geo_reader


def country_code(address: str) -> str:
    """ISO 3166-1 alpha-2 country of an address in its stored form (an IPv4
    address or an IPv6 /64 prefix), from the local database at
    settings.geoip_db_path. "" when unknown, private, or no database is
    configured. The lookup is local: no address leaves the service."""
    try:
        ip = ipaddress.ip_network(address, strict=False).network_address
    except ValueError:
        return ""
    if ip.is_private or ip.is_loopback or ip.is_link_local:
        return ""
    reader = _geo_lookup()
    if reader is None:
        return ""
    try:
        record = reader.get(str(ip)) or {}
    except Exception:
        return ""
    for field in ("country", "registered_country"):
        code = (record.get(field) or {}).get("iso_code")
        if isinstance(code, str) and len(code) == 2:
            return code.upper()
    return ""


def addresses_for_user(engine, owner_email: str, days: int = 30) -> list[dict]:
    """One user's own addresses over the window, most recently seen first.

    A window longer than RETENTION_DAYS is accepted but returns no more
    than what is retained.
    """
    flush(engine)  # so the caller's own just-made requests are included
    since = date.today() - timedelta(days=max(1, days) - 1)
    query = (
        sa_select(
            KeyAddressDaily.address,
            func.sum(KeyAddressDaily.requests),
            func.min(KeyAddressDaily.first_seen),
            func.max(KeyAddressDaily.last_seen),
        )
        .where(KeyAddressDaily.day >= since)
        .where(KeyAddressDaily.owner_email == owner_email)
        .group_by(KeyAddressDaily.address)
    )
    with Session(engine) as session:
        rows = session.exec(query).all()
    out = [
        {
            "address": address,
            "network": network_label(address),
            "country": country_code(address),
            "requests": int(reqs or 0),
            "first_seen": first.isoformat() if first else None,
            "last_seen": last.isoformat() if last else None,
        }
        for address, reqs, first, last in rows
    ]
    out.sort(key=lambda r: r["last_seen"] or "", reverse=True)
    return out
