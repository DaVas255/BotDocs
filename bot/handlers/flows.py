import asyncio
import logging
from datetime import date
from decimal import Decimal
from uuid import uuid4

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from pydantic import ValidationError
from sqlalchemy import delete, select

from bot.database.models import (
    Consent,
    Counterparty,
    Document,
    DocumentSequence,
    Organization,
    Product,
    User,
    now,
)
from bot.database.repositories import Repository, accept_consent, ensure_user, has_consent, snapshot
from bot.generators.render import FILE_TITLES, render_excel, render_pdf
from bot.services.money import calculate_line, from_kopecks
from bot.services.validation import PartyInput, parse_decimal, vat_allowed

router = Router()
log = logging.getLogger(__name__)


class Flow(StatesGroup):
    party = State()
    product = State()
    document = State()
    search = State()
    history_search = State()


def kb(*rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
            for row in rows
        ]
    )


NAV = [("Назад", "back"), ("Отмена", "cancel"), ("Главное меню", "menu")]
MENU = kb(
    [("📄 Создать документ", "newdoc"), ("📁 Мои документы", "history:0")],
    [("🏢 Мои организации", "list:org:0"), ("👥 Контрагенты", "list:cp:0")],
    [("📦 Товары и услуги", "list:product:0"), ("⚙️ Настройки", "settings")],
    [("❓ Помощь", "help")],
)


async def show(event, text, markup=None):
    if isinstance(event, CallbackQuery):
        await event.answer()
        try:
            await event.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest:
            await event.message.answer(text, reply_markup=markup)
    else:
        await event.answer(text, reply_markup=markup)


async def allowed(event, sessions, settings):
    if settings.legal_mock_mode:
        async with sessions() as session:
            user = await ensure_user(session, event.from_user.id)
            await session.commit()
            return user.id
    async with sessions() as session:
        user = await session.scalar(select(User).where(User.telegram_id == event.from_user.id))
        agreed = bool(user and await has_consent(session, user.id))
    if agreed:
        return user.id
    await show(
        event,
        "Добро пожаловать! Для работы с реквизитами ознакомьтесь с документами "
        "и подтвердите согласие на обработку персональных данных.",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Политика", url=str(settings.privacy_policy_url)),
                    InlineKeyboardButton(text="Соглашение", url=str(settings.terms_of_service_url)),
                ],
                [InlineKeyboardButton(text="Согласен", callback_data="consent")],
                [InlineKeyboardButton(text="Удалить аккаунт", callback_data="accountask")],
            ]
        ),
    )
    return None


@router.message(Command("start"))
async def start(message: Message, state: FSMContext, sessions, settings):
    await state.clear()
    user_id = await allowed(message, sessions, settings)
    if user_id:
        notice = (
            "Тестовый режим: политика и соглашение пока заменены заглушками. "
            "Не вводите реальные персональные данные.\n\n"
            if settings.legal_mock_mode
            else ""
        )
        await show(
            message,
            notice + "Добро пожаловать! Создавайте счета, акты и накладные прямо в Telegram.",
            MENU,
        )


@router.callback_query(F.data == "consent")
async def consent(callback: CallbackQuery, sessions, settings):
    if settings.legal_mock_mode:
        await show(callback, "В тестовом режиме согласие не запрашивается.", MENU)
        return
    async with sessions() as session:
        user = await ensure_user(session, callback.from_user.id)
        if not await has_consent(session, user.id):
            await accept_consent(session, user.id, settings.consent_version)
        await session.commit()
    await show(
        callback,
        "Согласие сохранено. Добавьте первую организацию.",
        kb([("Добавить организацию", "add:org")], [("Главное меню", "menu")]),
    )


@router.message(Command("menu"))
@router.callback_query(F.data == "menu")
async def menu(event, state: FSMContext, sessions, settings):
    await state.clear()
    if await allowed(event, sessions, settings):
        title = (
            "Главное меню — тестовый режим, юридические страницы являются заглушками"
            if settings.legal_mock_mode
            else "Главное меню"
        )
        await show(event, title, MENU)


@router.message(Command("cancel"))
@router.callback_query(F.data == "cancel")
async def cancel(event, state: FSMContext):
    await state.clear()
    await show(event, "Действие отменено.", MENU)


@router.message(Command("help"))
@router.callback_query(F.data == "help")
async def help_(event):
    await show(
        event,
        "Выберите раздел меню. Документы можно повторно скачать в разделе «Мои документы». "
        "Файлы без подписи не являются подписанными электронными документами. "
        "/cancel — отмена.",
        kb([("Главное меню", "menu")]),
    )


@router.callback_query(F.data.in_({"policy", "terms"}))
async def legal_link(callback: CallbackQuery, settings):
    if settings.legal_mock_mode:
        await show(
            callback,
            "Заглушка для локального тестирования. Юридический документ еще не опубликован.",
            kb([("Главное меню", "menu")]),
        )
        return
    url = (
        settings.privacy_policy_url if callback.data == "policy" else settings.terms_of_service_url
    )
    await show(callback, f"Документ: {url}", kb([("Главное меню", "menu")]))


PARTY_TYPES = {
    "org": [("ООО", "ooo"), ("ИП", "ip"), ("Самозанятый", "self")],
    "cp": [("Юрлицо", "legal"), ("ИП", "ip"), ("Самозанятый", "self"), ("Физлицо", "person")],
}


def party_fields(kind, type_):
    fields = [
        ("name", "Наименование или ФИО"),
        ("inn", "ИНН"),
        ("ogrn", "ОГРН или ОГРНИП"),
        ("address", "Адрес"),
        ("bank_name", "Наименование банка"),
        ("bik", "БИК"),
        ("account_number", "Расчетный счет"),
        ("correspondent_account", "Корреспондентский счет"),
    ]
    if type_ in {"ooo", "legal"}:
        fields.insert(2, ("kpp", "КПП"))
    if type_ in {"self", "person"}:
        fields = [
            x
            for x in fields
            if x[0] not in {"ogrn", "bank_name", "bik", "account_number", "correspondent_account"}
        ]
    if type_ == "person":
        fields = [x for x in fields if x[0] != "inn"]
    if kind == "org":
        if type_ == "ooo":
            fields += [
                ("director_name", "ФИО руководителя"),
                ("director_position", "Должность руководителя"),
            ]
        fields += [
            ("tax_system", "Налоговый режим"),
            ("default_vat_rate", "Ставка НДС по умолчанию: none/0/5/7/10/20/22"),
        ]
    return fields


