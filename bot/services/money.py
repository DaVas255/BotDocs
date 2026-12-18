from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")


def round_money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def to_kopecks(value: Decimal) -> int:
    return int(round_money(value) * 100)


def from_kopecks(value: int) -> Decimal:
    return Decimal(value) / 100


@dataclass(frozen=True)
class LineTotal:
    subtotal: int
    vat: int
    total: int


def calculate_line(quantity: Decimal, price: Decimal, vat_rate: str, vat_mode: str) -> LineTotal:
    if quantity <= 0 or price < 0 or vat_mode not in {"included", "extra"}:
        raise ValueError("Неверные параметры позиции")
    amount = round_money(quantity * price)
    if vat_rate == "none":
        return LineTotal(to_kopecks(amount), 0, to_kopecks(amount))
    rate = Decimal(vat_rate) / 100
    if vat_mode == "included":
        total = to_kopecks(amount)
        vat = to_kopecks(amount * rate / (1 + rate))
        return LineTotal(total - vat, vat, total)
    subtotal = to_kopecks(amount)
    vat = to_kopecks(amount * rate)
    return LineTotal(subtotal, vat, subtotal + vat)


ONES = ("", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять")
TEENS = (
    "десять",
    "одиннадцать",
    "двенадцать",
    "тринадцать",
    "четырнадцать",
    "пятнадцать",
    "шестнадцать",
    "семнадцать",
    "восемнадцать",
    "девятнадцать",
)
TENS = (
    "",
    "",
    "двадцать",
    "тридцать",
    "сорок",
    "пятьдесят",
    "шестьдесят",
    "семьдесят",
    "восемьдесят",
    "девяносто",
)
HUNDREDS = (
    "",
    "сто",
    "двести",
    "триста",
    "четыреста",
    "пятьсот",
    "шестьсот",
    "семьсот",
    "восемьсот",
    "девятьсот",
)
FORMS = (
    ("рубль", "рубля", "рублей"),
    ("тысяча", "тысячи", "тысяч"),
    ("миллион", "миллиона", "миллионов"),
    ("миллиард", "миллиарда", "миллиардов"),
)


def _form(number: int, forms: tuple[str, str, str]) -> str:
    if 11 <= number % 100 <= 14:
        return forms[2]
    return forms[0] if number % 10 == 1 else forms[1] if 2 <= number % 10 <= 4 else forms[2]


def _triplet(number: int, feminine: bool) -> list[str]:
    parts = [HUNDREDS[number // 100]]
    tail = number % 100
    if 10 <= tail < 20:
        parts.append(TEENS[tail - 10])
    else:
        parts.append(TENS[tail // 10])
        unit = tail % 10
        parts.append(
            ("одна" if feminine else "один")
            if unit == 1
            else ("две" if feminine else "два")
            if unit == 2
            else ONES[unit]
        )
    return [part for part in parts if part]


def money_words(kopecks: int) -> str:
    if kopecks < 0 or kopecks >= 10**14:
        raise ValueError("Сумма вне диапазона")
    rubles, cents = divmod(kopecks, 100)
    if rubles == 0:
        words = ["ноль"]
    else:
        words = []
        chunks = []
        value = rubles
        while value:
            chunks.append(value % 1000)
            value //= 1000
        for rank in reversed(range(len(chunks))):
            chunk = chunks[rank]
            if chunk:
                words.extend(_triplet(chunk, rank == 1))
                if rank:
                    words.append(_form(chunk, FORMS[rank]))
    words.append(_form(rubles, FORMS[0]))
    return f"{' '.join(words).capitalize()} {cents:02d} коп."
