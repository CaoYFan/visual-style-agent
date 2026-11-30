import posixpath
import re
from pathlib import PurePosixPath

import yaml

from .domain import AgentError


def validate_skill(files, directory_name, *, source_rasters=()):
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
    visual = 'main_image_count' in fields.get('metadata', {}) or 'references/blueprint.json' in files and 'references/principles.json' in files
    body=content[match.end():]
    if visual:
        from .visual_distill import SECTIONS
        headings = set(re.findall(r'^## (.+)$', body, re.M))
        if len(description)>300 or len(body.splitlines())>350 or re.search(r'\bTODO\b',body):
            raise AgentError('标准 Skill 超出长度限制或存在 TODO')
        for heading in SECTIONS:
            if heading not in headings:raise AgentError('Skill 缺少章节 '+heading)
        count = fields.get('metadata',{}).get('main_image_count')
        if type(count) is not int or count<1:raise AgentError('无效的主图位数')
        required = {'references/brand-style.md','references/casebook.md','references/blueprint.json',
                    'references/overlays.json','references/categories.json','references/principles.json'}
        if missing:=required-set(files):raise AgentError('Skill 缺少资源 '+', '.join(sorted(missing)))
        import json
        try:
            rows = json.loads(files['references/blueprint.json'])['slots']
            if any(not files.get(row['rule']) for row in rows):
                raise AgentError('逐图规则缺失')
        except (KeyError,ValueError,TypeError) as exc:
            raise AgentError('图位索引无效') from exc
        images = set()
        for resource, data in files.items():
            if resource.startswith('agents/'):raise AgentError('标准 Skill 含客户端专用依赖')
            scene_image=fields['metadata'].get('content_version')==7 and bool(re.fullmatch(r'references/briefs/images/slot-[0-9]+-scene-[0-9]+\.jpg',resource))
            if resource.startswith('references/images/') or scene_image:
                from io import BytesIO
                from PIL import Image
                if not scene_image and not re.fullmatch(r'references/images/slot-[0-9]+\.jpg',resource):
                    raise AgentError('参考图必须为图位 JPEG')
                try:
                    with Image.open(BytesIO(data)) as image:
                        if image.format!='JPEG' or max(image.size)>1024:raise AgentError('参考图格式或尺寸不符')
                        image.verify()
                except OSError as exc:raise AgentError('参考图无法解码') from exc
                images.add(resource)
            elif fields['metadata'].get('renderer_version') in (2,3) and resource.startswith('scripts/'):
                from .store_skill_render import packaged_scripts
                if packaged_scripts().get(resource)!=data:
                    raise AgentError('Skill 脚本与标准脚本不符')
            elif fields['metadata'].get('renderer_version') in (2,3) and re.fullmatch(r'assets/wireframes/[a-z0-9-]+\.svg',resource):
                # Only the measured rect/title geometry emitted by wireframe() is executable content here.
                if not re.fullmatch(rb'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">(?:<rect x="[0-9.]+" y="[0-9.]+" width="[0-9.]+" height="[0-9.]+" fill="none" stroke="#273d36"><title>[^<>&]+</title></rect>)+</svg>',data):
                    raise AgentError('Skill 线框包含无效几何')
            elif PurePosixPath(resource).suffix in {'.md','.json'}:
                prose=data.decode()
                if re.search(r'(?:^|[\s\x22\x27(\x60])(?:/(?![/\s])[\w.-]+/|[A-Za-z]:[\\/]|file://|~/)',prose):
                    raise AgentError('Skill 含本机绝对路径')
                if resource.endswith('.md'):
                    for ref in re.findall(r'references/[\w./-]+\.(?:json|md|jpg)',prose):
                        if ref not in files:raise AgentError('Skill 引用的文件缺失 '+ref)
                    for ref in re.findall(r'\]\(([^)]+)\)', prose):
                        link=ref.split('#')[0]
                        if link and link not in files and posixpath.normpath(str(PurePosixPath(resource).parent/link)) not in files:
                            raise AgentError('Skill 引用外部文件 '+link)
            else:raise AgentError('标准 Skill 存在不支持的文件 '+resource)
        if sum(name.startswith('references/images/') for name in images)>count:raise AgentError('参考图数量超过主图位数')

    if len(body.splitlines())>=500 or re.search(r'^ {0,3}\[TODO:[^\n]*\]\s*$',body,re.M):
        raise AgentError('Skill instructions must be under 500 lines and contain no unfinished TODO placeholder')
    for name in files:
        path=PurePosixPath(name)
        if path.is_absolute() or '..' in path.parts or '\\' in name or path.as_posix()!=name:
            raise AgentError('Invalid Skill resource path')
        if path.suffix.lower() in {'.png','.jpg','.jpeg','.webp','.bmp','.gif','.tiff','.avif','.ico'}:
            if name not in source_rasters and (not visual or name not in images):raise AgentError('Store Skill must not contain raster images outside approved references')
    return fields,body


def packaged_files(files, *, workbench_evals=False):
    for name, data in sorted(files.items()):
        path=PurePosixPath(name)
        if path.parts[0]=='evals' and not (workbench_evals and name=='evals/evals.json'):
            continue
        if {'__pycache__','node_modules','.DS_Store'}.intersection(path.parts) or path.suffix=='.pyc':
            continue
        yield name,data