async def party_prompt(event, state):
    data = await state.get_data()
    fields = party_fields(data["kind"], data["type"])
    index = data["index"]
    if index >= len(fields):
        return
    key, label = fields[index]
    if key == "default_vat_rate":
        rows = [
            [("Без НДС" if rate == "none" else f"{rate}%", f"partychoice:vat:{rate}")]
            for rate in ("none", "0", "5", "7", "10", "20", "22")
        ]
        await show(event, "Выберите ставку НДС по умолчанию:", kb(*rows, [NAV[0], NAV[1], NAV[2]]))
        return
    current = data["values"].get(key)
    text = (
        f"{label}"
        + (f" (сейчас: {current})" if current else "")
        + ". Введите значение"
        + (" или «-», чтобы пропустить." if key != "name" else ".")
    )
    await show(
        event, text, kb([("Назад", "back"), ("Отмена", "cancel")], [("Главное меню", "menu")])
    )


@router.callback_query(F.data.startswith("partychoice:"))
async def party_choice(callback: CallbackQuery, state: FSMContext, sessions, settings):
    parts = callback.data.split(":")
    if len(parts) != 3 or await state.get_state() != Flow.party.state:
        return
    data = await state.get_data()
    fields = party_fields(data["kind"], data["type"])
    if data["index"] >= len(fields) or fields[data["index"]][0] != "default_vat_rate":
        return
    if parts[1] != "vat" or parts[2] not in {"none", "0", "5", "7", "10", "20", "22"}:
        return
    values = data["values"]
    values["default_vat_rate"] = parts[2]
    await state.update_data(values=values, index=data["index"] + 1)
    await party_save(callback, state, sessions, settings)


@router.callback_query(F.data.startswith("add:"))
async def party_add(callback: CallbackQuery, state: FSMContext, sessions, settings):
    if not await allowed(callback, sessions, settings):
        return
    kind = callback.data.split(":")[1]
    if kind not in PARTY_TYPES:
        return
    previous = await state.get_data() if await state.get_state() == Flow.document.state else None
    await state.clear()
    if previous:
        await state.update_data(resume_doc=previous)
    await show(
        callback,
        "Выберите тип:",
        kb(
            *[[(name, f"partytype:{kind}:{code}")] for name, code in PARTY_TYPES[kind]],
            [NAV[1], NAV[2]],
        ),
    )


@router.callback_query(F.data.startswith("partytype:"))
async def party_type(callback: CallbackQuery, state: FSMContext):
    _, kind, type_ = callback.data.split(":")
    if kind not in PARTY_TYPES or type_ not in dict(
        (code, name) for name, code in PARTY_TYPES[kind]
    ):
        return
    resume_doc = (await state.get_data()).get("resume_doc")
    await state.set_state(Flow.party)
    await state.update_data(
        kind=kind, type=type_, index=0, values={}, edit_id=None, resume_doc=resume_doc
    )
    await party_prompt(callback, state)


@router.callback_query(F.data.startswith("edit:"))
async def party_edit(callback: CallbackQuery, state: FSMContext, sessions, settings):
    _, kind, raw_id = callback.data.split(":")
    if kind not in PARTY_TYPES or not raw_id.isdigit():
        return
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    async with sessions() as session:
        entity = await Repository(session, user_id).get(
            Organization if kind == "org" else Counterparty, int(raw_id)
        )
        if not entity:
            await show(callback, "Запись не найдена.", MENU)
            return
        values = snapshot(entity, kind == "org")
    await state.set_state(Flow.party)
    await state.update_data(
        kind=kind, type=values["type"], index=0, values=values, edit_id=int(raw_id)
    )
    await party_prompt(callback, state)


@router.message(Flow.party)
async def party_input(message: Message, state: FSMContext, sessions, settings):
    data = await state.get_data()
    fields = party_fields(data["kind"], data["type"])
    key = fields[data["index"]][0]
    value = (message.text or "").strip()
    if len(value) > 300:
        await message.answer("Слишком длинное значение. Максимум 300 символов.")
        return
    if not value or (key == "name" and value == "-"):
        await message.answer("Введите значение.")
        return
    values = data["values"]
    values[key] = None if value == "-" else value
    await state.update_data(values=values, index=data["index"] + 1)
    if data["index"] + 1 == len(fields):
        await party_save(message, state, sessions, settings)
    else:
        await party_prompt(message, state)


async def party_save(event, state, sessions, settings):
    data = await state.get_data()
    try:
        party = PartyInput(
            type=data["type"],
            **{key: value for key, value in data["values"].items() if key != "type"},
        )
    except ValidationError as exc:
        await show(
            event,
            f"Проверьте реквизиты: {exc.errors()[0]['msg']}. Нажмите «Назад», чтобы исправить.",
            kb([NAV[0], NAV[1], NAV[2]]),
        )
        return
    user_id = await allowed(event, sessions, settings)
    if not user_id:
        return
    async with sessions() as session:
        repo = Repository(session, user_id)
        model = Organization if data["kind"] == "org" else Counterparty
        entity = (
            await repo.update_party(model, data["edit_id"], party)
            if data["edit_id"]
            else await repo.create_party(model, party)
        )
        if not entity:
            await show(event, "Запись не найдена.", MENU)
            return
        await session.commit()
    await state.clear()
    if data.get("resume_doc"):
        resumed = data["resume_doc"]
        resumed[f"{data['kind']}_id"] = entity.id
        resumed[f"{data['kind']}_name"] = entity.name
        resumed["step"] = "cp" if data["kind"] == "org" else "date"
        await state.set_state(Flow.document)
        await state.update_data(**resumed)
        await document_prompt(event, state, resumed, sessions, settings)
    else:
        await show(
            event, "Реквизиты сохранены.", kb([("К списку", f"list:{data['kind']}:0")], [NAV[2]])
        )


