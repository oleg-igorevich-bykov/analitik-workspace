import base64
from io import BytesIO
from pathlib import Path
import re
import tempfile
import unittest
from zipfile import ZipFile

from docx import Document
from openpyxl import load_workbook
from PIL import Image

from server.catalog import authenticated_command
from server.exports import TOOLS
from server.workplace import Workplace, checked_query, rlm_start_args


class Exports(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.app = Workplace(self.path / "test.sqlite")
        self.app.context = {"repo": "team/erp"}
        self.app.scope = "test"
        self.thread = "turn"
        self.table = {"headers": ["Состояние", "Количество"], "rows": [["Создан", 7], ["Проведён", 5], ["=1+1", 1]]}

    def export(self, tool, payload):
        return self.app.export(self.thread, tool, payload).display["artifact"]

    def data(self, result):
        return self.app.artifact(self.thread, result["artifact_id"])["data"]

    def test_flowchart_reports_all_overlong_labels_then_writes_png(self):
        function = next(tool["function"] for tool in TOOLS if tool["function"]["name"] == "create_flowchart")
        properties = function["parameters"]["properties"]
        self.assertEqual(properties["nodes"]["items"]["properties"]["label"].get("maxLength"), 62)
        self.assertEqual(properties["edges"]["items"]["properties"]["label"].get("maxLength"), 40)
        payload = {"title": "Пример проверки заявки",
                   "nodes": [{"id": "start", "kind": "start", "label": "н" * 78},
                             {"id": "q1", "kind": "decision", "label": "Заявка подтверждена?"},
                             {"id": "end", "kind": "end", "label": "Завершение обработки"}],
                   "edges": [{"source": "start", "target": "q1", "label": "п" * 45},
                             {"source": "q1", "target": "end", "label": "да"},
                             {"source": "q1", "target": "start", "label": "нет"},
                             {"source": "q1", "target": "end", "label": "п" * 78}]}
        with self.assertRaises(ValueError) as first:
            self.export("create_flowchart", payload)
        for field, limit in (("nodes[0].label", 62), ("edges[0].label", 40), ("edges[3].label", 40)):
            self.assertRegex(str(first.exception), rf"{re.escape(field)}[^\n]+до {limit}")
        payload["nodes"][0]["label"] = "Входные данные"
        payload["edges"][3]["label"] = "п" * 40
        payload["edges"][0]["label"] = "ввввввввввввввввввввввввввввввввввввввввв"
        with self.assertRaisesRegex(ValueError, r"edges\[0\]\.label.*до 40"):
            self.export("create_flowchart", payload)
        payload["edges"][0]["label"] = "вход: учебные данные"
        image = self.export("create_flowchart", payload)
        with Image.open(BytesIO(self.data(image))) as output:
            self.assertEqual(output.format, "PNG")

    def test_word_places_table_and_flowchart_inside_the_file(self):
        chart = self.export("create_flowchart", {"title": "Проведение документа",
            "nodes": [{"id": "start", "label": "Начало", "kind": "start"},
                      {"id": "check", "label": "Данные полные?", "kind": "decision"},
                      {"id": "end", "label": "Готово", "kind": "end"}],
            "edges": [{"source": "start", "target": "check"}, {"source": "check", "target": "end", "label":"Да"},
                      {"source": "check", "target": "start", "label":"Нет"}]})
        with Image.open(BytesIO(self.data(chart))) as image:
            self.assertEqual(image.format, "PNG")
            self.assertGreater(image.height, 500)
        report = self.export("create_word", {"title": "Проверка проведения", "blocks": [
            {"kind":"heading", "text":"Результат проверки"},
            {"kind":"table", "table": self.table},
            {"kind":"image", "artifact_id":chart["artifact_id"], "text":"Схема проведения"},
        ]})
        document = Document(BytesIO(self.data(report)))
        self.assertEqual(document.tables[0].cell(1, 1).text, "7")
        self.assertEqual(len(document.inline_shapes), 1)
        self.assertIn("Схема проведения", [paragraph.text for paragraph in document.paragraphs])
        with self.assertRaisesRegex(ValueError, "Файл не найден"):
            self.app.artifact("separate-chat", report["artifact_id"])

    def test_excel_has_native_chart_and_preserves_raw_text(self):
        workbook = self.export("create_excel", {"title": "Проверка", "sheets": [{"name": "Данные", **self.table,
            "charts": [{"title":"По статусам", "kind":"bar", "category_column":1, "series_columns":[2]}]}]})
        data = self.data(workbook)
        sheet = load_workbook(BytesIO(data))["Данные"]
        self.assertEqual(sheet["C6"].value, 7)
        self.assertEqual(sheet["B8"].data_type, "s")
        self.assertEqual(sheet["B8"].value, "=1+1")
        with ZipFile(BytesIO(data)) as archive:
            self.assertIn("xl/charts/chart1.xml", archive.namelist())
            self.assertIn(b"$C$6:$C$8", archive.read("xl/charts/chart1.xml"))
        upload = self.app.attach(self.thread, "Данные.xlsx", base64.b64encode(data).decode())
        name, extracted = self.app.attachments(self.thread, [upload["id"]])[0]
        self.assertEqual(name, "Данные.xlsx")
        self.assertIn('"Создан", 7', extracted)
        with self.assertRaises(ValueError):
            self.app.attachments("separate-chat", [upload["id"]])

    def test_command_hides_1c_password(self):
        original = ["C:\\1C Apps\\1cv8.exe", "ENTERPRISE", "/F", "C:\\Test Base", "/C", "start"]
        self.assertEqual(authenticated_command(original, "", "", self.path), ([*original, "/WA+"], None))
        argv, tmp = authenticated_command(original, "Тест", 'example"secret', self.path)
        self.assertNotIn("secret", argv)
        self.assertIn('/@"', argv)
        self.assertIn('/N "Тест" /P "example""secret"', tmp.read_text(encoding="mbcs"))
        with self.assertRaises(ValueError):
            authenticated_command(original, "", "secret", self.path)

    def test_webp_becomes_an_image_input(self):
        raw = BytesIO()
        Image.new("RGB", (100, 60), "#ff0000").save(raw, "WEBP")
        attachment = self.app.attach(self.thread, "i (5).webp", base64.b64encode(raw.getvalue()).decode())
        name, url = self.app.attachments(self.thread, [attachment["id"]])[0]
        self.assertEqual(name, "i (5).webp")
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))
        with Image.open(BytesIO(base64.b64decode(url.split(",", 1)[1]))) as image:
            self.assertEqual(image.size, (100, 60))

    def test_latest_rlm_schema_and_1c_query_parameters(self):
        inputs = {"project":"main", "domains":'["документ","код"]', "effort":"auto", "max_execute_calls":25}
        allowed = dict.fromkeys(["domains", "effort", "max_execute_calls"])
        payload = rlm_start_args(inputs, "team-erp-main", "Заявка 316985", allowed)
        self.assertEqual(payload["project"], "team-erp-main")
        self.assertEqual(payload["domains"], ["документ","код"])
        self.assertEqual(payload["max_execute_calls"], 600)
        self.assertEqual(rlm_start_args({}, "main", "Заявка", allowed, tool_limit=80)["max_execute_calls"], 80)
        self.assertNotIn("domains", rlm_start_args(inputs, "main", "Заявка", {}))
        query = 'ВЫБРАТЬ Контрагент, "&Литерал" КАК Текст // &Комментарий\nГДЕ Имя ПОДОБНО &Маска'
        with self.assertRaisesRegex(ValueError, r"параметров: Маска\.$"):
            checked_query({"query":query})
        self.assertEqual(checked_query({"query":query,"params":{"Маска":"%Газосбыт%"}})["params"]["Маска"], "%Газосбыт%")


if __name__ == "__main__":
    unittest.main()
