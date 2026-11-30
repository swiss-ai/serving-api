"""The "Where your key was used" record: address normalisation, network
labels, the buffered writer against migrated Postgres, and the endpoint.

`client` and `engine` come from conftest.py.
"""

import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import Session, select

from backend.models.entities import KeyAddressDaily
from backend.services import address_service
from backend.services.address_service import client_address, network_label


def _request(xff=None, peer="198.51.100.9"):
    headers = {} if xff is None else {"x-forwarded-for": xff}
    client = None if peer is None else SimpleNamespace(host=peer)
    return SimpleNamespace(headers=headers, client=client)


def _email():
    return f"addr-{uuid.uuid4().hex[:8]}@example.org"


@pytest.fixture(autouse=True)
def clean_addresses(engine, monkeypatch):
    """Each test starts with an empty buffer and cap state, and never
    flushes in the background: a threshold no test reaches, and a flush
    here so the max-age timer has just been reset."""
    monkeypatch.setattr(address_service, "FLUSH_THRESHOLD", 10**9)

    def reset():
        address_service.flush(engine)
        address_service._seen = {}
        with Session(engine) as session:
            for r in session.exec(select(KeyAddressDaily)).all():
                session.delete(r)
            session.commit()

    reset()
    yield
    reset()


# ---------- client_address ----------


def test_client_address_takes_first_forwarded_entry():
    assert client_address(_request("203.0.113.7, 10.0.0.1, 10.0.0.2")) == "203.0.113.7"
    assert client_address(_request(" 203.0.113.7 ")) == "203.0.113.7"


def test_client_address_falls_back_to_peer():
    assert client_address(_request(None, peer="198.51.100.9")) == "198.51.100.9"


def test_client_address_folds_ipv6_to_its_64():
    a = client_address(_request("2001:db8:1:2:aaaa:bbbb:cccc:dddd"))
    b = client_address(_request("2001:db8:1:2:1111:2222:3333:4444"))
    assert a == b == "2001:db8:1:2::/64"
    assert client_address(_request("2001:db8:1:3::1")) == "2001:db8:1:3::/64"


def test_client_address_unwraps_ipv4_mapped_ipv6():
    assert client_address(_request("::ffff:203.0.113.7")) == "203.0.113.7"


@pytest.mark.parametrize("xff", ["not-an-ip", "unknown, 203.0.113.7", "999.1.1.1", ","])
def test_client_address_rejects_garbage(xff):
    assert client_address(_request(xff)) is None


def test_client_address_none_without_header_or_peer():
    assert client_address(_request(None, peer=None)) is None
    # Starlette's TestClient reports this as the peer.
    assert client_address(_request(None, peer="testclient")) is None


# ---------- network_label ----------


def test_network_label_default_names_private_ranges():
    assert network_label("10.1.2.3") == "internal"
    assert network_label("172.20.0.1") == "internal"
    assert network_label("192.168.1.1") == "internal"
    assert network_label("fd00:1:2:3::/64") == "internal"
    assert network_label("203.0.113.7") == ""
    assert network_label("2001:db8:1:2::/64") == ""
    assert network_label("other") == ""


def test_network_label_reads_configured_networks(monkeypatch):
    from backend.config import get_settings

    monkeypatch.setenv(
        "KNOWN_NETWORKS",
        '{"campus": ["203.0.113.0/24", "2001:db8::/32", "not-a-cidr"]}',
    )
    get_settings.cache_clear()
    try:
        assert network_label("203.0.113.7") == "campus"
        assert network_label("2001:db8:1:2::/64") == "campus"
        assert network_label("10.1.2.3") == ""  # the default was replaced
    finally:
        monkeypatch.delenv("KNOWN_NETWORKS")
        get_settings.cache_clear()


# ---------- buffer, flush, read-back ----------


def test_addresses_accumulate_and_upsert(engine):
    me, other = _email(), _email()
    for _ in range(3):
        address_service.record_address(me, "203.0.113.7")
    address_service.record_address(me, "10.0.0.5")
    address_service.record_address(other, "203.0.113.7")
    assert address_service.flush(engine) == 3

    first_pass = {
        r["address"]: r for r in address_service.addresses_for_user(engine, me, 1)
    }

    # A second window for the same key must add, not replace.
    address_service.record_address(me, "203.0.113.7")
    assert address_service.flush(engine) == 1

    rows = address_service.addresses_for_user(engine, me, days=1)
    by_address = {r["address"]: r for r in rows}
    assert set(by_address) == {"203.0.113.7", "10.0.0.5"}  # only my rows
    hit = by_address["203.0.113.7"]
    assert hit["requests"] == 4
    assert hit["network"] == ""
    assert by_address["10.0.0.5"]["network"] == "internal"
    # The earliest first_seen survives the second flush; last_seen moves on.
    assert hit["first_seen"] == first_pass["203.0.113.7"]["first_seen"]
    assert hit["last_seen"] > first_pass["203.0.113.7"]["last_seen"]
    assert hit["first_seen"] < hit["last_seen"]
    # Most recently seen first.
    assert [r["address"] for r in rows] == ["203.0.113.7", "10.0.0.5"]


