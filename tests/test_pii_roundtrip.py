import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from server.pii_payload import PiiPayload
from server.pii_text import TextDetector
from server.pii_vault import Vault
from server.workplace import Workplace


class RoundtripTests(unittest.TestCase):
    def test_nested_fields_and_origin_limited_restoration(self):
        pii = PiiPayload(Vault(), TextDetector(lambda _: []))
        tags = set()
        sample = {'ООО «Северный маяк»': {'ИНН': '0123456789', 'raw': '[INN_1]'}}
        masked = pii.data(sample, tags)
        self.assertEqual(masked['[ORG_1]']['ИНН'], '[INN_1]')
        self.assertEqual(pii.restore_data(masked, tags), sample)
        with self.assertRaisesRegex(ValueError, 'неизвестный тег'):
            pii.restore_data({'params': {'supplier': '[ORG_1]'}}, set())

    def test_split_sse_tag_restores_once(self):
        pii = PiiPayload(Vault(), TextDetector(lambda _: []))
        known = pii.vault.text('ООО «Северный маяк»', pii.detector)
        output = []
        stream = pii.reply_stream({known}, output.append)
        for line in ('Сводка [O', 'RG_', '1] и [ORG_', '2]'):
            stream.write(line)
        stream.flush()
        self.assertEqual(''.join(output), 'Сводка ООО «Северный маяк» и [ORG_2]')

    def test_labelled_office_and_csv_cells_are_tokenized_before_preview(self):
        pii = PiiPayload(Vault(), TextDetector(lambda _: []))
        tags = set()
        self.assertEqual(pii.document('["ИНН", "Дата"]\n["0123456789", "2026-12-12"]', tags),
                         '["ИНН", "Дата"]\n["[INN_1]", "2026-12-12"]')
        self.assertIn('[INN_1];2026-12-12', pii.document('ИНН;Дата\n0123456789;2026-12-12', tags, 'test.csv'))

    def test_toolkit_parameters_restore_quoted_strings_and_block_inline_tags(self):
        organization = 'ООО "Северный маяк"'
        with tempfile.TemporaryDirectory() as directory:
            app = Workplace(Path(directory) / 'history.sqlite')
            app.scope = 'tester'
            app.context = {'repo': 'fixture/a', 'base': 'Копия'}
            app.pii_detector = TextDetector(lambda _: [])
            toolkit = MagicMock()
            toolkit.__enter__.return_value = toolkit
            toolkit.tools.return_value = [{'name': 'execute_query', 'description': 'Fixture query',
                                           'inputSchema': {'type': 'object', 'properties': {'query': {'type': 'string'},
                                           'params': {'type': 'object', 'additionalProperties': {'type': 'string'}}}}}]
            toolkit.call.return_value = {'data': [{'Организация': organization}]}
            phases = iter([
                {'query': 'SELECT [ORG_1]', 'params': {}},
                {'query': 'SELECT &Name, &Inn', 'params': {'Name': '[ORG_1]', 'Inn': '[INN_1]'}},
                None,
            ])

            def completion(_, messages, _tools, _cancelled, delta, _attempt):
                self.assertNotIn(organization, str(messages))
                args = next(phases)
                if args is None:
                    delta('Ответ [ORG_1]')
                    return {'role': 'assistant', 'content': 'Ответ [ORG_1]'}
                return {'role': 'assistant', 'content': None, 'tool_calls': [
                    {'id': 'inline' if not args['params'] else 'binding', 'type': 'function',
                     'function': {'name': 'execute_query', 'arguments': json.dumps(args)}}]}

            with patch.object(app, 'toolkit_connection', return_value=toolkit), patch('server.agent.completion', side_effect=completion):
                result = app.answer({'thread': 'thread', 'question': f'{organization}, ИНН 0123456789',
                                     'profile': {'model': 'fixture'}}, lambda *_: None, threading.Event())
            self.assertEqual(result, 'done')
            toolkit.call.assert_called_once_with('execute_query', {'query': 'SELECT &Name, &Inn',
                                                                   'params': {'Name': organization, 'Inn': '0123456789'}})
            self.assertIn('Ответ ' + organization, str(app.thread('thread')['messages']))
