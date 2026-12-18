import asyncio
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from bot.database.connection import make_engine
from bot.database.models import Base, Counterparty, Document, Organization, User
from bot.database.repositories import Repository
from bot.generators.render import render_excel, render_pdf
from bot.services.money import calculate_line, money_words
from bot.services.validation import (
    PartyInput,
    parse_decimal,
    valid_bank,
    valid_inn,
    valid_ogrn,
    vat_allowed,
)


def test_identifiers():
    assert valid_inn("7707083893")
    assert valid_inn("500100732259")
    assert not valid_inn("7707083894")
    assert valid_ogrn("1027700132195")
    assert not valid_ogrn("1027700132196")
    assert valid_ogrn("304500116000157")
    assert not valid_ogrn("304500116000158")


def test_bank_and_party():
    assert valid_bank(None, None, None)
    assert valid_bank("044525225", "40702810900000000000", None)
    assert not valid_bank("123", "1" * 20, None)
    assert not valid_bank("044525225", "1" * 20, None)
    PartyInput(type="ooo", name="Тест", inn="7707083893")
    with pytest.raises(ValueError):
        PartyInput(type="ooo", name="Тест", inn="7707083894")


def test_money():
    assert calculate_line(Decimal("2"), Decimal("100"), "22", "extra").total == 24400
    assert calculate_line(Decimal("1"), Decimal("122"), "22", "included").vat == 2200
    assert calculate_line(Decimal("1"), Decimal("1.005"), "none", "extra").total == 101
    assert money_words(100100) == "Одна тысяча один рубль 00 коп."
    assert vat_allowed("22", date(2026, 1, 1))
    assert not vat_allowed("22", date(2025, 12, 31))
    with pytest.raises(ValueError):
        parse_decimal("-1", positive=False)


@pytest.mark.asyncio
async def test_documents_and_isolation(tmp_path):
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        first = User(telegram_id=101)
        second = User(telegram_id=202)
        session.add_all([first, second])
        await session.flush()
        repo = Repository(session, first.id)
        org = await repo.create_party(
            Organization, PartyInput(type="ooo", name="Тест ООО", inn="7707083893")
        )
        cp = await repo.create_party(Counterparty, PartyInput(type="legal", name="Покупатель"))
        doc = await repo.create_document(
            type_="invoice",
            organization_id=org.id,
            counterparty_id=cp.id,
            on_date=date(2026, 12, 18),
            number=None,
            request_key="unique-request",
            items=[
                {
                    "name": "Работа",
                    "unit": "шт.",
                    "quantity": "2",
                    "price": "100",
                    "vat_rate": "22",
                    "vat_mode": "extra",
                }
            ],
        )
        assert doc.number == "1"
        assert doc.total_kopecks == 24400
        assert (
            await repo.create_document(
                type_="invoice",
                organization_id=org.id,
                counterparty_id=cp.id,
                on_date=date(2026, 12, 18),
                number=None,
                request_key="unique-request",
                items=[],
            )
        ).id == doc.id
        assert await Repository(session, second.id).get(Document, doc.id) is None
        old_name = doc.organization_snapshot["name"]
        org.name = "Новое имя"
        await session.commit()
        assert doc.organization_snapshot["name"] == old_name
        assert render_pdf(doc).startswith(b"%PDF")
        assert render_excel(doc).startswith(b"PK")
        next_doc = await repo.create_document(
            type_="invoice",
            organization_id=org.id,
            counterparty_id=cp.id,
            on_date=date(2026, 12, 19),
            number=None,
            request_key="second-request",
            items=[
                {
                    "name": "Работа",
                    "unit": "шт.",
                    "quantity": "1",
                    "price": "1",
                    "vat_rate": "none",
                    "vat_mode": "extra",
                }
            ],
        )
        assert next_doc.number == "2"
        another_year = await repo.create_document(
            type_="invoice",
            organization_id=org.id,
            counterparty_id=cp.id,
            on_date=date(2027, 1, 1),
            number=None,
            request_key="third-request",
            items=[
                {
                    "name": "Работа",
                    "unit": "шт.",
                    "quantity": "1",
                    "price": "1",
                    "vat_rate": "none",
                    "vat_mode": "extra",
                }
            ],
        )
        assert another_year.number == "1"
        await session.commit()
    await engine.dispose()
    reopened = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    reopened_sessions = async_sessionmaker(reopened, expire_on_commit=False)

    async def create_concurrent(key):
        async with reopened_sessions() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            created = await Repository(session, first.id).create_document(
                type_="invoice",
                organization_id=org.id,
                counterparty_id=cp.id,
                on_date=date(2026, 12, 20),
                number=None,
                request_key=key,
                items=[
                    {
                        "name": "Работа",
                        "unit": "шт.",
                        "quantity": "1",
                        "price": "1",
                        "vat_rate": "none",
                        "vat_mode": "extra",
                    }
                ],
            )
            await session.commit()
            return created.number

    assert set(
        await asyncio.gather(create_concurrent("parallel-a"), create_concurrent("parallel-b"))
    ) == {"3", "4"}
    async with async_sessionmaker(reopened, expire_on_commit=False)() as session:
        assert len(await Repository(session, first.id).list_documents()) == 5
        await session.execute(delete(Document).where(Document.user_id == first.id))
        account = await session.get(User, first.id)
        await session.delete(account)
        await session.commit()
        assert (
            await session.scalar(select(Organization.id).where(Organization.user_id == first.id))
            is None
        )
    await reopened.dispose()