def test_read_includes_unflushed_hits(engine):
    me = _email()
    address_service.record_address(me, "203.0.113.7")
    rows = address_service.addresses_for_user(engine, me, days=1)
    assert [(r["address"], r["requests"]) for r in rows] == [("203.0.113.7", 1)]


def test_read_aggregates_days_within_the_window(engine):
    me = _email()
    today = date.today()
    now = datetime.now()
    with Session(engine) as session:
        for back, requests in ((0, 2), (3, 5), (40, 7)):
            seen = now - timedelta(days=back)
            session.add(
                KeyAddressDaily(
                    day=today - timedelta(days=back),
                    owner_email=me,
                    address="203.0.113.7",
                    requests=requests,
                    first_seen=seen,
                    last_seen=seen,
                )
            )
        session.commit()

    (week,) = address_service.addresses_for_user(engine, me, days=7)
    assert week["requests"] == 7
    assert week["first_seen"] == (now - timedelta(days=3)).isoformat()
    assert week["last_seen"] == now.isoformat()
    (today_only,) = address_service.addresses_for_user(engine, me, days=1)
    assert today_only["requests"] == 2
    (quarter,) = address_service.addresses_for_user(engine, me, days=90)
    assert quarter["requests"] == 14


def test_record_ignores_incomplete_hits(engine):
    address_service.record_address("", "203.0.113.7")
    address_service.record_address(_email(), "")
    assert address_service.flush(engine) == 0


def test_failed_flush_rebuffers(engine):
    me = _email()
    address_service.record_address(me, "203.0.113.7")
    assert address_service.flush("not an engine") == 0  # must not raise
    address_service.record_address(me, "203.0.113.7")
    assert address_service.flush(engine) == 1
    (row,) = address_service.addresses_for_user(engine, me, days=1)
    assert row["requests"] == 2


def test_distinct_addresses_per_day_are_capped(engine, monkeypatch):
    monkeypatch.setattr(address_service, "MAX_ADDRESSES_PER_DAY", 3)
    me, other = _email(), _email()
    for i in range(1, 7):
        address_service.record_address(me, f"203.0.113.{i}")
    # The cap survives a flush: it covers what is written, not just buffered.
    address_service.flush(engine)
    address_service.record_address(me, "203.0.113.99")
    # An address already counted keeps its own row past the cap.
    address_service.record_address(me, "203.0.113.1")
    # The cap is per user.
    address_service.record_address(other, "203.0.113.50")

    mine = {
        r["address"]: r["requests"]
        for r in address_service.addresses_for_user(engine, me, days=1)
    }
    assert mine == {
        "203.0.113.1": 2,
        "203.0.113.2": 1,
        "203.0.113.3": 1,
        "other": 4,
    }
    theirs = address_service.addresses_for_user(engine, other, days=1)
    assert [r["address"] for r in theirs] == ["203.0.113.50"]


# ---------- retention ----------


def test_purge_removes_only_rows_past_retention(engine):
    me = _email()
    today = date.today()
    with Session(engine) as session:
        for back in (0, 364, 365, 366, 500):
            session.add(
                KeyAddressDaily(
                    day=today - timedelta(days=back),
                    owner_email=me,
                    address="203.0.113.7",
                    requests=1,
                )
            )
        session.commit()

    assert address_service.purge_older_than(engine) == 2
    with Session(engine) as session:
        left = session.exec(
            select(KeyAddressDaily.day).where(KeyAddressDaily.owner_email == me)
        ).all()
    assert sorted(today - d for d in left) == [
        timedelta(days=0),
        timedelta(days=364),
        timedelta(days=365),
    ]
    assert address_service.purge_older_than(engine, days=10) == 2


def test_flush_purges_once_a_day(engine, monkeypatch):
    calls = []
    monkeypatch.setattr(
        address_service, "purge_older_than", lambda engine: calls.append(1)
    )
    monkeypatch.setattr(address_service, "_last_purge_day", None)
    me = _email()
    for _ in range(3):
        address_service.record_address(me, "203.0.113.7")
        address_service.flush(engine)
    assert calls == [1]


# ---------- recording point and endpoint ----------


@pytest.fixture()
def signed_in_as(client, monkeypatch):
    """Make every IdP access token resolve to the given email."""
    from backend.routers import profile as profile_router

    def _as(email):
        monkeypatch.setattr(
            profile_router,
            "get_profile_from_accesstoken",
            lambda access_token: {"email": email, "sub": "test"},
        )
        return {"Authorization": "Bearer idp-access-token"}

    return _as


