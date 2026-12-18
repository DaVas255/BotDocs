import re
from datetime import date
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, Field, field_validator, model_validator


def _digits(value: str, length: int) -> bool:
    return bool(re.fullmatch(rf"\d{{{length}}}", value))


def valid_inn(value: str) -> bool:
    if _digits(value, 10):
        n = list(map(int, value))
        return (
            sum(a * b for a, b in zip(n, (2, 4, 10, 3, 5, 9, 4, 6, 8), strict=False)) % 11 % 10
            == n[9]
        )
    if _digits(value, 12):
        n = list(map(int, value))
        a = (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
        b = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
        return (
            sum(x * y for x, y in zip(n, a, strict=False)) % 11 % 10 == n[10]
            and sum(x * y for x, y in zip(n, b, strict=False)) % 11 % 10 == n[11]
        )
    return False


def valid_ogrn(value: str) -> bool:
    if _digits(value, 13):
        return int(value[:12]) % 11 % 10 == int(value[-1])
    if _digits(value, 15):
        return int(value[:14]) % 13 % 10 == int(value[-1])
    return False


def valid_bank(bik: str | None, account: str | None, correspondent: str | None) -> bool:
    if not any((bik, account, correspondent)):
        return True
    if not bik or not _digits(bik, 9):
        return False
    if account and not _digits(account, 20):
        return False
    if correspondent and not _digits(correspondent, 20):
        return False
    weights = (7, 1, 3) * 8

    def checksum(value: str) -> bool:
        return sum(int(d) * weights[i] for i, d in enumerate(value)) % 10 == 0

    if account and not checksum(bik[-3:] + account):
        return False
    if correspondent and not checksum("0" + bik[4:6] + correspondent):
        return False
    return True


VAT_PERIODS = {
    "none": date(1900, 1, 1),
    "0": date(1900, 1, 1),
    "5": date(2025, 1, 1),
    "7": date(2025, 1, 1),
    "10": date(1900, 1, 1),
    "20": date(2019, 1, 1),
    "22": date(2026, 1, 1),
}


def vat_allowed(rate: str, on_date: date) -> bool:
    if rate not in VAT_PERIODS or on_date < VAT_PERIODS[rate]:
        return False
    if rate == "20" and on_date >= date(2026, 1, 1):
        return False
    return True


class PartyInput(BaseModel):
    type: str
    name: str = Field(min_length=1, max_length=200)
    inn: str | None = None
    kpp: str | None = None
    ogrn: str | None = None
    address: str | None = Field(default=None, max_length=300)
    bank_name: str | None = Field(default=None, max_length=200)
    bik: str | None = None
    account_number: str | None = None
    correspondent_account: str | None = None
    director_name: str | None = Field(default=None, max_length=200)
    director_position: str | None = Field(default=None, max_length=100)
    tax_system: str | None = Field(default=None, max_length=50)
    default_vat_rate: str = "none"

    @field_validator("name")
    @classmethod
    def nonblank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Укажите наименование")
        return value

    @model_validator(mode="after")
    def checks(self):
        if self.type not in {"ooo", "ip", "self", "legal", "person"}:
            raise ValueError("Неизвестный тип")
        if self.inn and (
            not valid_inn(self.inn)
            or len(self.inn) != (10 if self.type in {"ooo", "legal"} else 12)
        ):
            raise ValueError("Неверный ИНН")
        if self.kpp and (self.type not in {"ooo", "legal"} or not _digits(self.kpp, 9)):
            raise ValueError("Неверный КПП")
        if self.ogrn and (
            not valid_ogrn(self.ogrn)
            or len(self.ogrn) != (13 if self.type in {"ooo", "legal"} else 15)
        ):
            raise ValueError("Неверный ОГРН/ОГРНИП")
        if not valid_bank(self.bik, self.account_number, self.correspondent_account):
            raise ValueError("Неверные банковские реквизиты")
        if self.default_vat_rate not in VAT_PERIODS:
            raise ValueError("Неверная ставка НДС")
        return self


def parse_decimal(value: str, *, positive: bool = True) -> Decimal:
    try:
        result = Decimal(value.strip().replace(",", "."))
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError("Введите число") from exc
    if (
        not result.is_finite()
        or (positive and result <= 0)
        or (not positive and result < 0)
        or abs(result) > 10**12
    ):
        raise ValueError("Число вне допустимого диапазона")
    return result
