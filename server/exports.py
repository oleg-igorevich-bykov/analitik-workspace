from io import BytesIO
import math
import re

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, PieChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from PIL import Image

from .agent import schema
from .graphics import chart_image, flowchart_image


def specification(properties, required):
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


TEXT = {"type": "string"}
NUM = {"type": "integer", "minimum": 1}
CELL = {"anyOf": [TEXT, {"type": "number"}, {"type": "boolean"}, {"type": "null"}]}
CHART = {"type": "string", "enum": ["bar", "line", "pie"]}


def array(items):
    return {"type": "array", "items": items}


TABLE_PROPS = {"headers": array(TEXT), "rows": array(array(CELL))}
TABLE = specification(TABLE_PROPS, ["headers", "rows"])
EXCEL_CHART = specification({"title": TEXT, "kind": CHART, "category_column": NUM, "series_columns": array(NUM)},
                            ["title", "kind", "category_column", "series_columns"])
WORD_BLOCK = specification({"kind": {"type": "string", "enum": ["heading", "paragraph", "table", "image"]},
                            "text": TEXT, "table": TABLE, "artifact_id": TEXT}, ["kind"])
NODE_LABEL_LIMIT = 62
EDGE_LABEL_LIMIT = 40
NODE = specification({"id": TEXT, "label": {**TEXT, "maxLength": NODE_LABEL_LIMIT},
                      "kind": {"type": "string", "enum": ["start", "process", "decision", "end"]}},
                     ["id", "label", "kind"])
EDGE = specification({"source": TEXT, "target": TEXT, "label": {**TEXT, "maxLength": EDGE_LABEL_LIMIT}}, ["source", "target"])

TOOLS = [
    schema("create_table", "Показать таблицу в чате. Для файла Word или Excel используй create_word или create_excel.",
           specification({"title": TEXT, **TABLE_PROPS}, ["title", "headers", "rows"])),
    schema("create_chart", "Построить диаграмму по числам и показать в чате. Первый столбец — категории, остальные — числовые ряды. "
           "Возвращает artifact_id, который можно сразу вставить в Word через create_word, блок image.",
           specification({"title": TEXT, "kind": CHART, **TABLE_PROPS}, ["title", "kind", "headers", "rows"])),
    schema("create_flowchart", "Построить блок-схему из узлов и направленных переходов. У переходов из условия укажи подписи. "
           f"Подпись блока — до {NODE_LABEL_LIMIT} символов, подпись перехода — до {EDGE_LABEL_LIMIT}. "
           "Возвращает artifact_id, который можно сразу вставить в Word через create_word, блок image.",
           specification({"title": TEXT, "nodes": array(NODE), "edges": array(EDGE)}, ["title", "nodes", "edges"])),
    schema("create_word", "Собрать и открыть готовый Word (.docx). Блоки идут по порядку: heading/paragraph с text, table с table, "
           "image с artifact_id готовой диаграммы из этого чата и необязательной подписью text.",
           specification({"title": TEXT, "blocks": array(WORD_BLOCK)}, ["title", "blocks"])),
    schema("create_excel", "Собрать Excel (.xlsx) с редактируемыми таблицами и встроенными диаграммами. "
           "category_column и series_columns — номера столбцов таблицы от 1. images — artifact_id схем этого чата на отдельных листах.",
           specification({"title": TEXT, "sheets": array(specification(
               {"name": TEXT, **TABLE_PROPS, "charts": array(EXCEL_CHART)}, ["name", "headers", "rows"])),
               "images": array(TEXT)}, ["title", "sheets"])),
]
NAMES = {tool["function"]["name"] for tool in TOOLS}


def text(value, limit=2500):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Ожидается непустой текст длиной до {limit} символов.")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", value):
        raise ValueError("Текст содержит недопустимый управляющий символ.")
    return value.strip()


