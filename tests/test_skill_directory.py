from io import BytesIO
from pathlib import Path
import zipfile

import pytest

from visual_style_agent.domain import AgentError
from visual_style_agent.skill_directory import directory_zip, local_directory, portable_files, preview
from visual_style_agent.storage import file_hash


@pytest.mark.parametrize('prefix', ['', 'brand-meigong/'])
def test_archived_directories_can_be_restored_previewed_and_transferred(tmp_path, prefix):
    archive = tmp_path / 'original.skill'
    entry = b'---\nname: ' + (prefix.rstrip('/') or 'visual-style').encode() + b'\ndescription: Test\n---\n# Skill'
    with zipfile.ZipFile(archive, 'w') as bundle:
        bundle.writestr(prefix + 'SKILL.md', entry)
        bundle.writestr(prefix + 'references/rules.md', '# 规则')
    artifact = {'archive':str(archive), 'sha256':file_hash(archive)}
    location = local_directory(artifact)
    root = Path(location['directory'])
    assert root.name == (prefix.rstrip('/') or 'visual-style')
    assert (root / 'SKILL.md').read_bytes() == entry
    assert (root / 'references/rules.md').read_text() == '# 规则'
    assert preview(archive, 'references/rules.md')['markdown'] == '# 规则'
    transferred = directory_zip(archive)
    with zipfile.ZipFile(BytesIO(transferred)) as bundle:
        assert {name:bundle.read(name) for name in bundle.namelist()} == portable_files(artifact)
    if prefix:
        assert archive.read_bytes() == transferred
    assert file_hash(archive) == artifact['sha256']
    (root / 'references/rules.md').write_text('edited')
    with pytest.raises(AgentError, match='冻结版本'):
        local_directory(artifact)
