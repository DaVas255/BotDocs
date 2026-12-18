from datetime import date
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bot.database.models import (
    Consent,
    Counterparty,
    Document,
    DocumentItem,
    DocumentSequence,
    Organization,
    Product,
    User,
)
from bot.services.money import calculate_line, to_kopecks
from bot.services.validation import PartyInput, vat_allowed

PARTY_FIELDS = (
    "type",
    "name",
    "inn",
    "kpp",
    "ogrn",
    "address",
    "bank_name",
    "bik",
    "account_number",
    "correspondent_account",
)
ORG_FIELDS = PARTY_FIELDS + ("director_name", "director_position", "tax_system", "default_vat_rate")


def snapshot(entity, organization: bool = False) -> dict:
    return {
        field: getattr(entity, field) for field in (ORG_FIELDS if organization else PARTY_FIELDS)
    }


class Repository:
    def __init__(self, session: AsyncSession, user_id: int):
        self.session = session
        self.user_id = user_id

    async def get(self, model, item_id: int):
        return await self.session.scalar(
            select(model).where(model.id == item_id, model.user_id == self.user_id)
        )

    async def list(self, model, page: int = 0, search: str = "", limit: int = 8):
        query = select(model).where(model.user_id == self.user_id)
        if search:
            search = search[:100].replace("%", "\\%").replace("_", "\\_")
            query = query.where(model.name.ilike(f"%{search}%", escape="\\"))
        return list(
            (
                await self.session.scalars(
                    query.order_by(model.id.desc()).offset(max(page, 0) * limit).limit(limit)
                )
            ).all()
        )

    async def create_party(self, model, data: PartyInput):
        fields = ORG_FIELDS if model is Organization else PARTY_FIELDS
        entity = model(user_id=self.user_id, **{key: getattr(data, key) for key in fields})
        self.session.add(entity)
        await self.session.flush()
        if model is Organization and not await self.session.scalar(
            select(Organization.id).where(
                Organization.user_id == self.user_id, Organization.is_default.is_(True)
            )
        ):
            entity.is_default = True
        return entity

    async def update_party(self, model, item_id: int, data: PartyInput):
        entity = await self.get(model, item_id)
        if not entity:
            return None
        for field in ORG_FIELDS if model is Organization else PARTY_FIELDS:
            setattr(entity, field, getattr(data, field))
        return entity

    async def delete_party(self, model, item_id: int) -> bool:
        entity = await self.get(model, item_id)
        if not entity:
            return False
        if model in {Organization, Counterparty}:
            key = Document.organization_id if model is Organization else Document.counterparty_id
            if await self.session.scalar(select(Document.id).where(key == item_id).limit(1)):
                raise ValueError("Объект используется в истории документов")
        await self.session.delete(entity)
        return True

    async def set_default(self, organization_id: int) -> bool:
        entity = await self.get(Organization, organization_id)
        if not entity:
            return False
        await self.session.execute(
            update(Organization)
            .where(Organization.user_id == self.user_id)
            .values(is_default=False)
        )
        entity.is_default = True
        return True

    async def create_product(self, type_: str, name: str, unit: str, price: Decimal, vat_rate: str):
        if (
            type_ not in {"good", "service"}
            or not 1 <= len(name) <= 200
            or not 1 <= len(unit) <= 20
            or price < 0
        ):
            raise ValueError("Неверные данные позиции")
        if vat_rate not in {"none", "0", "5", "7", "10", "20", "22"}:
            raise ValueError("Неверная ставка НДС")
        entity = Product(
            user_id=self.user_id,
            type=type_,
            name=name,
            unit=unit,
            price_kopecks=to_kopecks(price),
            vat_rate=vat_rate,
        )
        self.session.add(entity)
        await self.session.flush()
        return entity

    async def list_documents(
        self,
        page: int = 0,
        type_: str | None = None,
        organization_id: int | None = None,
        number: str | None = None,
        on_date: date | None = None,
    ):
        query = select(Document).where(Document.user_id == self.user_id)
        if type_:
            query = query.where(Document.type == type_)
        if organization_id:
            query = query.where(Document.organization_id == organization_id)
        if number:
            query = query.where(Document.number.contains(number[:50]))
        if on_date:
            query = query.where(Document.date == on_date)
        return list(
            (
                await self.session.scalars(
                    query.order_by(Document.id.desc()).offset(max(page, 0) * 8).limit(8)
                )
            ).all()
        )

    async def create_document(
        self,
        *,
        type_: str,
        organization_id: int,
        counterparty_id: int,
        on_date: date,
        number: str | None,
        items: list[dict],
        request_key: str,
        source_document_id: int | None = None,
    ):
        existing = await self.session.scalar(
            select(Document).where(Document.request_key == request_key)
        )
        if existing:
            if existing.user_id != self.user_id:
                raise ValueError("Запрос уже используется")
            return existing
        if type_ not in {"invoice", "act", "waybill"} or not 1 <= len(items) <= 50:
            raise ValueError("Неверный тип документа или число позиций")
        organization = await self.get(Organization, organization_id)
        counterparty = await self.get(Counterparty, counterparty_id)
        if not organization or not counterparty:
            raise ValueError("Организация или контрагент не найдены")
        if source_document_id and not await self.get(Document, source_document_id):
            raise ValueError("Исходный документ не найден")
        if number is None:
            sequence = await self.session.scalar(
                select(DocumentSequence).where(
                    DocumentSequence.organization_id == organization_id,
                    DocumentSequence.document_type == type_,
                    DocumentSequence.year == on_date.year,
                )
            )
            if not sequence:
                sequence = DocumentSequence(
                    organization_id=organization_id,
                    document_type=type_,
                    year=on_date.year,
                    last_number=0,
                )
                self.session.add(sequence)
                await self.session.flush()
            sequence.last_number += 1
            number = str(sequence.last_number)
        if not number.strip() or len(number) > 50:
            raise ValueError("Неверный номер")
        if await self.session.scalar(
            select(Document.id).where(
                Document.organization_id == organization_id,
                Document.type == type_,
                Document.year == on_date.year,
                Document.number == number,
            )
        ):
            raise ValueError("Номер уже используется в этом году")
        rows = []
        subtotal = vat = total = 0
        for item in items:
            name, unit = item["name"].strip(), item["unit"].strip()
            quantity, price = Decimal(str(item["quantity"])), Decimal(str(item["price"]))
            if (
                not quantity.is_finite()
                or not price.is_finite()
                or quantity > 10**12
                or price > 10**12
            ):
                raise ValueError("Неверные количество или цена")
            rate, mode = item["vat_rate"], item["vat_mode"]
            if (
                not 1 <= len(name) <= 200
                or not 1 <= len(unit) <= 20
                or not vat_allowed(rate, on_date)
            ):
                raise ValueError("Неверные данные позиции или ставка НДС для даты")
            amounts = calculate_line(quantity, price, rate, mode)
            rows.append(
                DocumentItem(
                    name=name,
                    unit=unit,
                    quantity=str(quantity),
                    price_kopecks=to_kopecks(price),
                    vat_rate=rate,
                    vat_mode=mode,
                    vat_kopecks=amounts.vat,
                    total_kopecks=amounts.total,
                )
            )
            subtotal += amounts.subtotal
            vat += amounts.vat
            total += amounts.total
        document = Document(
            user_id=self.user_id,
            organization_id=organization_id,
            counterparty_id=counterparty_id,
            type=type_,
            number=number,
            date=on_date,
            year=on_date.year,
            organization_snapshot=snapshot(organization, True),
            counterparty_snapshot=snapshot(counterparty),
            subtotal_kopecks=subtotal,
            vat_kopecks=vat,
            total_kopecks=total,
            request_key=request_key,
            source_document_id=source_document_id,
            items=rows,
        )
        self.session.add(document)
        await self.session.flush()
        return document


async def ensure_user(session: AsyncSession, telegram_id: int) -> User:
    user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
    if not user:
        user = User(telegram_id=telegram_id)
        session.add(user)
        await session.flush()
    return user


async def accept_consent(session: AsyncSession, user_id: int, version: str):
    consent = Consent(user_id=user_id, consent_type="personal_data", document_version=version)
    session.add(consent)
    await session.flush()
    return consent


async def has_consent(session: AsyncSession, user_id: int) -> bool:
    return bool(
        await session.scalar(
            select(Consent.id)
            .where(
                Consent.user_id == user_id,
                Consent.consent_type == "personal_data",
                Consent.revoked_at.is_(None),
            )
            .limit(1)
        )
    )