@router.callback_query(F.data == "back")
async def back(callback: CallbackQuery, state: FSMContext, sessions, settings):
    current = await state.get_state()
    data = await state.get_data()
    if current == Flow.party.state:
        await state.update_data(index=max(0, data["index"] - 1))
        await party_prompt(callback, state)
    elif current == Flow.product.state:
        await state.update_data(index=max(0, data["index"] - 1))
        await product_prompt(callback, state)
    elif current == Flow.document.state:
        step = data.get("step", "type")
        if step == "item" and data.get("item_index", 0) > 1:
            await state.update_data(item_index=data["item_index"] - 1)
        elif step == "item" and data.get("item_index", 0) == 1:
            await state.update_data(item_index=0)
        elif step == "preview" and data.get("items"):
            items = data["items"].copy()
            item = items.pop()
            await state.update_data(step="item", items=items, item=item, item_index=1)
        else:
            order = ["type", "org", "cp", "date", "number", "item"]
            await state.update_data(step=order[max(0, order.index(step) - 1)])
        await document_prompt(callback, state, await state.get_data(), sessions, settings)
    else:
        await show(callback, "Главное меню", MENU)


MODELS = {"org": Organization, "cp": Counterparty, "product": Product}
LABELS = {"org": "Организации", "cp": "Контрагенты", "product": "Товары и услуги"}


@router.callback_query(F.data.startswith("list:"))
async def list_entities(callback: CallbackQuery, sessions, settings):
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[1] not in MODELS or not parts[2].isdigit():
        return
    _, kind, raw_page = parts
    page = min(int(raw_page), 10000)
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    async with sessions() as session:
        entities = await Repository(session, user_id).list(MODELS[kind], page)
    rows = [[(entity.name[:35], f"view:{kind}:{entity.id}")] for entity in entities]
    if kind == "product":
        rows.append([("Добавить", "product:add"), ("Поиск", "search:product")])
    else:
        rows.append([("Добавить", f"add:{kind}"), ("Поиск", f"search:{kind}")])
    rows.append(
        [("Назад", f"list:{kind}:{max(0, page - 1)}"), ("Далее", f"list:{kind}:{page + 1}")]
    )
    rows.append([NAV[2]])
    await show(callback, LABELS[kind] + ("\nЗаписей пока нет." if not entities else ""), kb(*rows))


@router.callback_query(F.data.startswith("view:"))
async def view_entity(callback: CallbackQuery, sessions, settings):
    _, kind, raw_id = callback.data.split(":")
    if kind not in MODELS or not raw_id.isdigit():
        return
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    async with sessions() as session:
        entity = await Repository(session, user_id).get(MODELS[kind], int(raw_id))
        if not entity:
            await show(callback, "Запись не найдена.", MENU)
            return
        if kind == "product":
            text = (
                f"{entity.name}\n{entity.unit}, "
                f"{from_kopecks(entity.price_kopecks):.2f} руб.\nНДС: {entity.vat_rate}"
            )
        else:
            text = "\n".join(
                f"{key}: {value}" for key, value in snapshot(entity, kind == "org").items() if value
            )
        rows = []
        if kind == "org":
            rows.append([("По умолчанию", f"default:{entity.id}")])
        rows += [
            [
                (
                    "Изменить",
                    f"edit:{kind}:{entity.id}"
                    if kind != "product"
                    else f"product:edit:{entity.id}",
                ),
                ("Удалить", f"deleteask:{kind}:{entity.id}"),
            ],
            [("К списку", f"list:{kind}:0"), NAV[2]],
        ]
    await show(callback, text, kb(*rows))


@router.callback_query(F.data.startswith("default:"))
async def set_default(callback: CallbackQuery, sessions, settings):
    raw_id = callback.data.split(":")[1]
    if not raw_id.isdigit():
        return
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    async with sessions() as session:
        result = await Repository(session, user_id).set_default(int(raw_id))
        await session.commit()
    await show(callback, "Организация выбрана по умолчанию." if result else "Не найдена.", MENU)


@router.callback_query(F.data.startswith("deleteask:"))
async def delete_ask(callback: CallbackQuery):
    _, kind, raw_id = callback.data.split(":")
    if kind not in MODELS or not raw_id.isdigit():
        return
    await show(
        callback,
        "Удалить запись? Это действие нельзя отменить.",
        kb([("Удалить", f"delete:{kind}:{raw_id}"), ("Отмена", f"view:{kind}:{raw_id}")]),
    )


@router.callback_query(F.data.startswith("delete:"))
async def delete_entity(callback: CallbackQuery, sessions, settings):
    _, kind, raw_id = callback.data.split(":")
    if kind not in MODELS or not raw_id.isdigit():
        return
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    async with sessions() as session:
        repo = Repository(session, user_id)
        try:
            if kind == "product":
                entity = await repo.get(Product, int(raw_id))
                if entity:
                    await session.delete(entity)
                result = bool(entity)
            else:
                result = await repo.delete_party(MODELS[kind], int(raw_id))
            await session.commit()
        except ValueError as exc:
            await show(callback, str(exc), kb([NAV[2]]))
            return
    await show(
        callback,
        "Удалено." if result else "Не найдено.",
        kb([("К списку", f"list:{kind}:0")], [NAV[2]]),
    )


PRODUCT_FIELDS = [
    ("type", "Тип: good или service"),
    ("name", "Наименование"),
    ("unit", "Единица измерения"),
    ("price", "Цена за единицу в рублях"),
    ("vat_rate", "НДС: none/0/5/7/10/20/22"),
]


async def product_prompt(event, state):
    data = await state.get_data()
    key, label = PRODUCT_FIELDS[data["index"]]
    current = data["values"].get(key)
    if key == "type":
        await show(
            event,
            "Выберите тип позиции:",
            kb(
                [("Товар", "productchoice:type:good"), ("Услуга", "productchoice:type:service")],
                [NAV[0], NAV[1], NAV[2]],
            ),
        )
        return
    if key == "vat_rate":
        rows = [
            [("Без НДС" if rate == "none" else f"{rate}%", f"productchoice:vat:{rate}")]
            for rate in ("none", "0", "5", "7", "10", "20", "22")
        ]
        await show(event, "Выберите ставку НДС:", kb(*rows, [NAV[0], NAV[1], NAV[2]]))
        return
    await show(
        event, label + (f" (сейчас: {current})" if current else ""), kb([NAV[0], NAV[1], NAV[2]])
    )


