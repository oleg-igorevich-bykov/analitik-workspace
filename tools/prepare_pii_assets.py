import argparse
import hashlib
import json
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
from urllib.request import urlopen


ASSETS = Path(__file__).resolve().parents[1] / 'resources' / 'pii'


def checksum(path):
    with path.open('rb') as content:
        return hashlib.file_digest(content, 'sha256').hexdigest()


def prepare(check_only):
    assets = json.loads((ASSETS / 'manifest.json').read_text(encoding='utf-8'))['assets']
    for asset in assets:
        destination = ASSETS / asset['path']
        if destination.is_file() and checksum(destination) == asset['sha256']:
            print(f'{asset["path"]}: SHA-256 OK')
            continue
        if check_only:
            raise SystemExit(f'{asset["path"]}: ресурс отсутствует или повреждён. Запустите python tools/prepare_pii_assets.py')
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(dir=destination.parent, delete=False) as target:
                temporary = Path(target.name)
                with urlopen(asset['url'], timeout=60) as source:
                    shutil.copyfileobj(source, target)
            if checksum(temporary) != asset['sha256']:
                raise SystemExit(f'{asset["path"]}: SHA-256 не совпадает с манифестом.')
            temporary.replace(destination)
            print(f'{asset["path"]}: SHA-256 OK')
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Подготовить локальные модели распознавания ПДн.')
    parser.add_argument('--check', action='store_true', help='Только проверить локальные файлы.')
    prepare(parser.parse_args().check)