def _inference_call(client, key, xff):
    """A request that only the API-key check decides (see test_signup_flow):
    401 when the key is rejected, 404 for the unknown model when accepted."""
    return client.post(
        "/v1/tokenize",
        headers={"Authorization": f"Bearer {key}", "X-Forwarded-For": xff},
        json={"model": "key-check"},
    ).status_code


def test_inference_request_records_the_callers_address(client, signed_in_as):
    me = _email()
    headers = signed_in_as(me)
    key = client.get("/v1/profile", headers=headers).json()["api_key"]

    assert _inference_call(client, key, "203.0.113.7, 10.0.0.1") == 404
    assert _inference_call(client, key, "203.0.113.7") == 404
    assert _inference_call(client, key, "2001:db8:1:2::abcd") == 404

    body = client.get("/v1/profile/addresses?days=1", headers=headers).json()
    assert body["days"] == 1
    assert body["user"] == me
    assert {a["address"]: a["requests"] for a in body["addresses"]} == {
        "203.0.113.7": 2,
        "2001:db8:1:2::/64": 1,
    }
    assert set(body["addresses"][0]) == {
        "address",
        "network",
        "country",
        "requests",
        "first_seen",
        "last_seen",
    }


def test_rejected_key_records_nothing(client, engine):
    assert _inference_call(client, "sk-rc-not-a-real-key", "203.0.113.200") == 401
    assert address_service.flush(engine) == 0


def test_endpoint_shows_only_the_callers_rows(client, engine, signed_in_as):
    me, other = _email(), _email()
    address_service.record_address(me, "203.0.113.7")
    address_service.record_address(other, "198.51.100.1")

    mine = client.get("/v1/profile/addresses", headers=signed_in_as(me)).json()
    assert mine["days"] == 30
    assert [a["address"] for a in mine["addresses"]] == ["203.0.113.7"]

    theirs = client.get("/v1/profile/addresses", headers=signed_in_as(other)).json()
    assert [a["address"] for a in theirs["addresses"]] == ["198.51.100.1"]

    nobody = client.get("/v1/profile/addresses", headers=signed_in_as(_email()))
    assert nobody.json()["addresses"] == []


@pytest.mark.parametrize("days", [0, -1, 366])
def test_endpoint_validates_days(client, signed_in_as, days):
    response = client.get(
        f"/v1/profile/addresses?days={days}", headers=signed_in_as(_email())
    )
    assert response.status_code == 422


def test_endpoint_requires_a_valid_token(client, monkeypatch):
    from backend.routers import profile as profile_router

    def reject(access_token):
        raise Exception("Invalid access token: 401")

    monkeypatch.setattr(profile_router, "get_profile_from_accesstoken", reject)
    response = client.get(
        "/v1/profile/addresses", headers={"Authorization": "Bearer bad"}
    )
    assert response.status_code == 401


# ---------- country ----------


class _FakeReader:
    def __init__(self, table):
        self._table = table

    def get(self, ip):
        return self._table.get(ip)


def test_country_code_from_local_database(monkeypatch):
    reader = _FakeReader(
        {
            "9.9.9.9": {"country": {"iso_code": "CH"}},
            "2620:fe::": {"registered_country": {"iso_code": "de"}},
            "1.1.1.1": {"country": {}},
        }
    )
    monkeypatch.setattr(address_service, "_geo_lookup", lambda: reader)
    assert address_service.country_code("9.9.9.9") == "CH"
    # a stored IPv6 /64 is looked up by its network address
    assert address_service.country_code("2620:fe::/64") == "DE"
    assert address_service.country_code("1.1.1.1") == ""
    assert address_service.country_code("8.8.4.4") == ""  # not in the database


def test_country_code_without_a_database_or_for_local_addresses(monkeypatch):
    monkeypatch.setattr(address_service, "_geo_lookup", lambda: None)
    assert address_service.country_code("9.9.9.9") == ""

    def must_not_be_called():
        raise AssertionError("private addresses are never looked up")

    monkeypatch.setattr(address_service, "_geo_lookup", must_not_be_called)
    assert address_service.country_code("10.1.2.3") == ""
    assert address_service.country_code("fd00::/64") == ""
    assert address_service.country_code("other") == ""


def test_unreadable_database_is_not_fatal(monkeypatch, tmp_path):
    from backend.config import get_settings

    monkeypatch.setenv("GEOIP_DB_PATH", str(tmp_path / "missing.mmdb"))
    get_settings.cache_clear()
    try:
        assert address_service.country_code("9.9.9.9") == ""
    finally:
        monkeypatch.delenv("GEOIP_DB_PATH")
        get_settings.cache_clear()