@router.callback_query(F.data.startswith("productchoice:"))
async def product_choice(callback: CallbackQuery, state: FSMContext, sessions, settings):
    parts = callback.data.split(":")
    if len(parts) != 3 or await state.get_state() != Flow.product.state:
        return
    data = await state.get_data()
    key = PRODUCT_FIELDS[data["index"]][0]
    if parts[1] == "type" and key == "type" and parts[2] in {"good", "service"}:
        values = data["values"]
        values["type"] = parts[2]
        await state.update_data(values=values, index=1)
        await product_prompt(callback, state)
    elif (
        parts[1] == "vat"
        and key == "vat_rate"
        and parts[2] in {"none", "0", "5", "7", "10", "20", "22"}
    ):
        values = data["values"]
        values["vat_rate"] = parts[2]
        await save_product(callback, state, sessions, settings, data, values)


@router.callback_query(F.data.startswith("product:"))
async def product_begin(callback: CallbackQuery, state: FSMContext, sessions, settings):
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    parts = callback.data.split(":")
    values, edit_id = {}, None
    if len(parts) == 3 and parts[1] == "edit" and parts[2].isdigit():
        edit_id = int(parts[2])
        async with sessions() as session:
            entity = await Repository(session, user_id).get(Product, edit_id)
            if not entity:
                await show(callback, "Не найдено.", MENU)
                return
            values = {
                "type": entity.type,
                "name": entity.name,
                "unit": entity.unit,
                "price": str(from_kopecks(entity.price_kopecks)),
                "vat_rate": entity.vat_rate,
            }
    await state.set_state(Flow.product)
    await state.update_data(index=0, values=values, edit_id=edit_id)
    await product_prompt(callback, state)


@router.message(Flow.product)
async def product_input(message: Message, state: FSMContext, sessions, settings):
    data = await state.get_data()
    key = PRODUCT_FIELDS[data["index"]][0]
    value = (message.text or "").strip()
    if len(value) > 200:
        await message.answer("Слишком длинное значение.")
        return
    values = data["values"]
    values[key] = value
    if data["index"] < len(PRODUCT_FIELDS) - 1:
        await state.update_data(index=data["index"] + 1, values=values)
        await product_prompt(message, state)
        return
    await save_product(message, state, sessions, settings, data, values)


async def save_product(event, state, sessions, settings, data, values):
    try:
        price = parse_decimal(values["price"], positive=False)
        if (
            values["type"] not in {"good", "service"}
            or not 1 <= len(values["name"]) <= 200
            or not 1 <= len(values["unit"]) <= 20
            or price.as_tuple().exponent < -2
        ):
            raise ValueError("Проверьте тип, наименование, единицу измерения и цену")
        if values["vat_rate"] not in {"none", "0", "5", "7", "10", "20", "22"}:
            raise ValueError("Неверная ставка НДС")
        user_id = await allowed(event, sessions, settings)
        if not user_id:
            return
        async with sessions() as session:
            repo = Repository(session, user_id)
            if data["edit_id"]:
                entity = await repo.get(Product, data["edit_id"])
                if not entity:
                    raise ValueError("Позиция не найдена")
                entity.type, entity.name, entity.unit = (
                    values["type"],
                    values["name"],
                    values["unit"],
                )
                from bot.services.money import to_kopecks

                entity.price_kopecks = to_kopecks(price)
                entity.vat_rate = values["vat_rate"]
            else:
                await repo.create_product(
                    values["type"], values["name"], values["unit"], price, values["vat_rate"]
                )
            await session.commit()
    except ValueError as exc:
        await show(event, str(exc), kb([NAV[0], NAV[1], NAV[2]]))
        return
    await state.clear()
    await show(event, "Позиция сохранена.", kb([("К списку", "list:product:0")], [NAV[2]]))


@router.callback_query(F.data.startswith("search:"))
async def search_begin(callback: CallbackQuery, state: FSMContext):
    kind = callback.data.split(":")[1]
    if kind not in MODELS:
        return
    await state.set_state(Flow.search)
    await state.update_data(kind=kind)
    await show(callback, "Введите часть наименования или ИНН.", kb([NAV[1], NAV[2]]))


@router.message(Flow.search)
async def search_input(message: Message, state: FSMContext, sessions, settings):
    data = await state.get_data()
    term = (message.text or "").strip()[:100]
    user_id = await allowed(message, sessions, settings)
    if not user_id:
        return
    async with sessions() as session:
        model = MODELS[data["kind"]]
        query = select(model).where(model.user_id == user_id)
        from sqlalchemy import or_

        predicates = [model.name.ilike(f"%{term}%")]
        if data["kind"] != "product":
            predicates.append(model.inn == term)
        entities = list((await session.scalars(query.where(or_(*predicates)).limit(20))).all())
    await state.clear()
    await show(
        message,
        "Результаты поиска:",
        kb(
            *[[(entity.name[:35], f"view:{data['kind']}:{entity.id}")] for entity in entities],
            [("К списку", f"list:{data['kind']}:0"), NAV[2]],
        ),
    )


DOC_TYPES = {"invoice": "Счет", "act": "Акт", "waybill": "Накладная"}
ITEM_FIELDS = [
    ("name", "Наименование товара или услуги"),
    ("unit", "Единица измерения"),
    ("quantity", "Количество"),
    ("price", "Цена за единицу в рублях"),
    ("vat_rate", "Ставка НДС: none/0/5/7/10/20/22"),
    ("vat_mode", "НДС включен в цену или сверх цены: included/extra"),
]


@router.callback_query(F.data == "newdoc")
async def document_begin(callback: CallbackQuery, state: FSMContext, sessions, settings):
    if not await allowed(callback, sessions, settings):
        return
    await state.set_state(Flow.document)
    await state.update_data(step="type", items=[], request_key=uuid4().hex)
    await document_prompt(callback, state, await state.get_data(), sessions, settings)


