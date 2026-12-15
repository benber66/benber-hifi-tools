"""Local JSON configuration and atomic report writes."""
import json
import tempfile
from pathlib import Path


def load_settings(path: Path) -> dict:
    try:
        obj = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return {}
    if not isinstance(obj, dict):
        raise ValueError(f'需要 JSON 对象：{path.name}')
    return obj


def save_settings(path: Path, values: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(values, stream, ensure_ascii=False, indent=2)
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
