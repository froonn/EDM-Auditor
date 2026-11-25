from datetime import UTC, datetime, timedelta

import pytest

from edm_auditor.auth.errors import InvalidCredentialsError, LoginRateLimitedError
from edm_auditor.auth.rate_limit import DbLoginRateLimiter
from edm_auditor.auth.service import authenticate_user, create_super_admin
from edm_auditor.database.connection import create_engine_for, create_session_factory
from edm_auditor.database.models import Base


def test_db_login_rate_limiter_blocks_across_instances_and_resets_on_success() -> None:
    engine = create_engine_for("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)

    with session_factory.begin() as session:
        create_super_admin(
            session,
            username="root",
            email="root@example.com",
            password="super-secret-password",
        )

    # Simulate two independent Uvicorn workers sharing the same DB.
    worker_a = DbLoginRateLimiter(session_factory, max_attempts=3, window_seconds=300)
    worker_b = DbLoginRateLimiter(session_factory, max_attempts=3, window_seconds=300)

    for _ in range(3):
        worker_a.check("10.0.0.5", "root")
        with session_factory.begin() as session:
            with pytest.raises(InvalidCredentialsError):
                authenticate_user(
                    session,
                    username="root",
                    password="wrong-password",
                    ip_address="10.0.0.5",
                )

    # Worker B immediately sees the 3 failed attempts recorded by worker A.
    with pytest.raises(LoginRateLimitedError):
        worker_b.check("10.0.0.5", "root")
    # Also enforced when attempting login by email for the same user.
    with pytest.raises(LoginRateLimitedError):
        worker_b.check("10.0.0.5", "root@example.com")
    # Different IP is unaffected.
    worker_b.check("10.0.0.6", "root")

    # After a successful login, failures before it no longer block.
    with session_factory.begin() as session:
        authenticate_user(
            session,
            username="root",
            password="super-secret-password",
            ip_address="10.0.0.5",
        )
    worker_a.check("10.0.0.5", "root")

    # Advancing clock past the sliding window expires failures too.
    future = datetime.now(UTC) + timedelta(minutes=10)
    worker_future = DbLoginRateLimiter(
        session_factory, max_attempts=1, window_seconds=300, now_fn=lambda: future
    )
    worker_future.check("10.0.0.5", "root")
    engine.dispose()