async def document_prompt(event, state, data, sessions=None, settings=None):
    step = data["step"]
    if step == "type":
        await show(
            event,
            "Выберите тип документа:",
            kb(
                *[[(name, f"doc:type:{code}")] for code, name in DOC_TYPES.items()],
                [NAV[1], NAV[2]],
            ),
        )
    elif step in {"org", "cp"}:
        user_id = await allowed(event, sessions, settings)
        if not user_id:
            return
        model = Organization if step == "org" else Counterparty
        async with sessions() as session:
            entities = await Repository(session, user_id).list(model, 0, limit=30)
        rows = [[(entity.name[:35], f"doc:{step}:{entity.id}")] for entity in entities]
        rows.append([("Добавить", f"add:{step}")])
        rows.append([NAV[0], NAV[1], NAV[2]])
        await show(
            event, "Выберите организацию:" if step == "org" else "Выберите контрагента:", kb(*rows)
        )
    elif step == "date":
        await show(
            event, "Введите дату документа в формате ДД.ММ.ГГГГ.", kb([NAV[0], NAV[1], NAV[2]])
        )
    elif step == "number":
        on_date = date.fromisoformat(data["date"])
        async with sessions() as session:
            sequence = await session.scalar(
                select(DocumentSequence).where(
                    DocumentSequence.organization_id == data["org_id"],
                    DocumentSequence.document_type == data["type"],
                    DocumentSequence.year == on_date.year,
                )
            )
        suggested = sequence.last_number + 1 if sequence else 1
        await show(
            event,
            f"Предлагаемый номер: {suggested}. Введите «-» для автоматической нумерации "
            "или свой номер. При одновременном создании итоговый номер может измениться.",
            kb([NAV[0], NAV[1], NAV[2]]),
        )
    elif step == "item":
        index = data.get("item_index", 0)
        if index == 0:
            user_id = await allowed(event, sessions, settings)
            if not user_id:
                return
            async with sessions() as session:
                products = await Repository(session, user_id).list(Product, 0, limit=10)
            rows = [[(product.name[:35], f"doc:product:{product.id}")] for product in products]
            rows += [[("Произвольная позиция", "doc:custom")], [NAV[0], NAV[1], NAV[2]]]
            await show(
                event, "Выберите позицию из справочника или добавьте произвольную:", kb(*rows)
            )
        else:
            key, label = ITEM_FIELDS[index - 1]
            if key == "vat_rate":
                rates = [
                    rate
                    for rate in ("none", "0", "5", "7", "10", "20", "22")
                    if vat_allowed(rate, date.fromisoformat(data["date"]))
                ]
                rows = [
                    [("Без НДС" if rate == "none" else f"{rate}%", f"docchoice:rate:{rate}")]
                    for rate in rates
                ]
                await show(event, "Выберите ставку НДС:", kb(*rows, [NAV[0], NAV[1], NAV[2]]))
            elif key == "vat_mode":
                await show(
                    event,
                    "НДС включен в цену или начисляется сверх цены?",
                    kb(
                        [
                            ("Включен", "docchoice:mode:included"),
                            ("Сверх цены", "docchoice:mode:extra"),
                        ],
                        [NAV[0], NAV[1], NAV[2]],
                    ),
                )
            else:
                await show(event, label, kb([NAV[0], NAV[1], NAV[2]]))
    elif step == "preview":
        items = data.get("items", [])
        lines = [
            f"{DOC_TYPES[data['type']]} № {data.get('number') or 'авто'} от {data['date']}",
            f"Организация: {data.get('org_name', data['org_id'])}",
            f"Контрагент: {data.get('cp_name', data['cp_id'])}",
        ]
        lines += [
            f"{i}. {item['name']} — {item['quantity']} × {item['price']} руб., "
            f"НДС {item['vat_rate']}"
            for i, item in enumerate(items, 1)
        ]
        totals = [
            calculate_line(
                Decimal(item["quantity"]),
                Decimal(item["price"]),
                item["vat_rate"],
                item["vat_mode"],
            )
            for item in items
        ]
        lines.append(
            "Итого: "
            f"{from_kopecks(sum(row.total for row in totals)):.2f} руб., "
            f"в том числе НДС {from_kopecks(sum(row.vat for row in totals)):.2f} руб."
        )
        await show(
            event,
            "\n".join(lines) + "\n\nПодтвердите создание.",
            kb(
                [("Организация", "doc:edit:org"), ("Контрагент", "doc:edit:cp")],
                [("Дата", "doc:edit:date"), ("Номер", "doc:edit:number")],
                [("Изменить позиции", "doc:edit:items"), ("Добавить позицию", "doc:again")],
                [("Создать документ", "doc:confirm")],
                [NAV[0], NAV[1], NAV[2]],
            ),
        )


@router.callback_query(F.data.startswith("doc:"))
async def document_action(callback: CallbackQuery, state: FSMContext, sessions, settings):
    data = await state.get_data()
    if await state.get_state() != Flow.document.state:
        await show(callback, "Сценарий завершен. Откройте главное меню.", MENU)
        return
    parts = callback.data.split(":")
    action = parts[1]
    if action == "type" and len(parts) == 3 and parts[2] in DOC_TYPES:
        await state.update_data(type=parts[2], step="org")
    elif action in {"org", "cp"} and len(parts) == 3 and parts[2].isdigit():
        user_id = await allowed(callback, sessions, settings)
        if not user_id:
            return
        async with sessions() as session:
            entity = await Repository(session, user_id).get(
                Organization if action == "org" else Counterparty, int(parts[2])
            )
            if not entity:
                await show(callback, "Запись не найдена.", MENU)
                return
            name = entity.name
        await state.update_data(
            **{f"{action}_id": int(parts[2]), f"{action}_name": name},
            step="cp" if action == "org" else "date",
        )
    elif action == "product" and len(parts) == 3 and parts[2].isdigit():
        user_id = await allowed(callback, sessions, settings)
        if not user_id:
            return
        async with sessions() as session:
            product = await Repository(session, user_id).get(Product, int(parts[2]))
            if not product:
                await show(callback, "Позиция не найдена.", MENU)
                return
            item = {
                "name": product.name,
                "unit": product.unit,
                "price": str(from_kopecks(product.price_kopecks)),
                "vat_rate": product.vat_rate,
            }
        await state.update_data(item=item, item_index=3)
    elif action == "custom":
        await state.update_data(item={}, item_index=1)
    elif action == "again":
        if len(data.get("items", [])) >= 50:
            await show(callback, "Максимум 50 позиций.", MENU)
            return
        await state.update_data(step="item", item_index=0)
    elif action == "edit" and len(parts) == 3:
        target = parts[2]
        if target not in {"org", "cp", "date", "number", "items"}:
            return
        await state.update_data(
            step="item" if target == "items" else target,
            items=[] if target == "items" else data.get("items", []),
            item_index=0,
            editing_preview=target != "items",
        )
    elif action == "confirm":
        await confirm_document(callback, state, sessions, settings)
        return
    else:
        return
    await document_prompt(callback, state, await state.get_data(), sessions, settings)


