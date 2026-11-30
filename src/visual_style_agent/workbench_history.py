from pathlib import Path
import re

from .service import ServiceError
from .storage import file_hash


class WorkbenchHistory:
    def __init__(self, root):
        self.root = root / 'workbench-history'

    def index(self):
        from .workbench_data import read_checkpoint
        return read_checkpoint(self.root / 'index.json', self.root)

    def file(self, name):
        if not re.fullmatch(r'[0-9a-f]{64}\.(?:png|jpg|skill|zip)', name):
            raise ServiceError(404, '找不到历史素材')
        path = self.root / 'files' / name
        if path.suffix=='.zip' and not path.exists():
            path=path.with_suffix('.skill')
        if (not path.resolve().is_relative_to(self.root) or not path.is_file()
            or file_hash(path) != Path(name).stem):
            raise ServiceError(404, '历史素材已移除或与归档不符')
        return path
