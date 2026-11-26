from pathlib import Path

from ..dom_product import DOMProductCollector


class JDPlatform(DOMProductCollector):
    package_path = Path(__file__).parent