@router.callback_query(F.data.startswith("docchoice:"))
async def document_choice(callback: CallbackQuery, state: FSMContext, sessions, settings):
    parts = callback.data.split(":")
    if len(parts) != 3 or await state.get_state() != Flow.document.state:
        return
    data = await state.get_data()
    if data.get("step") != "item":
        return
    index = data.get("item_index", 0)
    if not 1 <= index <= len(ITEM_FIELDS):
        return
    key = ITEM_FIELDS[index - 1][0]
    if (
        parts[1] == "rate"
        and key == "vat_rate"
        and vat_allowed(parts[2], date.fromisoformat(data["date"]))
    ):
        item = data.get("item", {})
        item["vat_rate"] = parts[2]
        await state.update_data(item=item, item_index=data["item_index"] + 1)
    elif parts[1] == "mode" and key == "vat_mode" and parts[2] in {"included", "extra"}:
        item = data.get("item", {})
        item["vat_mode"] = parts[2]
        await state.update_data(
            items=data.get("items", []) + [item], item={}, item_index=0, step="preview"
        )
    else:
        return
    await document_prompt(callback, state, await state.get_data(), sessions, settings)


@router.message(Flow.document)
async def document_input(message: Message, state: FSMContext, sessions, settings):
    data = await state.get_data()
    step = data["step"]
    value = (message.text or "").strip()
    try:
        if step == "date":
            from datetime import datetime

            on_date = datetime.strptime(value, "%d.%m.%Y").date()
            if on_date.year < 2020 or on_date.year > 2100:
                raise ValueError("Дата вне допустимого диапазона")
            await state.update_data(
                date=on_date.isoformat(),
                step="preview" if data.get("editing_preview") else "number",
            )
        elif step == "number":
            if len(value) > 50 or not value:
                raise ValueError("Номер должен содержать 1–50 символов")
            await state.update_data(
                number=None if value == "-" else value,
                step="preview" if data.get("items") else "item",
                item_index=0,
                editing_preview=False,
            )
        elif step == "item":
            index = data.get("item_index", 0)
            if index < 1:
                return
            key = ITEM_FIELDS[index - 1][0]
            item = data.get("item", {})
            if key in {"name", "unit"} and (
                not value or len(value) > (200 if key == "name" else 20)
            ):
                raise ValueError("Проверьте длину значения")
            if key in {"quantity", "price"}:
                amount = parse_decimal(value, positive=key == "quantity")
                if key == "price" and amount.as_tuple().exponent < -2:
                    raise ValueError("Цена должна быть в копейках")
                value = str(amount)
            if key == "vat_rate" and not vat_allowed(value, date.fromisoformat(data["date"])):
                raise ValueError("Ставка НДС не действует на дату документа")
            if key == "vat_mode" and value not in {"included", "extra"}:
                raise ValueError("Введите included или extra")
            item[key] = value
            if index < len(ITEM_FIELDS):
                await state.update_data(item=item, item_index=index + 1)
            else:
                items = data.get("items", []) + [item]
                await state.update_data(items=items, item={}, item_index=0, step="preview")
        else:
            return
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await document_prompt(message, state, await state.get_data(), sessions, settings)


async def confirm_document(callback: CallbackQuery, state: FSMContext, sessions, settings):
    data = await state.get_data()
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    try:
        async with sessions() as session:
            from sqlalchemy import text

            await session.execute(text("BEGIN IMMEDIATE"))
            document = await Repository(session, user_id).create_document(
                type_=data["type"],
                organization_id=data["org_id"],
                counterparty_id=data["cp_id"],
                on_date=date.fromisoformat(data["date"]),
                number=data.get("number"),
                items=data["items"],
                request_key=data["request_key"],
                source_document_id=data.get("source_document_id"),
            )
            document_id = document.id
            await session.commit()
    except (ValueError, KeyError) as exc:
        await show(callback, f"Документ не создан: {exc}", kb([NAV[0], NAV[1], NAV[2]]))
        return
    await state.clear()
    async with sessions() as session:
        preferred = (await session.get(User, user_id)).preferred_format
    formats = [("PDF", f"file:{document_id}:pdf"), ("Excel", f"file:{document_id}:xlsx")]
    if preferred == "xlsx":
        formats.reverse()
    await show(
        callback,
        "Документ сохранен. Выберите формат:",
        kb(
            formats,
            [("Мои документы", "history:0"), NAV[2]],
        ),
    )


@router.callback_query(F.data.startswith("file:"))
async def send_file(callback: CallbackQuery, sessions, settings):
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[1].isdigit() or parts[2] not in {"pdf", "xlsx"}:
        return
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    async with sessions() as session:
        document = await Repository(session, user_id).get(Document, int(parts[1]))
        if not document:
            await show(callback, "Документ не найден.", MENU)
            return
        try:
            content = await asyncio.to_thread(
                render_pdf if parts[2] == "pdf" else render_excel, document
            )
        except Exception as exc:
            log.error("Document generation failed: %s", type(exc).__name__)
            await show(
                callback,
                "Не удалось сформировать файл. Попробуйте снова.",
                kb([("Повторить", callback.data)], [NAV[2]]),
            )
            return
        import re

        safe_number = re.sub(r"[^\w.-]+", "_", document.number)[:50]
        filename = f"{FILE_TITLES[document.type]}_{safe_number}_{document.date:%d.%m.%Y}.{parts[2]}"
    await callback.answer()
    await callback.message.answer_document(BufferedInputFile(content, filename=filename))


