from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re
import sys
from threading import Lock


class PiiPreparationError(ValueError):
    """The request could not be prepared locally for the model."""


ASSETS = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent)) / 'resources' / 'pii'
TAGS = re.compile(r'\[(?:PER|ORG|INN|SNILS|PASSPORT|CARD|ACC|PHONE|LITERAL)_[1-9][0-9]*\]')


@dataclass(frozen=True)
class Finding:
    start: int
    end: int
    kind: str


FORMATS = {
    'INN': r'(?:[0-9]{12}|[0-9]{10}|[0-9]{3}[ -][0-9]{3}[ -][0-9]{4})',
    'SNILS': r'[0-9]{3}[- ]?[0-9]{3}[- ]?[0-9]{3}[ -]?[0-9]{2}',
    'PASSPORT': r'(?:[0-9]{2}[ -][0-9]{2}|[0-9]{4})[ -][0-9]{6}',
    'CARD': r'(?:[0-9]{4}[ -][0-9]{4}[ -][0-9]{4}[ -][0-9]{4}|[0-9]{13,19})',
    'ACC': r'[0-9]{20}',
    'PHONE': r'(?:\+7|8)[ \t\u00a0-]*(?:\([0-9]{3}\)|[0-9]{3})[ \t\u00a0-]*[0-9]{3}[ \t\u00a0-]*[0-9]{2}[ \t\u00a0-]*[0-9]{2}',
}
LABELS = {
    'INN': r'инн|inn', 'SNILS': r'снилс|snils', 'PASSPORT': r'паспорт(?:ные данные)?|passport',
    'CARD': r'(?:номер |банковская )?карта|номер карты|card(?:_number)?',
    'ACC': r'(?:расч[её]тный |банковский |лицевой )сч[её]т|номер сч[её]та|р\s*/\s*с|account(?:_number)?',
    'PHONE': r'телефон|тел\.?|phone(?:_number)?', 'PER': r'фио|ф\.?и\.?о\.?|full_?name',
    'ORG': r'организация|контрагент|organization|company',
}
_NUMERIC = {kind: re.compile(rf'(?<![\w+]){pattern}(?!\w)') for kind, pattern in FORMATS.items()}
_FIELDS = {
    kind: re.compile(rf'(?<!\w)(?:{LABELS[kind]})[\s"\'»]*[:=№-]?[\s"\'«]*({pattern})(?!\w)', re.I)
    for kind, pattern in {**FORMATS, 'PASSPORT': r'[0-9]{2}[ -]?[0-9]{2}[ -]?[0-9]{6}'}.items()
}
_KEYS = {kind: re.compile(rf'^(?:{pattern})$', re.I) for kind, pattern in LABELS.items()}
_NAME = r'[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?'
_INITIALS = r'[А-ЯЁ]\.[ \t]*[А-ЯЁ]\.'
_PERSON = re.compile(rf'(?<!\w)(?:{_INITIALS}\s+{_NAME}|{_NAME}\s+{_INITIALS})(?!\w)')
_FORM = r'(?:ООО|ОАО|ПАО|НАО|АО|ЗАО|НКО|АНО|ФГУП|ГУП|МУП|ТСЖ|ИП|Общество с ограниченной ответственностью)'
_ORG = re.compile(rf'(?<!\w)(?i:{_FORM})[ \t\u00a0]+(?:«[^»\n]+»|"[^"\n]+"|„[^“\n]+“|“[^”\n]+”|[А-ЯЁA-Z][\w-]*(?:[ \t]+[А-ЯЁA-Z][\w-]*){{0,4}})(?!\w)')
_TECHNICAL = re.compile(r'(?<!\w)1[СC](?:\s+[0-9]+(?:\.[0-9]+)+)?(?!\w)|(?<!\w)[A-Za-zА-Яа-яЁё_]\w*(?:\.[A-Za-zА-Яа-яЁё_]\w*)+|'
                        r'(?<!\w)[A-Za-zА-Яа-яЁё_]\w*(?=\(|\s*=)|(?<!\w)[A-ZА-ЯЁ]{2,}[A-Za-zА-Яа-яЁё_]+(?!\w)')
_NER_LOCK = Lock()


def digits(value):
    return re.sub(r'[^0-9]', '', str(value))


