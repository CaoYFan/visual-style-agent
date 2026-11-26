"""Collection from the frozen package's product-page snapshot rules."""
from pathlib import Path
from ..dom_product import DOMProductCollector


class ProductCollector(DOMProductCollector):
    package_path = Path(__file__).parent
