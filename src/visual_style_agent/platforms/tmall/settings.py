import json
from pathlib import Path

CONFIG = json.loads(Path(__file__).with_name("platform.json").read_bytes())
