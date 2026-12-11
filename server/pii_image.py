from dataclasses import dataclass
from io import BytesIO
from math import ceil, floor

from PIL import Image, ImageDraw, ImageFont

from .pii_text import ASSETS, PiiPreparationError


@dataclass(frozen=True)
class Word:
    text: str
    box: tuple[int, int, int, int] | None
    confidence: float


def ocr_lines(image):
    try:
        from tesserocr import PSM, RIL, PyTessBaseAPI

        directory = ASSETS / 'tessdata'
        for language in ('rus', 'eng'):
            if not (directory / (language + '.traineddata')).is_file():
                raise FileNotFoundError(language)
        factor = min(2, max(1, 1800 / max(image.size)))
        sample = image.resize(tuple(round(n * factor) for n in image.size), Image.Resampling.LANCZOS) if factor > 1 else image
        with PyTessBaseAPI(path=str(directory), lang='rus+eng', psm=PSM.SPARSE_TEXT) as engine:
            engine.SetImage(sample)
            engine.Recognize()
            iterator = engine.GetIterator()
            if iterator is None:
                return []
            lines = []
            while True:
                if not lines or iterator.IsAtBeginningOf(RIL.TEXTLINE):
                    lines.append([])
                word = (iterator.GetUTF8Text(RIL.WORD) or '').strip()
                box = iterator.BoundingBox(RIL.WORD)
                if word:
                    converted = (floor(box[0] / factor), floor(box[1] / factor), ceil(box[2] / factor), ceil(box[3] / factor)) if box else None
                    lines[-1].append(Word(word, converted, iterator.Confidence(RIL.WORD)))
                if not iterator.Next(RIL.WORD):
                    break
        return [line for line in lines if line]
    except Exception as error:
        raise PiiPreparationError('Не удалось распознать изображение. Проверьте наличие Tesseract и моделей rus и eng или приложите снимок заново.') from error


def opaque(source):
    base = Image.new('RGB', source.size, 'white')
    alpha = source.convert('RGBA')
    base.paste(alpha, mask=alpha.getchannel('A'))
    return base


def _spans(line):
    cursor = 0
    for index, word in enumerate(line):
        end = cursor + len(word.text)
        yield index, cursor, end
        cursor = end + 1


def _text(image, box, value):
    x, y, right, lower = box
    width, height = right - x, lower - y
    if not value or width < 3 or height < 3:
        return
    font = ImageFont.load_default(size=min(32, max(8, height)))
    bounds = font.getbbox(value)
    shape = bounds[2] - bounds[0], bounds[3] - bounds[1]
    label = Image.new('RGB', shape, (255, 255, 255))
    ImageDraw.Draw(label).text((-bounds[0], -bounds[1]), value, fill=(0, 0, 0), font=font)
    label.thumbnail((max(1, width - 2), max(1, height - 2)), Image.Resampling.LANCZOS)
    image.paste(label, (x + (width - label.width) // 2, y + (height - label.height) // 2))


def mask_image(source, vault, detector, recognize=ocr_lines):
    image = opaque(source)
    lines = [line for line in recognize(image) if line]
    if not lines:
        raise PiiPreparationError('На изображении нет читаемого текста. Приложите более чёткий снимок формы.')
    word_list = [word for line in lines for word in line]
    for word in word_list:
        if word.box is None or not (0 <= word.box[0] < word.box[2] <= image.width and
                                    0 <= word.box[1] < word.box[3] <= image.height):
            raise PiiPreparationError('Не удалось надёжно определить координаты текста. Приложите снимок заново.')
    groups = []
    offset = 0
    covered = set()

    def locate(words, start, boundary=None):
        source_text = ' '.join(word.text for word in words)
        spans = list(_spans(words))
        for finding in detector.find(source_text):
            if boundary is not None and not finding.start < boundary < finding.end:
                continue
            indices = [start + n for n, left, right in spans if left < finding.end and right > finding.start]
            if indices and covered.isdisjoint(indices):
                covered.update(indices)
                groups.append((indices, finding.kind, source_text[finding.start:finding.end]))

    for first, second in zip(lines, lines[1:]):
        left, top, _, bottom = first[0].box
        next_left, next_top, _, _ = second[0].box
        if abs(left - next_left) <= max(8, bottom - top) and 0 <= next_top - bottom <= 2 * (bottom - top):
            locate(first + second, offset, len(' '.join(word.text for word in first)))
        offset += len(first)
    offset = 0
    for line in lines:
        locate(line, offset)
        offset += len(line)

    values = vault.assign((kind, value) for _, kind, value in groups)
    draw = ImageDraw.Draw(image)
    regions = {index for index, word in enumerate(word_list) if word.confidence < 60} | covered
    boxes = {}
    for index in regions:
        x, y, right, lower = word_list[index].box
        neighbours = (word.box for i, word in enumerate(word_list) if i not in regions)
        xpad_l = xpad_r = ypad_t = ypad_b = 2
        for left2, top2, right2, bottom2 in neighbours:
            if y < bottom2 and lower > top2:
                if right2 <= x:
                    xpad_l = min(xpad_l, x - right2)
                if left2 >= right:
                    xpad_r = min(xpad_r, left2 - right)
            if x < right2 and right > left2:
                if bottom2 <= y:
                    ypad_t = min(ypad_t, y - bottom2)
                if top2 >= lower:
                    ypad_b = min(ypad_b, top2 - lower)
        box = (max(0, x - xpad_l), max(0, y - ypad_t), min(image.width, right + xpad_r), min(image.height, lower + ypad_b))
        boxes[index] = box
        draw.rectangle((box[0], box[1], box[2] - 1, box[3] - 1), fill=(255, 255, 255))
    for (indices, _, _), value in zip(groups, values):
        first_box = boxes[indices[0]]
        same_line = [boxes[index] for index in indices if boxes[index][1] < first_box[3] and boxes[index][3] > first_box[1]]
        label_box = (first_box[0], min(b[1] for b in same_line), max(b[2] for b in same_line), max(b[3] for b in same_line))
        _text(image, label_box, value)
    return image, set(values)


def encode_image(source):
    image = opaque(source)
    image.thumbnail((1900, 1900), Image.Resampling.LANCZOS)
    buffer = BytesIO()
    image.save(buffer, format='JPEG', quality=93)
    return buffer.getvalue()
