"""第二轮第 12 项：README 与文档索引是现状说明，链接有效。编号对应 docs/p1-fixes-acceptance.md。"""
import contextlib
import io
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r'!?\[[^\]\n]*\]\((<[^>\n]+>|[^\s)]+)\)')
DOCS = ('README.md', 'docs/README.md', 'docs/history/README-v4-log.md')


@pytest.mark.parametrize('name', DOCS)
def test_local_links_resolve(name):
    # T12.1
    document = ROOT / name
    for match in LINK.finditer(document.read_text(encoding='utf-8')):
        target = urlsplit(match.group(1).strip('<>'))
        if target.scheme or not target.path:
            continue
        path = (document.parent / unquote(target.path)).resolve()
        assert path.is_relative_to(ROOT) and path.exists(), f'{name}: {match.group(1)}'


def test_every_doc_is_indexed():
    # T12.2
    index = (ROOT / 'docs/README.md').read_text(encoding='utf-8')
    for path in sorted((ROOT / 'docs').glob('*.md')):
        if path.name != 'README.md':
            assert f']({path.name})' in index, path.name


def test_readme_has_no_outdated_statements():
    # T12.3
    readme = (ROOT / 'README.md').read_text(encoding='utf-8')
    for phrase in ('为主路径，CDP', 'CDP 自动采集作为备用', '默认 0，即不出图', '优先选择与种子品类不同'):
        assert phrase not in readme
    assert '纯随机' in readme and '不写时 3 张' in readme


def test_readme_cli_commands_exist():
    # T12.4
    from visual_style_agent.cli import main
    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SystemExit):
        main(['--help'])
    choices = set(re.search(r'\{([^}]+)\}', out.getvalue())[1].split(','))
    readme = (ROOT / 'README.md').read_text(encoding='utf-8')
    used = set(re.findall(r'\./agent(?: --data-dir \S+)? ([a-z][a-z-]+)', readme))
    assert used and used <= choices, used - choices