def table(args, max_rows=3000, max_cols=40):
    headers = args["headers"]
    rows = args["rows"]
    if not isinstance(headers, list) or not 1 <= len(headers) <= max_cols:
        raise ValueError(f"В таблице должно быть от 1 до {max_cols} столбцов.")
    if not isinstance(rows, list) or len(rows) > max_rows or len(rows) * len(headers) > 30000:
        raise ValueError("Сократите число строк или столбцов таблицы.")
    headers = [text(h, 100) for h in headers]
    if len({h.casefold() for h in headers}) != len(headers):
        raise ValueError("Заголовки столбцов должны различаться.")
    for row in rows:
        if not isinstance(row, list) or len(row) != len(headers):
            raise ValueError("Число ячеек в каждой строке должно совпадать с числом заголовков.")
        for value in row:
            if isinstance(value, str) and value.strip():
                text(value, 2000)
            elif isinstance(value, str) and len(value) > 2000:
                raise ValueError("Текст ячейки слишком длинный.")
            elif value is not None and not isinstance(value, (str, bool)):
                if not isinstance(value, (int, float)) or not math.isfinite(value) or abs(value) > 1e100:
                    raise ValueError("В ячейке ожидается текст, конечное число, логическое или пустое значение.")
    return headers, rows


def validate_series(kind, rows, indexes):
    if kind not in ("bar", "line", "pie") or not rows or not indexes:
        raise ValueError("Для диаграммы нужны категории и числовой ряд.")
    for index in indexes:
        values = [row[index] for row in rows if row[index] is not None]
        if not values or any(type(value) not in (int, float) for value in values):
            raise ValueError("Ряд диаграммы должен содержать числа. Пустые ячейки допустимы.")
    if kind == "pie":
        values = [row[indexes[0]] for row in rows]
        if len(indexes) != 1 or any(v is None or v < 0 for v in values) or sum(values) <= 0:
            raise ValueError("Для круговой диаграммы нужен один неотрицательный ряд с положительной суммой.")


def filename(title, extension):
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", title).strip(" .")[:80].rstrip(" .")
    if not base or base.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)],
                                                   *[f"LPT{i}" for i in range(1, 10)]}:
        base = "Материалы аналитика"
    return f"{base}.{extension}"


def word(title, args, lookup):
    doc = Document()
    section = doc.sections[0]
    section.left_margin = section.right_margin = section.top_margin = section.bottom_margin = Inches(1)
    for style in doc.styles:
        if style.type in {WD_STYLE_TYPE.PARAGRAPH, WD_STYLE_TYPE.CHARACTER}:
            style.font.name = "Times New Roman"
            style.font.color.rgb = RGBColor(0, 0, 0)
            for font in style.element.xpath("./w:rPr/w:rFonts"):
                for name in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
                    font.attrib.pop(qn("w:" + name), None)
    normal = doc.styles["Normal"]
    normal.font.size = Pt(12)
    normal.paragraph_format.line_spacing = 1.1
    normal.paragraph_format.space_after = Pt(6)
    doc.styles["Title"].font.size = Pt(19)
    doc.styles["Heading 1"].font.size = Pt(15)
    for border in doc.styles["Title"].element.xpath("./w:pPr/w:pBdr/w:bottom"):
        border.set(qn("w:val"), "nil")
    doc.add_paragraph(title, "Title")
    blocks = args["blocks"]
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 45:
        raise ValueError("Добавьте от 1 до 45 блоков Word.")
    preview = []
    for block in blocks:
        kind = block["kind"]
        if kind in {"heading", "paragraph"}:
            phrase = text(block["text"], 250 if kind == "heading" else 6500)
            doc.add_paragraph(phrase, "Heading 1" if kind == "heading" else None)
            preview.append({"kind": kind, "text": phrase})
        elif kind == "table":
            headers, rows = table(block["table"], max_rows=180, max_cols=8)
            grid = doc.add_table(rows=1, cols=len(headers), style="Table Grid")
            props = grid.rows[0]._tr.get_or_add_trPr()
            props.append(OxmlElement("w:tblHeader"))
            for row_index, values in enumerate([headers, *rows]):
                cells = grid.rows[0].cells if row_index == 0 else grid.add_row().cells
                for cell, value in zip(cells, values):
                    p = cell.paragraphs[0]
                    p.paragraph_format.space_after = Pt(3)
                    if isinstance(value, (float, int)) and not isinstance(value, bool):
                        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                    run = p.add_run("" if value is None else str(value))
                    run.bold = row_index == 0
                    if row_index == 0:
                        fill = OxmlElement("w:shd")
                        fill.set(qn("w:fill"), "E8F2EF")
                        cell._tc.get_or_add_tcPr().append(fill)
            preview.append({"kind": kind, "headers": headers, "rows": rows[:12], "row_count": len(rows)})
        elif kind == "image":
            item = lookup(block["artifact_id"])
            with Image.open(BytesIO(item["data"])) as picture:
                width = min(6.45, 7.25 * picture.width / picture.height)
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.keep_with_next = bool(block.get("text"))
            p.add_run().add_picture(BytesIO(item["data"]), width=Inches(width))
            caption = text(block["text"], 240) if block.get("text") else ""
            if caption:
                doc.add_paragraph(caption, "Caption")
            preview.append({"kind": kind, "artifact_id": block["artifact_id"], "text": caption})
        else:
            raise ValueError("Неизвестный блок Word.")
    buffer = BytesIO()
    doc.save(buffer)
    return buffer.getvalue(), preview


