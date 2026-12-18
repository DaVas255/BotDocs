from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from bot.config import Settings
from bot.database.connection import make_engine, make_sessions
from bot.database.models import Base, Consent, User
from bot.handlers.flows import allowed


def test_local_mock_mode_needs_no_legal_urls():
    settings = Settings(
        _env_file=None,
        bot_token="123456:local-test-token-123456",
        legal_mock_mode=True,
        privacy_policy_url="",
        terms_of_service_url="",
    )
    assert settings.privacy_policy_url is None
    assert settings.terms_of_service_url is None


def test_real_mode_requires_both_urls():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, bot_token="123456:local-test-token-123456", legal_mock_mode=False)


def test_real_mode_accepts_both_urls():
    settings = Settings(
        _env_file=None,
        bot_token="123456:local-test-token-123456",
        legal_mock_mode=False,
        privacy_policy_url="https://example.org/privacy",
        terms_of_service_url="https://example.org/terms",
    )
    assert settings.legal_mock_mode is False


@pytest.mark.asyncio
async def test_mock_mode_creates_test_user_without_consent(tmp_path):
    settings = Settings(
        _env_file=None, bot_token="123456:local-test-token-123456", legal_mock_mode=True
    )
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'mock.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    event = SimpleNamespace(from_user=SimpleNamespace(id=12345))
    sessions = make_sessions(engine)
    user_id = await allowed(event, sessions, settings)
    async with sessions() as session:
        assert await session.get(User, user_id)
        assert await session.scalar(select(Consent.id)) is None
    await engine.dispose()