@router.callback_query(F.data.startswith("history:"))
async def history(callback: CallbackQuery, state: FSMContext, sessions, settings):
    parts = callback.data.split(":")
    if len(parts) != 2 or not parts[1].isdigit():
        return
    page = min(int(parts[1]), 10000)
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    filters = (await state.get_data()).get("history_filters", {})
    async with sessions() as session:
        documents = await Repository(session, user_id).list_documents(
            page,
            type_=filters.get("type"),
            organization_id=filters.get("organization_id"),
            number=filters.get("number"),
            on_date=date.fromisoformat(filters["date"]) if filters.get("date") else None,
        )
    rows = [
        [(f"{DOC_TYPES[doc.type]} № {doc.number} от {doc.date:%d.%m.%Y}", f"historyview:{doc.id}")]
        for doc in documents
    ]
    rows += [
        [("Фильтры", "historyfilters"), ("Сбросить", "historyclear")],
        [("Назад", f"history:{max(0, page - 1)}"), ("Далее", f"history:{page + 1}")],
        [NAV[2]],
    ]
    await show(
        callback, "Мои документы" + ("\nДокументов пока нет." if not documents else ""), kb(*rows)
    )


@router.callback_query(F.data == "historyfilters")
async def history_filters(callback: CallbackQuery):
    await show(
        callback,
        "Фильтры истории:",
        kb(
            [
                ("Счет", "hfilter:type:invoice"),
                ("Акт", "hfilter:type:act"),
                ("Накладная", "hfilter:type:waybill"),
            ],
            [("Организация", "hfilter:org"), ("Дата", "hfilter:date")],
            [("Номер", "hfilter:number")],
            [("К истории", "history:0"), NAV[2]],
        ),
    )


@router.callback_query(F.data == "historyclear")
async def history_clear(callback: CallbackQuery, state: FSMContext):
    await state.update_data(history_filters={})
    await show(callback, "Фильтры сброшены.", kb([("Показать документы", "history:0")], [NAV[2]]))


@router.callback_query(F.data.startswith("hfilter:"))
async def history_filter_action(callback: CallbackQuery, state: FSMContext, sessions, settings):
    parts = callback.data.split(":")
    if len(parts) < 2:
        return
    field = parts[1]
    filters = (await state.get_data()).get("history_filters", {})
    if field == "type" and len(parts) == 3 and parts[2] in DOC_TYPES:
        filters["type"] = parts[2]
    elif field == "org":
        user_id = await allowed(callback, sessions, settings)
        if not user_id:
            return
        if len(parts) == 2:
            async with sessions() as session:
                organizations = await Repository(session, user_id).list(Organization, 0, limit=30)
            await show(
                callback,
                "Выберите организацию:",
                kb(
                    *[[(org.name[:35], f"hfilter:org:{org.id}")] for org in organizations],
                    [("К фильтрам", "historyfilters"), NAV[2]],
                ),
            )
            return
        if len(parts) != 3 or not parts[2].isdigit():
            return
        async with sessions() as session:
            if not await Repository(session, user_id).get(Organization, int(parts[2])):
                return
        filters["organization_id"] = int(parts[2])
    elif field in {"date", "number"}:
        await state.set_state(Flow.history_search)
        await state.update_data(history_field=field)
        await show(
            callback,
            "Введите дату ДД.ММ.ГГГГ." if field == "date" else "Введите номер.",
            kb([NAV[1], NAV[2]]),
        )
        return
    else:
        return
    await state.update_data(history_filters=filters)
    await show(callback, "Фильтр применен.", kb([("Показать документы", "history:0")], [NAV[2]]))


@router.message(Flow.history_search)
async def history_search_input(message: Message, state: FSMContext):
    data = await state.get_data()
    field = data["history_field"]
    value = (message.text or "").strip()
    if field == "date":
        try:
            from datetime import datetime

            value = datetime.strptime(value, "%d.%m.%Y").date().isoformat()
        except ValueError:
            await message.answer("Введите дату ДД.ММ.ГГГГ.")
            return
    elif not value or len(value) > 50:
        await message.answer("Введите номер до 50 символов.")
        return
    filters = data.get("history_filters", {})
    filters[field] = value
    await state.clear()
    await state.update_data(history_filters=filters)
    await show(message, "Фильтр применен.", kb([("Показать документы", "history:0")], [NAV[2]]))


@router.callback_query(F.data.startswith("historyview:"))
async def history_view(callback: CallbackQuery, sessions, settings):
    raw_id = callback.data.split(":")[1]
    if not raw_id.isdigit():
        return
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    async with sessions() as session:
        doc = await Repository(session, user_id).get(Document, int(raw_id))
        if not doc:
            await show(callback, "Документ не найден.", MENU)
            return
        text = (
            f"{DOC_TYPES[doc.type]} № {doc.number} от {doc.date:%d.%m.%Y}"
            f"\nСтатус: {doc.status}\nИтого: {from_kopecks(doc.total_kopecks):.2f} руб."
        )
        rows = [
            [("PDF", f"file:{doc.id}:pdf"), ("Excel", f"file:{doc.id}:xlsx")],
            [("Создать копию", f"copy:{doc.id}")],
        ]
        if doc.type == "invoice":
            rows.append(
                [
                    ("Акт по счету", f"derive:{doc.id}:act"),
                    ("Накладная по счету", f"derive:{doc.id}:waybill"),
                ]
            )
        if doc.status == "active":
            rows.append([("Аннулировать", f"voidask:{doc.id}")])
        rows.append([("К истории", "history:0"), NAV[2]])
    await show(callback, text, kb(*rows))


