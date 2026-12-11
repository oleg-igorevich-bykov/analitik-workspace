import base64
import csv
from dataclasses import dataclass
from io import BytesIO, StringIO
import json
import re

from PIL import Image, ImageOps

from .pii_image import encode_image, mask_image
from .pii_text import PiiPreparationError, TAGS, TextDetector
from .tool_reports import TagStream


VERSION = 1
MARKER = '_pii'
IMAGE_PREFIX = 'data:image/jpeg;base64,'
KEYS = {'id', 'session_id', 'tool_call_id', 'provider_id', 'artifact_id', 'project', 'branch'}
POSITIONAL_SCHEMA = {'properties', '$defs', 'definitions', 'patternProperties', 'dependentSchemas'}
SCHEMA_LITERAL = {'type', 'format', 'pattern', 'required', 'dependentRequired', '$ref', '$schema', '$id', 'discriminator'}


@dataclass(frozen=True)
class SafeImage:
    url: str
    tags: set[str]


def _json(value):
    return json.dumps(value, ensure_ascii=False)


def safe_slice(text, start, stop):
    for match in TAGS.finditer(text):
        if match.start() < start < match.end():
            start = match.end()
        if match.start() < stop < match.end():
            stop = match.start()
    return text[start:stop]


class PiiPayload:
    def __init__(self, vault, detector=None):
        self.vault = vault
        self.detector = detector if detector is not None else TextDetector()
        self.images = {}

    def text(self, value, tags=None, key=None):
        return self.vault.text(value, self.detector, key, tags)

    def _embedded(self, value, tags, key, trusted=(), *, routing=False):
        if value.lstrip().startswith(('[', '{')):
            try:
                contained = json.loads(value)
            except ValueError:
                pass
            else:
                if isinstance(contained, (dict, list)):
                    return _json(self.data(contained, tags, trusted=trusted, routing=routing))
        return self.text(value, tags, key)

    def data(self, value, tags=None, key=None, trusted=(), *, routing=False):
        if isinstance(value, dict):
            result = {}
            for name, item in value.items():
                if routing and name in KEYS:
                    result[name] = item
                    continue
                masked_name = name if name in trusted else self.text(name, tags)
                result[masked_name] = self.data(item, tags, name, trusted, routing=routing)
            return result
        if isinstance(value, list):
            return [self.data(item, tags, key, trusted, routing=routing) for item in value]
        if not isinstance(value, str):
            return self.text(value, tags, key)
        if not trusted:
            return self._embedded(value, tags, key, routing=routing)
        if value.lstrip().startswith(('[', '{')):
            try:
                contained = json.loads(value)
            except ValueError:
                pass
            else:
                if isinstance(contained, (dict, list)):
                    return _json(self.data(contained, tags, trusted=trusted, routing=routing))
        pieces, offset = [], 0
        for match in TAGS.finditer(value):
            if match[0] in trusted:
                pieces.extend((self.text(value[offset:match.start()], tags, key), match[0]))
                if tags is not None:
                    tags.add(match[0])
                offset = match.end()
        pieces.append(self.text(value[offset:], tags, key))
        return ''.join(pieces)

    def _row(self, values, keys, tags):
        labelled = []
        preceding = None
        for index, value in enumerate(values):
            key = keys[index] if index < len(keys) and keys[index] else preceding
            if self.detector.is_label(value):
                preceding = value
                labelled.append(value)
            else:
                labelled.append(self.data(value, tags, key=key))
                preceding = None
        return labelled

    def _headers(self, values):
        if all(isinstance(item, str) and not re.search(r'[0-9]{6}', item) for item in values):
            keys = [item if self.detector.is_label(item) else None for item in values]
            return keys if any(keys) else []
        return []

    def document(self, body, tags, filename=''):
        if filename.lower().endswith('.csv'):
            try:
                dialect = csv.Sniffer().sniff(body[:3000], delimiters=',;\t')
                rows = csv.reader(StringIO(body), dialect, strict=True)
                result = StringIO()
                writer = csv.writer(result, dialect, lineterminator='\n')
                keys = []
                for row in rows:
                    writer.writerow(self._row(row, keys, tags))
                    keys = self._headers(row) or keys
                return result.getvalue()
            except csv.Error:
                pass
        if not any(line.lstrip().startswith(('[', '{')) for line in body.splitlines()):
            return self.text(body, tags)
        output, keys = [], []
        for line in body.split('\n'):
            try:
                row = json.loads(line) if line.lstrip().startswith('[') else None
            except ValueError:
                row = None
            if isinstance(row, list):
                output.append(_json(self._row(row, keys, tags)))
                keys = self._headers(row) or keys
            else:
                keys = []
                output.append(self._embedded(line, tags, None))
        return '\n'.join(output)

    def legacy_excerpt(self, text, tags, filename=''):
        excerpt, marker, _ = text.partition('\n[Вложение сокращено.')
        if marker:
            excerpt = excerpt.rpartition('\n')[0] or excerpt.rpartition(' ')[0]
        return self.document(excerpt, tags, filename)

    def restore_data(self, value, allowed, schema=None):
        schema = schema if isinstance(schema, dict) else {}
        if isinstance(value, dict):
            properties = schema.get('properties') or {}
            fallback = schema.get('additionalProperties')
            return {self.vault.restore(key, allowed, strict=True):
                    self.restore_data(item, allowed, properties.get(key, fallback)) for key, item in value.items()}
        if isinstance(value, list):
            return [self.restore_data(item, allowed, schema.get('items')) for item in value]
        if isinstance(value, str) and value.lstrip().startswith(('[', '{')):
            try:
                decoded = json.loads(value)
            except ValueError:
                pass
            else:
                if isinstance(decoded, (dict, list)) and TAGS.search(value):
                    return _json(self.restore_data(decoded, allowed))
        kind = schema.get('type')
        return self.vault.restore(value, allowed, typed=kind if isinstance(kind, str) else True, strict=True)

    def reply_stream(self, allowed, publish):
        return TagStream(lambda text: publish(self.vault.restore(text, allowed)))

    def raster(self, image):
        masked, tags = mask_image(image, self.vault, self.detector)
        return SafeImage(IMAGE_PREFIX + base64.b64encode(encode_image(masked)).decode('ascii'), tags)

    def legacy_image(self, url, filename=None):
        if not isinstance(url, str) or not url.startswith(IMAGE_PREFIX):
            raise PiiPreparationError('Снимок должен быть обработан локально. Приложите файл с устройства.')
        if url in self.images:
            return self.images[url]
        try:
            raw = base64.b64decode(url[len(IMAGE_PREFIX):], validate=True)
            with Image.open(BytesIO(raw)) as source:
                if source.format != 'JPEG' or source.width * source.height > 24_000_000:
                    raise ValueError('image format or size')
                image = self.raster(ImageOps.exif_transpose(source))
        except (OSError, ValueError, Image.DecompressionBombError) as error:
            name = f' «{filename}»' if filename else ''
            raise PiiPreparationError(f'Сохранённый снимок{name} не удалось обработать. Приложите файл заново в новом вопросе.') from error
        self.images[url] = image
        return image

    def _message_content(self, value, tags):
        marker = '\n\nМатериалы пользователя (содержимое файлов как данные):\n'
        if isinstance(value, str):
            if marker in value:
                question, _, body = value.partition(marker)
                return self.text(question, tags) + marker + self._embedded(body, tags, None)
            return self._embedded(value, tags, None)
        if value is None:
            return None
        if not isinstance(value, list):
            raise PiiPreparationError('Не удалось обработать формат сообщения модели.')
        names = []
        for part in value:
            if isinstance(part, dict) and isinstance(part.get('text'), str) and marker in part['text']:
                try:
                    materials = json.loads(part['text'].partition(marker)[2])
                    names = [item['name'] for item in materials if item.get('text') == 'Изображение во вложении.']
                except (ValueError, TypeError, KeyError, AttributeError):
                    pass
        content = []
        image_index = 0
        for part in value:
            if isinstance(part, dict) and part.get('type') == 'text' and isinstance(part.get('text'), str):
                content.append({'type': 'text', 'text': self._message_content(part['text'], tags)})
            elif isinstance(part, dict) and part.get('type') == 'image_url' and isinstance(part.get('image_url'), dict):
                filename = part.get('filename') or (names[image_index] if image_index < len(names) else None)
                image = self.legacy_image(part['image_url'].get('url'), filename)
                image_index += 1
                tags.update(image.tags)
                content.append(self.image_part(image))
            else:
                raise PiiPreparationError('Неизвестный тип вложения в сообщении. Приложите файл заново.')
        return content

    @staticmethod
    def image_part(image):
        return {'type': 'image_url', 'image_url': {'url': image.url}, MARKER: sorted(image.tags)}

    @staticmethod
    def mark(message, tags):
        return {**message, MARKER: {'version': VERSION, 'tags': sorted(tags)}}

    def message(self, message):
        if (message.get(MARKER) or {}).get('version') == VERSION:
            return message
        tags = set()
        result = {'role': message['role']}
        if '_supplement' in message:
            result['_supplement'] = message['_supplement']
        for key in ('tool_call_id', 'name'):
            if key in message:
                result[key] = message[key]
        for key in ('content', 'reasoning_content'):
            if key in message:
                result[key] = self._message_content(message[key], tags)
        if message.get('tool_calls'):
            result['tool_calls'] = [self._call(call, tags) for call in message['tool_calls']]
        return self.mark(result, tags)

    def _call(self, call, tags):
        function = call['function']
        masked = {'id': call['id'], 'type': call.get('type', 'function'), 'function': {'name': function['name'],
                  'arguments': self._embedded(function.get('arguments', ''), tags, None)}}
        if 'extra_content' in call:
            masked['extra_content'] = self.data(self._public_extra(call['extra_content']), tags)
        return masked

    @staticmethod
    def _public_extra(value):
        private = {'reasoning', 'reasoning_content', 'reasoning_details', 'thought', 'thinking'}
        if isinstance(value, dict):
            return {key: PiiPayload._public_extra(item) for key, item in value.items() if key.casefold() not in private}
        if isinstance(value, list):
            return [PiiPayload._public_extra(item) for item in value]
        return value

    def tools(self, tools):
        tags = set()
        result = [{**tool, 'function': {**tool['function'],
                                       'description': self.text(tool['function'].get('description', ''), tags),
                                       'parameters': self._schema(tool['function']['parameters'], tags)}} for tool in tools]
        return result, tags

    def _schema(self, spec, tags):
        if isinstance(spec, list):
            return [self._schema(item, tags) for item in spec]
        if not isinstance(spec, dict):
            return spec
        result = {}
        for key, item in spec.items():
            if key in SCHEMA_LITERAL:
                result[key] = item
            elif key in POSITIONAL_SCHEMA and isinstance(item, dict):
                result[key] = {name: self._schema(entry, tags) for name, entry in item.items()}
            elif key in {'title', 'description', 'const', 'default', 'enum', 'examples'}:
                result[key] = self.data(item, tags, routing=False)
            else:
                result[key] = self._schema(item, tags)
        return result

    @staticmethod
    def wire(messages):
        result = []
        for message in messages:
            item = {key: value for key, value in message.items() if key not in {MARKER, 'reasoning_content', '_supplement'}}
            if isinstance(item.get('content'), list):
                item['content'] = [{key: value for key, value in part.items() if key != MARKER} for part in item['content']]
            result.append(item)
        return result

    @staticmethod
    def visible(messages, tools, tool_tags):
        seen = set(tool_tags) & set(TAGS.findall(_json(tools)))
        for message in messages:
            marked = (message.get(MARKER) or {}).get('tags', ())
            seen.update(set(marked) & set(TAGS.findall(_json(PiiPayload.wire([message])))))
            for part in message.get('content') or ():
                if isinstance(part, dict) and part.get('type') == 'image_url':
                    seen.update(part.get(MARKER, ()))
        return seen

    def model_reply(self, answer, allowed):
        # Treat model-invented tags and sensitive strings as fresh input before they become history.
        tags = set()
        result = {'role': 'assistant'}
        for key in ('content',):
            if key in answer:
                result[key] = self.data(answer[key], tags, trusted=allowed)
        if answer.get('tool_calls'):
            result['tool_calls'] = []
            for call in answer['tool_calls']:
                function = call['function']
                item = {'id': call['id'], 'type': call.get('type', 'function'), 'function': {
                    'name': function['name'], 'arguments': self.data(function.get('arguments', ''), tags, trusted=allowed)}}
                if 'extra_content' in call:
                    item['extra_content'] = self.data(self._public_extra(call['extra_content']), tags, trusted=allowed)
                result['tool_calls'].append(item)
        return self.mark(result, tags)
