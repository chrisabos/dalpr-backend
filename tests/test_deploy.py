import pytest

from app import notify
from app.config import Settings


def test_postgres_url_gets_driver(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@db:5432/alpr")
    assert Settings().database_url == "postgresql+psycopg://u:p@db:5432/alpr"


def test_production_refuses_unsafe_config(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///x.db")
    monkeypatch.setenv("ADMIN_API_KEY", "dev-admin-key")
    with pytest.raises(RuntimeError, match="ADMIN_API_KEY.*Postgres"):
        Settings().check_production()


def test_production_accepts_safe_config(monkeypatch):
    from app.config import BUSINESS_ENV
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@db/alpr")
    monkeypatch.setenv("ADMIN_API_KEY", "x" * 40)
    for n in BUSINESS_ENV:
        monkeypatch.setenv(n, "1")
    Settings().check_production()


def test_production_needs_business_settings(monkeypatch):
    # A server missing deploy/business.env must not quietly sell at the example prices.
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@db/alpr")
    monkeypatch.setenv("ADMIN_API_KEY", "x" * 40)
    monkeypatch.delenv("PRICE_CENTS", raising=False)
    with pytest.raises(RuntimeError, match="PRICE_CENTS"):
        Settings().check_production()


@pytest.mark.parametrize("url", ["https://127.0.0.1/hook", "https://10.0.0.5/x", "https://169.254.169.254/latest",
                                 "https://[::1]/x", "https://localhost/x"])
def test_webhook_to_private_address_refused(url):
    with pytest.raises(notify.DeliveryError, match="non-public"):
        notify.check_public_host(url)


def test_webhook_to_public_ip_allowed():
    notify.check_public_host("https://8.8.8.8/hook")