def _inn(value):
    nums = list(map(int, value))

    def check(weights, index):
        return sum(a * b for a, b in zip(nums, weights)) % 11 % 10 == nums[index]

    return (check((2, 4, 10, 3, 5, 9, 4, 6, 8), 9) if len(nums) == 10 else
            check((7, 2, 4, 10, 3, 5, 9, 4, 6, 8), 10) and
            check((3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8), 11))


def _valid(kind, text):
    value = digits(text)
    if len(set(value)) < 2:
        return False
    if kind == 'INN':
        return _inn(value)
    if kind == 'SNILS':
        check = sum(int(n) * weight for n, weight in zip(value, range(9, 0, -1))) % 101
        return int(value[-2:]) == check % 100
    if kind == 'CARD':
        if value[0] not in '23456':
            return False
        total = sum(divmod(int(n) * (1 + i % 2), 10)[0] + divmod(int(n) * (1 + i % 2), 10)[1]
                    for i, n in enumerate(reversed(value)))
        return total % 10 == 0
    if kind == 'ACC':
        # The bank code needed for its checksum is not part of an account number.
        return value.startswith(('301', '302', '303', '401', '402', '403', '404', '405', '406', '407', '408', '409', '42', '45', '47'))
    if kind == 'PHONE':
        return value[1] in '3489'
    return True


@lru_cache(maxsize=1)
def _local_ner():
    try:
        from navec import Navec
        from slovnet import NER

        emb = Navec.load(ASSETS / 'navec_news_v1_1B_250K_300d_100q.tar')
        ner = NER.load(ASSETS / 'slovnet_ner_news_v1.tar')
        ner.navec(emb)
        return ner
    except Exception as error:
        raise PiiPreparationError('Локальный распознаватель ФИО и организаций недоступен. Восстановите ресурсы приложения 1С.') from error


def _recognize(text):
    with _NER_LOCK:
        ner = _local_ner()
        try:
            return [(span.start, span.stop, span.type) for span in ner(text).spans]
        except Exception as error:
            raise PiiPreparationError('Не удалось локально распознать текст. Проверьте ресурсы приложения.') from error


class TextDetector:
    def __init__(self, ner=_recognize):
        self.ner = ner

    def find(self, text, key=None):
        if not text:
            return []
        if key:
            for kind, pattern in _KEYS.items():
                if pattern.fullmatch(key.strip()):
                    value = text.strip()
                    shape = r'[0-9]{2}[ -]?[0-9]{2}[ -]?[0-9]{6}' if kind == 'PASSPORT' else FORMATS.get(kind)
                    if value and (shape is None or re.fullmatch(shape, value)):
                        start = len(text) - len(text.lstrip())
                        return [Finding(start, start + len(value), kind)]
        found = [Finding(m.start(), m.end(), 'LITERAL') for m in TAGS.finditer(text)]
        found += [Finding(m.start(1), m.end(1), kind) for kind, pattern in _FIELDS.items() for m in pattern.finditer(text)]
        found += [Finding(m.start(), m.end(), kind) for kind, pattern in _NUMERIC.items()
                  for m in pattern.finditer(text) if _valid(kind, m[0])]
        found += [Finding(m.start(), m.end(), kind) for kind, pattern in (('PER', _PERSON), ('ORG', _ORG))
                  for m in pattern.finditer(text)]
        # Exclude existing literal tag syntax from NER without moving offsets.
        source = _TECHNICAL.sub(lambda m: ' ' * len(m[0]), TAGS.sub(lambda m: ' ' * len(m[0]), text))
        if re.search(r'[А-ЯЁа-яё]', source):
            for start, end, kind in self.ner(source):
                if kind not in {'PER', 'ORG'} or not 0 <= start < end <= len(text):
                    continue
                value = source[start:end]
                trimmed_start = start + len(value) - len(value.lstrip())
                trimmed_end = start + len(value.rstrip(' \t\r\n.,;:!?'))
                if trimmed_start < trimmed_end:
                    found.append(Finding(trimmed_start, trimmed_end, kind))
        merged = []
        for item in sorted(found, key=lambda m: (m.start, -m.end)):
            if merged and item.start < merged[-1].end:
                prior = merged[-1]
                merged[-1] = Finding(prior.start, max(prior.end, item.end), prior.kind)
            else:
                merged.append(item)
        return merged

    @staticmethod
    def is_label(value):
        return isinstance(value, str) and any(pattern.fullmatch(value.strip()) for pattern in _KEYS.values())
