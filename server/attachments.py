import base64
import binascii
from io import BytesIO
import json
from pathlib import PurePath
from zipfile import BadZipFile, ZipFile

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table
from lxml.etree import XMLSyntaxError
from openpyxl import load_workbook
from PIL import Image, ImageOps, UnidentifiedImageError

from .exports import text
from .pii_payload import safe_slice

MAX_UPLOAD = 6 * 1024 * 1024
MAX_EXCERPT = 11000
IMAGE_TYPES = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}


def office_guard(raw):
    with ZipFile(BytesIO(raw)) as package:
        entries = package.infolist()
        if len(entries) > 5000 or sum(item.file_size for item in entries) > 48 * 1024 * 1024:
            raise ValueError("После распаковки документ слишком велик.")


def extract(filename, encoded, *, image_filter=None, text_filter=None):
    name = text(filename, 170)
    if PurePath(name).name != name or any(ch in name for ch in ("\\", "/")):
        raise ValueError("Ожидается имя файла.")
    extension = PurePath(name).suffix.lower()
    if extension not in {".docx", ".xlsx", ".csv", ".txt", *IMAGE_TYPES}:
        raise ValueError("Можно добавить DOCX, XLSX, CSV, TXT, PNG, JPEG или WEBP.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Некорректные данные вложения.") from None
    if not 0 < len(raw) <= MAX_UPLOAD:
        raise ValueError("Размер одного вложения должен быть от 1 байта до 6 МиБ.")
    try:
        if extension in {".docx", ".xlsx"}:
            office_guard(raw)
        if extension == ".docx":
            parts = []
            for block in Document(BytesIO(raw)).iter_inner_content():
                if isinstance(block, Table):
                    parts.extend(json.dumps([cell.text for cell in row.cells], ensure_ascii=False) for row in block.rows)
                else:
                    parts.append(block.text)
            body = "\n".join(parts)
        elif extension == ".xlsx":
            workbook = load_workbook(BytesIO(raw), read_only=True, data_only=True, keep_links=False)
            try:
                parts, length, clipped = [], 0, False
                for sheet in workbook.worksheets:
                    parts.append(f"Лист {sheet.title}")
                    clipped |= bool((sheet.max_column or 0) > 50 or (sheet.max_row or 0) > 3000)
                    for row in sheet.iter_rows(max_col=min(sheet.max_column or 50, 50), max_row=3000, values_only=True):
                        if any(value is not None for value in row):
                            line = json.dumps(row, ensure_ascii=False, default=str)
                            parts.append(line)
                            length += len(line)
                            if length >= MAX_EXCERPT:
                                break
                    if length >= MAX_EXCERPT:
                        break
                body = "\n".join(parts)
                if clipped and len(body) <= MAX_EXCERPT:
                    body += "\n[Вложение сокращено до 50 столбцов и 3000 строк на лист.]"
            finally:
                workbook.close()
        elif extension in IMAGE_TYPES:
            with Image.open(BytesIO(raw)) as image:
                if image.format != IMAGE_TYPES[extension] or image.width * image.height > 24_000_000:
                    raise ValueError("Некорректный формат или слишком большие размеры изображения.")
                source = ImageOps.exif_transpose(image)
                if image_filter:
                    return name, image_filter(source)
                source.thumbnail((1900, 1900))
                buffer = BytesIO()
                if source.mode in {"RGBA", "LA"} or "transparency" in source.info:
                    alpha = source.convert("RGBA")
                    background = Image.new("RGB", source.size, "white")
                    background.paste(alpha, mask=alpha.getchannel("A"))
                    source = background
                source.convert("RGB").save(buffer, format="JPEG", quality=93)
            return name, "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
        else:
            try:
                body = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                body = raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "cp1251")
            if "\x00" in body:
                raise ValueError("Вложение должно содержать текст.")
    except (BadZipFile, KeyError, OSError, StopIteration, XMLSyntaxError, PackageNotFoundError,
            UnidentifiedImageError, Image.DecompressionBombError):
        raise ValueError("Не удалось прочитать вложение. Проверьте формат документа.") from None
    def limited(value):
        suffix = "\n[Вложение сокращено.]" if len(value) > MAX_EXCERPT else ""
        return safe_slice(value, 0, MAX_EXCERPT) + suffix

    if text_filter:
        return name, (limited(body), limited(text_filter(body)))
    return name, limited(body)
