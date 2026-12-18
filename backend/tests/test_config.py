import pytest
from sqlmodel import create_engine

from backend.config import Settings, dnt_endpoints, otela_head_addrs


@pytest.mark.parametrize(
    "url, expected",
    [
        ("postgresql://u:p@db/x", "postgresql+psycopg2://u:p@db/x"),
        ("postgresql+psycopg2://u:p@db/x", "postgresql+psycopg2://u:p@db/x"),
        ("", ""),
    ],
)
def test_database_url_names_the_driver(url, expected):
    assert Settings(database_url=url).database_url == expected


def test_plain_postgres_url_builds_an_engine_with_the_installed_driver():
    """On SQLAlchemy 2.1 a bare postgresql:// URL loads psycopg, which isn't
    installed, so the app died at startup."""
    url = Settings(database_url="postgresql://u:p@db/x").database_url
    assert create_engine(url).dialect.driver == "psycopg2"


# ── several OpenTela heads ───────────────────────────────────────────────────


def test_one_head_by_default():
    s = Settings(otela_head_addr="http://v1:8092", otela_fixture_path="")
    assert otela_head_addrs(s) == ["http://v1:8092"]
    assert dnt_endpoints(s) == ["http://v1:8092/v1/dnt/table"]


def test_extra_heads_follow_the_primary_cleaned_up():
    """Primary first, then the extras in the order given; trailing slashes,
    blanks and repeats dropped."""
    s = Settings(
        otela_head_addr="http://v1:8092/",
        otela_extra_head_addrs=" http://v2:8080/ ,, http://v1:8092,http://v2:8080",
        otela_fixture_path="",
    )
    assert otela_head_addrs(s) == ["http://v1:8092", "http://v2:8080"]
    assert dnt_endpoints(s) == [
        "http://v1:8092/v1/dnt/table",
        "http://v2:8080/v1/dnt/table",
    ]


def test_extra_heads_env_var(monkeypatch):
    monkeypatch.setenv("OTELA_EXTRA_HEAD_ADDRS", "http://v2:8080")
    assert Settings().otela_extra_head_addrs == "http://v2:8080"


def test_fixture_path_replaces_every_head():
    s = Settings(
        otela_head_addr="http://v1:8092",
        otela_extra_head_addrs="http://v2:8080",
        otela_fixture_path="/tmp/dnt.json",
    )
    assert dnt_endpoints(s) == ["/tmp/dnt.json"]
