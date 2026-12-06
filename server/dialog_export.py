from collections import defaultdict
from html import escape
from io import BytesIO
import json
import os
from pathlib import Path
import re

from .journal import dump

SECRET_KEYS = {"authorization", "cookie", "set_cookie", "password", "one_c_password", "api_key",
               "access_token", "refresh_token", "bearer_token", "session_id", "mcp_session_id"}
LABELS = {"tool": "Вызов инструмента", "dispatch": "Отправленные параметры", "mcp_response": "Ответ MCP",
          "result": "Результат", "cleanup": "Закрытие сеанса", "status": "Состояние", "model": "Шаг модели",
          "model_request": "Запрос к модели"}
LABELS.update(write_proposal="Предложение записи в 1С", write_decision="Решение аналитика",
              write_result="Результат записи в 1С", write_inspection="Проверка текущих данных в 1С",
              write_inspection_closed="Завершение проверки аналитиком", write_proposal_replaced="Замена предложения",
              write_preview_error="Ошибка повторного предпросмотра")
PHASES = {"running": "Выполняется", "paused": "На паузе", "stopped": "Остановлен", "interrupted": "Прерван", "done": "Завершён"}
MISSING_VERSION = "Версия не записана"
CONTEXT_MODES = {"auto": "автоматический", "manual": "ручной"}
CONTEXT_SOURCES = {"provider": "метаданные провайдера", "catalog": "каталог модели",
                   "manual": "ручная настройка", "fallback": "запасное окно"}


