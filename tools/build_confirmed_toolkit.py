"""Rebuild both desktop EPFs from pinned upstream binaries and the local BSL changes."""
import argparse
import hashlib
from pathlib import Path
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = {
    "MCP_Toolkit.epf": "03fd32f3d5bd556c98f30ee789f69ebdfbce8327205eb060af94d6752cd2ca18",
    "MCP_Toolkit_x86.epf": "cc381855b86107fb1b39c602df56099b39d6427ac6b984063d1d3b802096d8a5",
}
POLL = '\t\tПутьЗапроса = СформироватьПутьЗапроса(СтруктураURL.Путь + "/1c/poll", ПараметрыЗапроса);'
HANDLER = "Процедура ОбработатьКоманду(Команда)\n"
DISPATCH = """    Если (Команда.tool = "preview_change" Или Команда.tool = "apply_change" Или Команда.tool = "inspect_change")
        И АналитикЛокальныйКанал(АдресСервера) Тогда
        Попытка
            ОтветИзменения = АналитикВыполнитьИзменение(Команда.tool, Команда.params);
        Исключение
            ОтветИзменения = Новый Структура("success,error", Ложь, ОписаниеОшибки());
        КонецПопытки;
        ОтправитьРезультатНаСервер(АдресСервера, Команда.id, ОтветИзменения);
        Возврат;
    КонецЕсли;
"""


def designer(exe, database, work, *args):
    log = work / "designer.log"
    result = subprocess.run([exe, "DESIGNER", "/F", database, "/DisableStartupDialogs",
                             "/DisableStartupMessages", *args, "/Out", log],
                            creationflags=subprocess.CREATE_NO_WINDOW, timeout=200)
    if result.returncode:
        raise RuntimeError(log.read_text(encoding="utf-8-sig", errors="replace"))


def extend(file, addition, edits=()):
    content = file.read_text(encoding="utf-8-sig")
    for anchor, replacement in edits:
        if content.count(anchor) != 1:
            raise ValueError(f"Unexpected upstream module layout in {file.name}")
        content = content.replace(anchor, replacement)
    source = (ROOT / "toolkit/src" / addition).read_text(encoding="utf-8-sig")
    file.write_text(content + "\n" + source + "\n", encoding="utf-8-sig")


def build(exe, database, upstream):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for filename, expected in UPSTREAM.items():
            original = upstream / filename
            if hashlib.sha256(original.read_bytes()).hexdigest() != expected:
                raise ValueError(f"Expected upstream Toolkit 1.10.0 in {original}")
            source = work / original.stem
            source.mkdir()
            manifest = source / "MCPToolkit.xml"
            designer(exe, database, work, "/DumpExternalDataProcessorOrReportToFiles", manifest, original)
            module = source / "MCPToolkit"
            extend(module / "Ext/ObjectModule.bsl", "confirmed_changes.bsl")
            poll = ('\t\tЕсли АналитикЛокальныйКанал(Адрес) Тогда\n'
                    '\t\t\tПараметрыЗапроса.Вставить("write_v1", 1);\n\t\tКонецЕсли;\n')
            extend(module / "Forms/Форма/Ext/Form/Module.bsl", "proxy_changes.bsl",
                   [(POLL, poll + POLL), (HANDLER, HANDLER + DISPATCH)])
            designer(exe, database, work, "/LoadExternalDataProcessorOrReportFromFiles", manifest, work / filename)
        for filename in UPSTREAM:
            (ROOT / "toolkit" / filename).write_bytes((work / filename).read_bytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("designer", type=Path)
    parser.add_argument("empty_database", type=Path)
    parser.add_argument("upstream_binaries", type=Path)
    args = parser.parse_args()
    build(args.designer.resolve(), args.empty_database.resolve(), args.upstream_binaries.resolve())