def excel(title, args, lookup):
    workbook = Workbook()
    workbook.remove(workbook.active)
    previews = []
    sheets = args["sheets"]
    if not isinstance(sheets, list) or not 1 <= len(sheets) <= 12:
        raise ValueError("Добавьте от 1 до 12 листов Excel.")
    for idx, spec in enumerate(sheets, 1):
        name = text(spec["name"], 31)
        if re.search(r'[:\\/?*\[\]]', name) or name in workbook.sheetnames:
            raise ValueError("Названия листов должны быть уникальными и без символов : \\ / ? * [ ].")
        headers, rows = table(spec)
        sheet = workbook.create_sheet(name)
        sheet.sheet_view.showGridLines = False
        sheet.column_dimensions["A"].width = 2
        sheet["B2"] = title
        sheet["B2"].font = Font(name="Calibri", size=16, bold=True, color="213740")
        sheet["B3"] = name
        sheet["B3"].font = Font(name="Calibri", color="587477")
        sheet.freeze_panes = "C6"
        sheet.row_dimensions[5].height = 24
        for offset, col_name in enumerate(headers, 2):
            letter = get_column_letter(offset)
            max_length = max([len(col_name), *(len(str(row[offset - 2] or "")) for row in rows)])
            sheet.column_dimensions[letter].width = max(13, min(max_length + 4, 44))
            sheet.cell(2, offset).border = Border(bottom=Side(style="thin", color="CADAD7"))
        for ri, values in enumerate([headers, *rows], 5):
            for ci, value in enumerate(values, 2):
                cell = sheet.cell(ri, ci, value=value)
                if isinstance(value, str):
                    cell.data_type = "s"
                cell.alignment = Alignment(vertical="center", wrap_text=True)
                if ri == 5:
                    cell.fill = PatternFill("solid", fgColor="17695E")
                    cell.font = Font(name="Calibri", color="FFFFFF", bold=True)
        if rows:
            area = f"B5:{get_column_letter(len(headers) + 1)}{5 + len(rows)}"
            grid = Table(displayName=f"AnalystTable{idx}", ref=area)
            grid.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
            sheet.add_table(grid)
        charts = spec.get("charts", [])
        if len(charts) > 8:
            raise ValueError("На одном листе поддерживается до 8 диаграмм.")
        for series_index, chart in enumerate(charts):
            kind = chart["kind"]
            category = chart["category_column"]
            series = chart["series_columns"]
            if (not isinstance(series, list) or any(type(x) is not int or not 1 <= x <= len(headers)
                for x in [category, *series]) or category in series or len(set(series)) != len(series)):
                raise ValueError("Проверьте номера столбцов диаграммы.")
            validate_series(kind, rows, [i - 1 for i in series])
            graph = {"bar": BarChart, "line": LineChart, "pie": PieChart}[kind]()
            graph.title = text(chart["title"], 105)
            graph.width, graph.height = 18, 11
            if kind == "bar":
                graph.type = "col"
            graph.display_blanks = "gap"
            for i in series:
                graph.add_data(Reference(sheet, min_col=i + 1, min_row=5, max_row=5 + len(rows)), titles_from_data=True)
            graph.set_categories(Reference(sheet, min_col=category + 1, min_row=6, max_row=5 + len(rows)))
            if len(series) == 1 and kind != "pie":
                graph.legend = None
            sheet.add_chart(graph, f"{get_column_letter(len(headers) + 3)}{5 + series_index * 24}")
        previews.append({"name": name, "headers": headers, "rows": rows[:12], "row_count": len(rows), "chart_count": len(charts)})
    images = args.get("images", [])
    if len(images) > 8:
        raise ValueError("В книгу можно включить до 8 схем.")
    for idx, item_id in enumerate(images, 1):
        from openpyxl.drawing.image import Image as SpreadsheetImage
        item = lookup(item_id)
        picture = SpreadsheetImage(BytesIO(item["data"]))
        scale = min(1, 1100 / picture.width)
        picture.width, picture.height = int(picture.width * scale), int(picture.height * scale)
        name = f"Схема {idx}"
        while name in workbook.sheetnames:
            name += " (2)"
        sheet = workbook.create_sheet(name)
        sheet.sheet_view.showGridLines = False
        sheet["B2"] = item["title"]
        sheet["B2"].font = Font(name="Calibri", size=16, bold=True, color="213740")
        sheet.add_image(picture, "B4")
        previews.append({"name": name, "artifact_id": item_id})
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue(), previews


