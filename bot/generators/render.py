from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from bot.services.money import from_kopecks, money_words

TITLES = {
    "invoice": "Счет на оплату",
    "act": "Акт оказанных услуг",
    "waybill": "Товарная накладная",
}
FILE_TITLES = {"invoice": "Счет", "act": "Акт", "waybill": "Накладная"}


def _font() -> str:
    if "DejaVu" not in pdfmetrics.getRegisteredFontNames():
        paths = [
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            Path("C:/Windows/Fonts/arial.ttf"),
        ]
        path = next((p for p in paths if p.exists()), None)
        if not path:
            raise RuntimeError("Не найден шрифт с поддержкой кириллицы")
        pdfmetrics.registerFont(TTFont("DejaVu", str(path)))
    return "DejaVu"


def _party_lines(data: dict) -> list[str]:
    lines = [data["name"]]
    for label, key in (
        ("ИНН", "inn"),
        ("КПП", "kpp"),
        ("ОГРН", "ogrn"),
        ("Адрес", "address"),
        ("Банк", "bank_name"),
        ("БИК", "bik"),
        ("Р/с", "account_number"),
        ("К/с", "correspondent_account"),
    ):
        if data.get(key):
            lines.append(f"{label}: {data[key]}")
    return lines


def _rows(document):
    for index, item in enumerate(document.items, 1):
        yield [
            index,
            item.name,
            item.unit,
            item.quantity,
            f"{from_kopecks(item.price_kopecks):.2f}",
            "Без НДС" if item.vat_rate == "none" else f"{item.vat_rate}%",
            f"{from_kopecks(item.vat_kopecks):.2f}",
            f"{from_kopecks(item.total_kopecks):.2f}",
        ]


def _safe_excel(value: str) -> str:
    return "'" + value if value.startswith(("=", "+", "-", "@")) else value


def render_pdf(document) -> bytes:
    if document.template_version != "1":
        raise ValueError("Неизвестная версия шаблона")
    font = _font()
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=30, rightMargin=30, topMargin=35, bottomMargin=35
    )
    styles = getSampleStyleSheet()
    body = ParagraphStyle("body-ru", parent=styles["Normal"], fontName=font, fontSize=8, leading=11)
    heading = ParagraphStyle("heading-ru", parent=body, fontSize=14, leading=18, spaceAfter=12)
    tiny = ParagraphStyle("tiny-ru", parent=body, fontSize=7, leading=9)
    story = [
        Paragraph(
            f"{TITLES[document.type]} № {escape(document.number)} от {document.date:%d.%m.%Y}",
            heading,
        )
    ]
    for label, party in (
        ("Поставщик", document.organization_snapshot),
        ("Покупатель", document.counterparty_snapshot),
    ):
        story.append(
            Paragraph(
                f"<b>{label}</b>: " + "<br/>".join(escape(x) for x in _party_lines(party)), body
            )
        )
        story.append(Spacer(1, 8))
    data = [
        [
            Paragraph(x, tiny)
            for x in ("№", "Наименование", "Ед.", "Кол.", "Цена", "НДС", "Сумма НДС", "Итого")
        ]
    ]
    for row in _rows(document):
        data.append([Paragraph(escape(str(value)), tiny) for value in row])
    table = Table(data, colWidths=[22, 160, 31, 39, 61, 43, 61, 61], repeatRows=1, hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#777777")),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e9edf3")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.extend([table, Spacer(1, 12)])
    for label, value in (
        ("Без НДС", document.subtotal_kopecks),
        ("НДС", document.vat_kopecks),
        ("Итого", document.total_kopecks),
    ):
        story.append(Paragraph(f"{label}: {from_kopecks(value):.2f} руб.", body))
    story.append(Spacer(1, 8))
    story.append(Paragraph(escape(money_words(document.total_kopecks)), body))
    story.append(Spacer(1, 22))
    if document.type != "invoice":
        story.append(Paragraph("Сдал: ____________________     Принял: ____________________", body))
    else:
        story.append(Paragraph("Руководитель: ____________________", body))
    story.append(Spacer(1, 12))
    story.append(Paragraph("Документ сформирован без электронной подписи.", tiny))
    doc.build(story)
    return buffer.getvalue()


def render_excel(document) -> bytes:
    if document.template_version != "1":
        raise ValueError("Неизвестная версия шаблона")
    book = Workbook()
    sheet = book.active
    sheet.title = FILE_TITLES[document.type]
    sheet.append([f"{TITLES[document.type]} № {document.number} от {document.date:%d.%m.%Y}"])
    for label, party in (
        ("Поставщик", document.organization_snapshot),
        ("Покупатель", document.counterparty_snapshot),
    ):
        sheet.append([label, _safe_excel("\n".join(_party_lines(party)))])
    sheet.append([])
    sheet.append(["№", "Наименование", "Ед.", "Кол.", "Цена", "НДС", "Сумма НДС", "Итого"])
    for row in _rows(document):
        sheet.append([_safe_excel(value) if isinstance(value, str) else value for value in row])
        for col in (5, 7, 8):
            from decimal import Decimal

            sheet.cell(sheet.max_row, col).value = Decimal(row[col - 1])
            sheet.cell(sheet.max_row, col).number_format = "#,##0.00"
    for label, value in (
        ("Без НДС", document.subtotal_kopecks),
        ("НДС", document.vat_kopecks),
        ("Итого", document.total_kopecks),
    ):
        sheet.append([label, from_kopecks(value)])
        sheet.cell(sheet.max_row, 2).number_format = "#,##0.00"
    sheet.append([money_words(document.total_kopecks)])
    sheet.append(
        ["Сдал: ________________", "Принял: ________________"]
        if document.type != "invoice"
        else ["Руководитель: ________________"]
    )
    for col, width in enumerate((16, 48, 10, 12, 16, 13, 17, 18), 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    line = Side(style="thin", color="999999")
    for row in sheet.iter_rows():
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if 5 <= cell.row <= 5 + len(document.items):
                cell.border = Border(left=line, right=line, top=line, bottom=line)
                if cell.row == 5:
                    cell.font = Font(bold=True)
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.orientation = "landscape"
    sheet.print_options.horizontalCentered = True
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()
