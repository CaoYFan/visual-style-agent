import ast
from pathlib import Path

from visual_style_agent.platforms import registry


def test_w_b1_imports_stay_inside_platform_boundary():
    root = registry.ROOT.parent
    forwards = {'tmall.py', 'tmall_browser.py', 'tmall_discovery.py', 'tmall_variants.py', 'browser_session.py'}
    for path in root.rglob('*.py'):
        relative = path.relative_to(root)
        if relative.parts[:2] == ('platforms', 'tmall') or str(relative) in forwards:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or '', *(alias.name for alias in node.names)]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            assert not any(part.startswith('tmall') for name in names for part in name.split('.')), (relative, node.lineno)


def test_discovery_paths_and_previous_release(tmp_path):
    from visual_style_agent import tmall_discovery
    options = {'asset_directory':str(tmp_path), 'seed_url':'https://detail.tmall.com/item.htm?id=11'}
    assert registry.discovery_path('tmall', options) == tmall_discovery.discovery_path(options)
    assert registry.discovery_path('vip', options) == tmp_path/'collection-progress.json'
    for path in (registry.ROOT/'releases').glob('*/*/platform.json'):
        previous = registry.read_package(path.parent)
        assert registry.pinned(previous.stamp).sha256 == path.parent.name
