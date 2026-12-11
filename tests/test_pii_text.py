import unittest

from server.pii_text import ASSETS, TextDetector


class TextTests(unittest.TestCase):
    def setUp(self):
        self.detector = TextDetector(lambda text: [])

    def test_formats_and_labelled_typo(self):
        examples = {
            'PER': 'Иванов И. И.', 'ORG': 'ООО «Северный маяк»',
            'SNILS': '112-233-445 95', 'PASSPORT': '45 08 123456',
            'CARD': '4111 1111 1111 1111', 'ACC': '40702810900000000001',
            'PHONE': '+7 (912) 345-67-89',
        }
        for kind, value in examples.items():
            with self.subTest(kind=kind):
                self.assertEqual([(m.kind, value[m.start:m.end]) for m in self.detector.find(value)], [(kind, value)])
        self.assertEqual(self.detector.find('ИНН 7707083894')[0].kind, 'INN')
        self.assertEqual(self.detector.find('7707083894'), [])

    def test_ordinary_values_are_preserved(self):
        self.assertEqual(self.detector.find('Дата 12.12.2026, заявка 1234567890, сумма 12345,80, Справочник.Контрагенты'), [])

    def test_overlapping_ner_and_organisation_rule_cover_the_union(self):
        text = 'ООО «Синий маяк» (филиал)'
        detector = TextDetector(lambda _: [(5, len(text), 'ORG')])
        self.assertEqual([(m.start, m.end, m.kind) for m in detector.find(text)], [(0, len(text), 'ORG')])

    @unittest.skipUnless((ASSETS / 'slovnet_ner_news_v1.tar').is_file(), 'Подготовьте локальные ресурсы')
    def test_local_model_recognizes_full_name_and_company(self):
        text = 'Александр Сергеевич Пушкин посетил офис компании Газпром.'
        entities = [(item.kind, text[item.start:item.end]) for item in TextDetector().find(text)]
        self.assertIn(('PER', 'Александр Сергеевич Пушкин'), entities)
        self.assertIn(('ORG', 'Газпром'), entities)