def make(name, args, lookup):
    title = text(args["title"], 130)
    if name == "create_table":
        headers, rows = table(args, max_rows=60, max_cols=12)
        return {"title": title, "format": "table", "headers": headers, "rows": rows}, None
    if name == "create_word":
        data, preview = word(title, args, lookup)
        extension = "docx"
    elif name == "create_excel":
        data, preview = excel(title, args, lookup)
        extension = "xlsx"
    elif name == "create_chart":
        headers, rows = table(args, max_rows=75, max_cols=7)
        kind = args["kind"]
        if kind == "pie" and len(rows) > 10:
            raise ValueError("Объедините небольшие категории круговой диаграммы. Поддерживается до 10 категорий.")
        validate_series(kind, rows, list(range(1, len(headers))))
        data = chart_image(title, kind, headers, rows)
        preview, extension = {"headers": headers, "rows": rows[:12], "row_count": len(rows)}, "png"
    elif name == "create_flowchart":
        if not 1 <= len(args["nodes"]) <= 24 or len(args["edges"]) > 36:
            raise ValueError("Схема поддерживает до 24 блоков и 36 переходов.")
        errors = []
        for field, limit in (("nodes", NODE_LABEL_LIMIT), ("edges", EDGE_LABEL_LIMIT)):
            for index, item in enumerate(args[field]):
                label = item.get("label")
                if isinstance(label, str) and len(label) > limit:
                    errors.append(f"{field}[{index}].label — {len(label)} символов при пределе до {limit}.")
        if errors:
            raise ValueError("\n".join(errors))
        nodes = {}
        for node in args["nodes"]:
            key, kind = text(node["id"], 40), node["kind"]
            if key in nodes or kind not in {"start", "process", "decision", "end"}:
                raise ValueError("Проверьте уникальность и типы блоков схемы.")
            nodes[key] = (text(node["label"], NODE_LABEL_LIMIT), kind)
        edges = []
        for edge in args["edges"]:
            if edge["source"] not in nodes or edge["target"] not in nodes:
                raise ValueError("Переход ссылается на неизвестный блок.")
            label = text(edge["label"], EDGE_LABEL_LIMIT) if edge.get("label") else ""
            edges.append((edge["source"], edge["target"], label))
        data = flowchart_image(title, nodes, edges)
        preview, extension = None, "png"
    else:
        raise ValueError("Неизвестный инструмент подготовки материалов.")
    return {"title": title, "format": extension, "filename": filename(title, extension), "preview": preview}, data