def redact(value):
    if isinstance(value, dict):
        return {key: ("[скрыто]" if key.lower().replace("-", "_") in SECRET_KEYS else redact(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        value = re.sub(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9_+.=/~-]{8,}", r"\1 [скрыто]", value)
        return re.sub(r"""(?i)(["']?(?:password|one_c_password|access_token|refresh_token|api_key|session_id)["']?\s*[:=]\s*)(["'])([^"'\r\n]*)(["'])""",
                      r"\1\2[скрыто]\4", value)
    return value


def executions(turn):
    yield turn["meta"]
    for event in turn["events"]:
        if event["kind"] == "status" and "execution" in event["data"]:
            yield event["data"]["execution"]


def execution_version(execution):
    return redact(execution.get("app_version") or MISSING_VERSION)


def execution_details(execution):
    def tokens(value):
        return f"{value:,}".replace(",", " ") if type(value) is int else "не записано"

    if "context_window" not in execution:
        return "Контекст не записан."
    return (f"Провайдер {redact(execution.get('provider') or 'не записан')} · "
            f"модель {redact(execution.get('model') or 'не записана')} · "
            f"режим {CONTEXT_MODES.get(execution.get('context_mode'), 'не записан')} · "
            f"окно {tokens(execution.get('context_window'))} · резерв {tokens(execution.get('response_reserve'))} · "
            f"источник лимита {CONTEXT_SOURCES.get(execution.get('context_source'), 'не записан')}")


def diagnostics(turns, *, include_execution=False, offset=0):
    for i, turn in enumerate(turns, offset + 1):
        prefix = f"Сообщение {i}, {PHASES[turn['phase']].lower()}"
        version = execution_version(turn["meta"])
        if include_execution:
            prefix += f" · {version}"
        yield prefix, ""
        if include_execution:
            yield execution_details(turn["meta"]), ""
        for event in turn["events"]:
            kind = event["kind"]
            if kind == "context" and include_execution:
                data = {key: value for key, value in event["data"].items() if key != "profile"}
                yield f"{event['time']} — Контекст", json.dumps(redact(data), ensure_ascii=False, indent=2)
                continue
            if kind not in LABELS:
                continue
            data = dict(event["data"])
            if execution := data.pop("execution", None):
                if include_execution:
                    current = execution_version(execution)
                    change = f" · {version} → {current}" if current != version else f" · {current}"
                    yield f"{event['time']} — Продолжение ответа{change}", ""
                    yield execution_details(execution), ""
                    version = current
            if "full_result" in data:
                data["result"] = data.pop("full_result")
            yield f"{event['time']} — {LABELS[kind]}", json.dumps(redact(data), ensure_ascii=False, indent=2)


def content(thread):
    for message in thread["messages"]:
        yield ("Аналитик" if message["role"] == "user" else "Агент"), message["content"]


def meta_lines(context, turns):
    models = dict.fromkeys(turn["meta"].get("model", "") for turn in turns)
    return [f"Проект {context['repo']} · ветка main", f"База {context['base']}",
            "Модели " + (", ".join(filter(None, models)) or "не записаны")]


def fence(value, language=""):
    size = max([2, *[len(match.group()) for match in re.finditer(r"`+", value)]]) + 1
    ticks = "`" * size
    return f"{ticks}{language}\n{value}\n{ticks}"


def table_markdown(headers, rows):
    def cell(value):
        return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")
    return "\n".join(["| " + " | ".join(map(cell, headers)) + " |", "| " + " | ".join(["---"] * len(headers)) + " |",
                      *["| " + " | ".join(map(cell, row)) + " |" for row in rows]])


def markdown(thread, context, turns):
    legacy = max(0, sum(message["role"] == "user" for message in thread["messages"]) - len(turns))
    versions = dict.fromkeys(execution_version(execution) for turn in turns for execution in executions(turn))
    if legacy or not versions:
        versions = {MISSING_VERSION: None, **versions}
    lines = [f"# {thread['title']}", *meta_lines(context, turns), "Версия выполнения · " + ", ".join(versions)]
    for author, parts in content(thread):
        lines.append("## " + author)
        for part in parts:
            if part["type"] == "text":
                lines.append(redact(part["text"]))
            elif part["type"] == "tool-call":
                artifact = (part.get("result") or {}).get("artifact") if isinstance(part.get("result"), dict) else None
                lines.append(f"### {part['toolName']}")
                lines.append(fence(dump(redact(part["args"])), "json"))
                if "result" in part:
                    if artifact and artifact["format"] == "table":
                        lines.append(table_markdown(artifact["headers"], artifact["rows"]))
                    elif artifact:
                        lines.append("Вложение " + artifact.get("filename", artifact["title"]))
                    else:
                        lines.append(fence(dump(redact(part["result"])), "json"))
                else:
                    lines.append("Результат отсутствует.")
    if thread.get("reason"):
        lines.append("**Состояние ответа** — " + redact(thread["reason"]))
    lines.append("## Журнал инструментов")
    if legacy and turns:
        lines.append(f"Ранние сообщения (до {legacy} включительно) · {MISSING_VERSION}")
    if not turns:
        lines.append("Для этого диалога доступны вызовы и результаты из переписки.")
    for title, payload in diagnostics(turns, include_execution=True, offset=legacy):
        lines.append("### " + title)
        if payload:
            lines.append(fence(payload, "json"))
    return ("\n\n".join(lines) + "\n").encode("utf-8")


def pdf(thread, context, turns, lookup):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Image, LongTable, PageBreak, Paragraph, Preformatted, SimpleDocTemplate, Spacer, TableStyle
    fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    regular, bold = fonts / "arial.ttf", fonts / "arialbd.ttf"
    if not regular.exists():
        fonts = Path("/usr/share/fonts/truetype/dejavu")
        regular, bold = fonts / "DejaVuSans.ttf", fonts / "DejaVuSans-Bold.ttf"
    pdfmetrics.registerFont(TTFont("Analyst", str(regular)))
    pdfmetrics.registerFont(TTFont("AnalystBold", str(bold)))
    styles = getSampleStyleSheet()
    for name in ("Title", "Heading1", "Heading2", "Heading3", "Normal", "Code"):
        styles[name].fontName = "Analyst" if name in {"Normal", "Code"} else "AnalystBold"
        styles[name].textColor = colors.HexColor("#213740")
    body = ParagraphStyle("Body", parent=styles["Normal"], fontSize=10, leading=14, spaceAfter=6)
    code = ParagraphStyle("Trace", parent=styles["Code"], fontSize=8, leading=11, borderPadding=0)
    buffer = BytesIO()
    page = SimpleDocTemplate(buffer, pagesize=A4, title=thread["title"], leftMargin=43, rightMargin=43, topMargin=38, bottomMargin=43)
    story = [Paragraph(escape(redact(thread["title"])), styles["Title"])]
    placed_images = set()
    def paragraph(value, style=body):
        story.append(Paragraph(escape(redact(value)).replace("\n", "<br/>"), style))
    def lines(value):
        for segment in value.expandtabs(4).splitlines():
            for offset in range(0, max(1, len(segment)), 78):
                yield segment[offset:offset + 78]
    def tabular(data):
        headers, rows = data["headers"], data["rows"]
        if len(headers) > 10:
            story.append(Preformatted("\n".join(lines(table_markdown(headers, rows))), code))
            return
        grid = [[Paragraph(escape(str(cell if cell is not None else "")), body) for cell in row] for row in [headers, *rows]]
        table = LongTable(grid, colWidths=[page.width / len(headers)] * len(headers), repeatRows=1, splitInRow=1)
        table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e1eeea")),
                                  ("VALIGN", (0, 0), (-1, -1), "TOP"), ("GRID", (0, 0), (-1, -1), .4, colors.lightgrey)]))
        story.append(table)
        story.append(Spacer(1, 12))
    def graphic(item):
        identity = item["artifact_id"]
        if identity in placed_images:
            return
        try:
            image = Image(BytesIO(lookup(identity)["data"]))
        except (OSError, KeyError, ValueError):
            paragraph("График отсутствует в хранилище диалога.")
            return
        scale = min(page.width / image.drawWidth, 385 / image.drawHeight, 1)
        image.drawWidth *= scale
        image.drawHeight *= scale
        story.append(image)
        placed_images.add(identity)
    def render_text(source):
        block = []
        fenced = False
        def flush():
            if block:
                paragraph("\n".join(block))
                block.clear()
        rows = redact(source).splitlines()
        index = 0
        while index < len(rows):
            line = rows[index]
            if line.lstrip().startswith("```"):
                if fenced:
                    story.append(Preformatted("\n".join(lines("\n".join(block))), code))
                    block.clear()
                else:
                    flush()
                fenced = not fenced
            elif fenced:
                block.append(line)
            elif not line.strip():
                flush()
            elif line.startswith("#") and " " in line:
                flush()
                paragraph(line.split(" ", 1)[1], styles["Heading3"])
            elif ("|" in line and index + 1 < len(rows) and "|" in rows[index + 1] and
                    re.fullmatch(r"[| :\-]+", rows[index + 1]) and "-" in rows[index + 1]):
                flush()
                def cells(row):
                    return [cell.strip() for cell in re.split(r"(?<!\\)\|", row.strip().strip("|"))]
                headings = cells(line)
                values = []
                index += 2
                while index < len(rows) and "|" in rows[index]:
                    row = cells(rows[index])
                    values.append((row + [""] * len(headings))[:len(headings)])
                    index += 1
                tabular({"headers": headings, "rows": values})
                continue
            else:
                block.append(line)
            index += 1
        if fenced:
            story.append(Preformatted("\n".join(lines("\n".join(block))), code))
        else:
            flush()
    for line in meta_lines(context, turns):
        paragraph(line)
    for author, parts in content(thread):
        paragraph(author, styles["Heading2"])
        for part in parts:
            if part["type"] == "text":
                render_text(part["text"])
            elif part["type"] == "tool-call":
                result = part.get("result")
                artifact = result.get("artifact") if isinstance(result, dict) else None
                if artifact:
                    paragraph(artifact["title"], styles["Heading3"])
                    if artifact["format"] == "table":
                        tabular(artifact)
                    elif artifact["format"] == "png":
                        graphic(artifact)
                    else:
                        paragraph("Вложение " + artifact.get("filename", artifact["title"]))
                        for preview in artifact.get("preview") or []:
                            if "headers" in preview:
                                if preview.get("name"):
                                    paragraph(preview["name"])
                                tabular(preview)
                                if preview.get("row_count", 0) > len(preview["rows"]):
                                    paragraph(f"В предпросмотре {len(preview['rows'])} из {preview['row_count']} строк.")
                            elif "artifact_id" in preview:
                                graphic(preview)
    if thread.get("reason"):
        paragraph(thread["reason"])
    story.append(PageBreak())
    paragraph("Журнал инструментов", styles["Heading1"])
    if not turns:
        for _, parts in content(thread):
            for part in parts:
                if part["type"] == "tool-call":
                    paragraph(part["toolName"], styles["Heading3"])
                    story.append(Preformatted("\n".join(lines(dump(redact(part)))), code))
    for heading, payload in diagnostics(turns):
        paragraph(heading, styles["Heading3"])
        if payload:
            story.append(Preformatted("\n".join(lines(payload)), code))
    def footer(canvas, document):
        canvas.setFont("Analyst", 9)
        canvas.drawRightString(A4[0] - 43, 23, str(document.page))
    page.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()
