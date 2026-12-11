from io import BytesIO
import unittest

from PIL import Image, ImageDraw, ImageFont

from server.pii_image import Word, mask_image, encode_image, ocr_lines
from server.pii_text import ASSETS, PiiPreparationError, TextDetector
from server.pii_vault import Vault


class ImageTests(unittest.TestCase):
    def test_changes_recognized_and_uncertain_cells_only(self):
        image = Image.new('RGB', (450, 100), 'white')
        words = [Word('ИНН', (8, 20, 40, 42), 95), Word('7707083894', (65, 20, 225, 42), 98),
                 Word('неуверенно', (255, 24, 330, 43), 22), Word('Всего', (360, 20, 410, 42), 95)]
        draw = ImageDraw.Draw(image)
        for word in words:
            draw.rectangle(word.box, 'black')
        vault = Vault()
        detector = TextDetector(lambda _: [])
        expected = vault.text('ИНН 7707083894', detector).split()[-1]
        result, tags = mask_image(image, vault, detector, lambda _: [words])
        self.assertEqual(tags, {expected})
        for index in (0, 3):
            self.assertEqual(result.crop(words[index].box).tobytes(), image.crop(words[index].box).tobytes())
        for index in (1, 2):
            self.assertNotEqual(result.crop(words[index].box).tobytes(), image.crop(words[index].box).tobytes())

    def test_empty_or_unreliable_coordinates_stop_processing(self):
        image = Image.new('RGB', (100, 100))
        for lines in ([], [[Word('7707083893', (0, 0, 0, 10), 99)]]):
            with self.subTest(lines=lines), self.assertRaises(PiiPreparationError):
                mask_image(image, Vault(), TextDetector(lambda _: []), lambda _: lines)

    def test_output_removes_metadata_and_scales(self):
        image = Image.new('RGB', (3800, 200))
        image.info['comment'] = b'private fixture'
        with Image.open(BytesIO(encode_image(image))) as rendered:
            self.assertEqual(rendered.size, (1900, 100))
            self.assertNotIn('comment', rendered.info)

    @unittest.skipUnless((ASSETS / 'tessdata' / 'eng.traineddata').is_file(), 'Подготовьте локальные ресурсы')
    def test_real_ocr_recognizes_and_masks_png_jpeg_and_webp(self):
        detector = TextDetector(lambda _: [])
        for format in ('PNG', 'JPEG', 'WEBP'):
            with self.subTest(format=format):
                image = Image.new('RGB', (900, 170), 'white')
                draw = ImageDraw.Draw(image)
                font = ImageFont.load_default(size=56)
                draw.text((20, 24), 'INN 7707083893', fill='black', font=font)
                draw.text((20, 96), 'CHECK 2026', fill='black', font=font)
                data = BytesIO()
                image.save(data, format=format)
                with Image.open(data) as fixture:
                    result, tags = mask_image(fixture, Vault(), detector)
                self.assertEqual(tags, {'[INN_1]'})
                words = ' '.join(word.text for line in ocr_lines(result) for word in line)
                self.assertNotIn('7707083893', words)
                self.assertIn('CHECK', words)
                self.assertIn('INN_1', words.replace(' ', ''))