@router.callback_query(F.data.startswith("voidask:"))
async def void_ask(callback: CallbackQuery):
    raw_id = callback.data.split(":")[1]
    if not raw_id.isdigit():
        return
    await show(
        callback,
        "Аннулировать документ? Данные останутся в истории.",
        kb([("Аннулировать", f"void:{raw_id}"), ("Отмена", f"historyview:{raw_id}")]),
    )


@router.callback_query(F.data.startswith("void:"))
async def void_document(callback: CallbackQuery, sessions, settings):
    raw_id = callback.data.split(":")[1]
    if not raw_id.isdigit():
        return
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    async with sessions() as session:
        doc = await Repository(session, user_id).get(Document, int(raw_id))
        if doc:
            doc.status = "void"
            await session.commit()
    await show(
        callback,
        "Документ аннулирован." if doc else "Документ не найден.",
        kb([("К истории", "history:0")], [NAV[2]]),
    )


@router.callback_query(F.data.startswith("copy:") | F.data.startswith("derive:"))
async def copy_document(callback: CallbackQuery, state: FSMContext, sessions, settings):
    parts = callback.data.split(":")
    if len(parts) not in {2, 3} or not parts[1].isdigit():
        return
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    async with sessions() as session:
        source = await Repository(session, user_id).get(Document, int(parts[1]))
        if not source or (
            len(parts) == 3 and (source.type != "invoice" or parts[2] not in {"act", "waybill"})
        ):
            await show(callback, "Исходный документ не найден.", MENU)
            return
        items = [
            {
                "name": item.name,
                "unit": item.unit,
                "quantity": item.quantity,
                "price": str(from_kopecks(item.price_kopecks)),
                "vat_rate": item.vat_rate,
                "vat_mode": item.vat_mode,
            }
            for item in source.items
        ]
        org_name = source.organization_snapshot["name"]
        cp_name = source.counterparty_snapshot["name"]
    await state.set_state(Flow.document)
    await state.update_data(
        step="date",
        type=parts[2] if len(parts) == 3 else source.type,
        org_id=source.organization_id,
        cp_id=source.counterparty_id,
        org_name=org_name,
        cp_name=cp_name,
        items=items,
        request_key=uuid4().hex,
        source_document_id=source.id,
    )
    await document_prompt(callback, state, await state.get_data(), sessions, settings)


@router.callback_query(F.data == "settings")
async def settings_menu(callback: CallbackQuery, sessions, settings):
    if not await allowed(callback, sessions, settings):
        return
    rows = [
        [("Организация по умолчанию", "list:org:0")],
        [("Формат PDF", "format:pdf"), ("Формат Excel", "format:xlsx")],
        [("Политика", "policy"), ("Соглашение", "terms")],
    ]
    if not settings.legal_mock_mode:
        rows.append([("Отозвать согласие", "consentrevokeask")])
    rows.extend([[("Удалить аккаунт", "accountask")], [NAV[2]]])
    await show(
        callback, "Настройки" + (" — тестовый режим" if settings.legal_mock_mode else ""), kb(*rows)
    )


@router.callback_query(F.data.startswith("format:"))
async def set_format(callback: CallbackQuery, sessions, settings):
    fmt = callback.data.split(":")[1]
    if fmt not in {"pdf", "xlsx"}:
        return
    user_id = await allowed(callback, sessions, settings)
    if not user_id:
        return
    async with sessions() as session:
        user = await session.get(User, user_id)
        user.preferred_format = fmt
        await session.commit()
    await show(callback, "Формат сохранен.", kb([("Настройки", "settings")], [NAV[2]]))


@router.callback_query(F.data == "consentrevokeask")
async def consent_revoke_ask(callback: CallbackQuery):
    await show(
        callback,
        "Отозвать согласие на обработку персональных данных? "
        "Доступ к функциям бота будет ограничен.",
        kb([("Отозвать", "consentrevoke"), ("Отмена", "settings")]),
    )


@router.callback_query(F.data == "consentrevoke")
async def consent_revoke(callback: CallbackQuery, sessions):
    async with sessions() as session:
        user = await session.scalar(select(User).where(User.telegram_id == callback.from_user.id))
        if user:
            consents = await session.scalars(
                select(Consent).where(
                    Consent.user_id == user.id,
                    Consent.consent_type == "personal_data",
                    Consent.revoked_at.is_(None),
                )
            )
            for consent in consents:
                consent.revoked_at = now()
            await session.commit()
    await show(
        callback,
        "Согласие отозвано. Для удаления данных используйте запрос на удаление аккаунта.",
        kb([("Удалить аккаунт", "accountask"), ("Главное меню", "menu")]),
    )


@router.callback_query(F.data == "accountask")
async def account_ask(callback: CallbackQuery):
    await show(
        callback,
        "Удалить аккаунт и все данные? Действие необратимо. "
        "При наличии обязательных сроков хранения обратитесь к оператору.",
        kb([("Подтвердить удаление", "accountdelete"), ("Отмена", "settings")]),
    )


@router.callback_query(F.data == "accountdelete")
async def account_delete(callback: CallbackQuery, state: FSMContext, sessions):
    async with sessions() as session:
        user = await session.scalar(select(User).where(User.telegram_id == callback.from_user.id))
        if user:
            await session.execute(delete(Document).where(Document.user_id == user.id))
            await session.delete(user)
            await session.commit()
    await state.clear()
    await show(callback, "Данные аккаунта удалены.", kb([("Начать", "menu")]))


@router.message()
async def fallback(message: Message):
    await message.answer("Выберите действие в меню.", reply_markup=MENU)


@router.errors()
async def handle_error(event: ErrorEvent):
    log.error("Unhandled bot error: %s", type(event.exception).__name__)
    update = event.update
    try:
        if update.callback_query:
            await update.callback_query.answer("Не удалось выполнить действие. Повторите попытку.")
            await update.callback_query.message.answer(
                "Произошла ошибка. Повторите действие или вернитесь в главное меню.",
                reply_markup=MENU,
            )
        elif update.message:
            await update.message.answer(
                "Произошла ошибка. Повторите действие или вернитесь в главное меню.",
                reply_markup=MENU,
            )
    except Exception:
        log.error("Could not send error message")
    return True
