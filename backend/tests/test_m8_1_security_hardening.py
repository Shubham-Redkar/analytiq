"""M8.1 Production Security & Reliability Hardening regression test suite."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from app.analysis.contracts import ColumnContext, DatasetAnalyticalContext
from app.analysis.sql_validator import SQLSecurityValidator
from app.core.config import Settings
from app.core.rate_limit import SlidingWindowRateLimiter, rate_limiter
from app.main import create_app
from app.schemas.auth import LoginRequest
from app.services.parser import DatasetParser, ParseValidationError
from app.services.storage import StorageSecurityError, StorageService
from fastapi.testclient import TestClient


def test_production_config_fails_fast_on_insecure_settings() -> None:
    """Insecure production settings must fail validation at startup."""
    base = {
        "_env_file": None,
        "environment": "production",
        "debug": False,
        "postgres_password": "strong-prod-password",
        "cookie_secure": True,
        "llm_provider": "ollama",
        "cors_origins": ["https://app.example.com"],
        "trusted_hosts": ["app.example.com"],
        "google_oauth_enabled": False,
    }
    valid = Settings(**base)  # type: ignore[arg-type]
    assert "strong-prod-password" not in repr(valid)

    for bad_override in [
        {"debug": True},
        {"postgres_password": ""},
        {"cookie_secure": False},
        {"llm_provider": "mock"},
        {"cors_origins": ["*"]},
        {"trusted_hosts": ["*"]},
    ]:
        with pytest.raises(ValueError):
            Settings(**{**base, **bad_override})  # type: ignore[arg-type]


def test_security_headers_trusted_host_and_login_password_bounds() -> None:
    """Responses include security headers, X-Request-ID, and reject spoofed Host."""
    app = create_app()
    client = TestClient(app, base_url="http://localhost")

    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "DENY"
    assert resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert "geolocation=()" in resp.headers.get("Permissions-Policy", "")
    assert resp.headers.get("X-Request-ID")

    bad_host = client.get("/api/v1/health", headers={"Host": "evil.attacker.example"})
    assert bad_host.status_code == 400

    with pytest.raises(ValueError):
        LoginRequest(email="user@example.com", password="x" * 200)


def test_rate_limiter_enforces_limits_and_bounds_keys() -> None:
    """SlidingWindowRateLimiter enforces limits, sets Retry-After, and bounds memory."""
    limiter = SlidingWindowRateLimiter(max_keys=100)
    limiter.check_and_record("ip:1.2.3.4", limit=2, window_seconds=60)
    limiter.check_and_record("ip:1.2.3.4", limit=2, window_seconds=60)
    with pytest.raises(Exception) as exc_info:
        limiter.check_and_record("ip:1.2.3.4", limit=2, window_seconds=60)
    assert getattr(exc_info.value, "status_code", None) == 429
    assert int(getattr(exc_info.value, "headers", {}).get("Retry-After", "0")) >= 1

    # Bounded key eviction
    for i in range(150):
        limiter.check_and_record(f"bulk:{i}", limit=5, window_seconds=60)
    assert len(limiter._buckets) <= 100
    rate_limiter.clear()


def test_xlsx_rejects_macros_and_external_links_and_storage_blocks_traversal(
    tmp_path: Path,
) -> None:
    """XLSX ingestion blocks VBA macros/external links; storage blocks path traversal."""
    parser = DatasetParser()

    for bad_entry in ("xl/vbaProject.bin", "xl/externalLinks/externalLink1.xml"):
        xlsx_path = tmp_path / "malicious.xlsx"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr(bad_entry, b"malicious-payload")
        xlsx_path.write_bytes(buf.getvalue())

        with pytest.raises(ParseValidationError):
            parser._parse_xlsx(xlsx_path, tmp_path / "out.parquet")

    storage = StorageService(root_path=tmp_path / "storage")
    with pytest.raises(StorageSecurityError):
        storage._validate_path_within_root(tmp_path / "outside.parquet")


def test_sql_validator_blocks_adversarial_mutations_and_external_access() -> None:
    """SQLSecurityValidator denies mutations, system commands, and file readers."""
    validator = SQLSecurityValidator()
    ctx = DatasetAnalyticalContext(
        dataset_name="Sales",
        row_count=100,
        column_count=2,
        columns=[
            ColumnContext(name="order_id", physical_type="BIGINT", logical_type="integer"),
            ColumnContext(name="revenue", physical_type="DOUBLE", logical_type="float"),
        ],
    )
    adversarial_queries = [
        "DROP TABLE dataset",
        "DELETE FROM dataset WHERE order_id = 1",
        "ATTACH 'evil.db' AS evil",
        "COPY dataset TO '/tmp/out.csv'",
        "PRAGMA database_list",
        "SET enable_external_access = true",
        "SELECT * FROM read_parquet('/etc/passwd')",
        "SELECT 1; DROP TABLE dataset;",
        "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n+1 FROM r) SELECT * FROM r",
    ]
    for sql in adversarial_queries:
        res = validator.validate(sql, ctx)
        assert not res.is_valid, f"Expected SQL to be rejected: {sql}"
