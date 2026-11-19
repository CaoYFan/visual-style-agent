import re
from pathlib import PurePosixPath

import yaml

from .domain import AgentError


def validate_skill(files, directory_name):
    if 'SKILL.md' not in files:
        raise AgentError('SKILL.md not found')
    content = files['SKILL.md'].decode()
    match = re.match(r'^---\n(.*?)\n---\n', content, re.S)
    if not match:
        raise AgentError('No valid YAML frontmatter found')
    try:
        fields = yaml.safe_load(match[1])
    except yaml.YAMLError as error:
        raise AgentError('Invalid YAML in frontmatter') from error
    if not isinstance(fields, dict):
        raise AgentError('Frontmatter must be a YAML dictionary')
    unknown = set(fields) - {'name','description','license','allowed-tools','metadata','compatibility'}
    if unknown:
        raise AgentError('Unexpected key(s) in SKILL.md frontmatter')
    name = fields.get('name')
    if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', name) or len(name) > 64:
        raise AgentError('Name must be hyphen-case, at most 64 characters, without leading, trailing or consecutive hyphens')
    if directory_name != name:
        raise AgentError('Skill directory name must match the frontmatter name')
    description = fields.get('description')
    if not isinstance(description, str) or not description.strip() or len(description)>1024 or description.strip().startswith('[TODO:'):
        raise AgentError('Description must be a nonempty string of at most 1024 characters')
    if '<' in description or '>' in description:
        raise AgentError('Description cannot contain angle brackets (< or >)')
    compatibility = fields.get('compatibility','')
    if not isinstance(compatibility,str) or len(compatibility)>500:
        raise AgentError('Compatibility must be a string of at most 500 characters')
    if not isinstance(fields.get('metadata',{}),dict):
        raise AgentError('Skill metadata must be a mapping')
    body=content[match.end():]
    if len(body.splitlines())>=500 or re.search(r'^ {0,3}\[TODO:[^\n]*\]\s*$',body,re.M):
        raise AgentError('Skill instructions must be under 500 lines and contain no unfinished TODO placeholder')
    for name in files:
        path=PurePosixPath(name)
        if path.is_absolute() or '..' in path.parts or '\\' in name or path.as_posix()!=name:
            raise AgentError('Invalid Skill resource path')
        if path.suffix.lower() in {'.png','.jpg','.jpeg','.webp','.bmp','.gif','.tiff','.avif','.ico'}:
            raise AgentError('Store Skill must not contain raster images')
    return fields,body


def packaged_files(files):
    for name, data in sorted(files.items()):
        path=PurePosixPath(name)
        if path.parts[0]=='evals' or {'__pycache__','node_modules','.DS_Store'}.intersection(path.parts) or path.suffix=='.pyc':
            continue
        yield name,data
