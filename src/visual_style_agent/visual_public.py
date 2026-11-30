"""Check the language of the documents that leave the research directory."""
import json
import re
from pathlib import PurePosixPath

import yaml

from .domain import AgentError, Layout, Rule


INTERNAL_PROSE=re.compile(r'obs-\d+|research/|手工补写规则|手写规则|代为.{0,6}(?:提交|审核)|Agent.{0,6}审核',re.I)
UNIFORM_SCENE=re.compile(r'同一商品各主图位采用所选场景|(?:全套|整套|所有主图位)(?:均|都|必须|应)?(?:统一|采用同一|使用同一)场景')


def enum_tokens(schema):
    if isinstance(schema,dict):
        yield from (s for s in schema.get('enum',[]) if isinstance(s,str))
        for value in schema.values():yield from enum_tokens(value)
    elif isinstance(schema,list):
        for value in schema:yield from enum_tokens(value)


def check_public_text(files):
    fields=yaml.safe_load(files['SKILL.md'].decode().split('---\n',2)[1])
    if fields.get('metadata',{}).get('content_version')!=7:return
    allowed=set(enum_tokens(Layout.model_json_schema())) | set(enum_tokens(Rule.model_json_schema()))
    if fields['metadata'].get('is_mock'):allowed.add('MOCK')
    allowed.update('Skill SKU Logo logo LOGO front back side unknown general shared visual_style withheld python3'.split())
    allowed.update(word for name in (fields['metadata']['brand'],fields['metadata']['source_shop']) for word in re.findall('[A-Za-z]+',name))
    index=json.loads(files['references/rules.json'])
    allowed.update(rule['id'] for rule in index['rules'])
    allowed.update(k for r in index['rules'] for k in r.get('params') or {})
    allowed.update(r['id'] for r in index['recipes'])
    allowed.update(s['id'] for s in json.loads(files['references/slots.json'])['slots'])
    def scan(value,path):
        if isinstance(value,dict):
            for key,v in value.items():
                if re.search(r'obs-\d+',key):raise AgentError('使用者文件仍含内部观察编号 '+path)
                if key=='recipe_id' and v not in allowed:raise AgentError('图位执行规则与配方不一致 '+path)
                scan(v,path)
        elif isinstance(value,list):
            for v in value:scan(v,path)
        elif isinstance(value,str):
            if INTERNAL_PROSE.search(value):
                raise AgentError('请将内部编号或流程措辞移出使用者文件 '+path)
            if fields['metadata'].get('scene_planning_version')==1 and UNIFORM_SCENE.search(value):
                raise AgentError('请按目标商品逐位选择场景 '+path)
            if value in allowed or re.fullmatch(r'[a-f0-9]{64}|A[0A-]+',value):return
            words=re.sub(r'\]\([^)]*\)|[\w./-]+\.(?:md|json|jpg|svg|py)|#[0-9a-fA-F]{3,8}(?!\w)',' ',value)
            words=re.sub(r'--[a-z-]+',' ',words)
            for token in re.findall(r'[A-Za-z][A-Za-z0-9_-]*',words):
                if token.rstrip('-') not in allowed:
                    raise AgentError('使用者文件含英文说明，请改为中文 '+path+'（'+token+'）')
    for path,blob in files.items():
        if path.startswith('references/research/') or PurePosixPath(path).suffix not in {'.md','.json'}:continue
        if re.search(r'obs-\d+|research/|手工补写规则|代为.{0,6}(?:提交|审核)',blob.decode(),re.I):
            raise AgentError('请将内部编号或流程措辞移出使用者文件 '+path)
        if path=='SKILL.md':
            scan(fields['description'],path)
            scan(blob.decode().split('---\n',2)[2],path)
        elif path=='FIDELITY.md':
            for line in blob.decode().splitlines():
                if not line.startswith(('模型  ','版本  ')):scan(line,path)
        else:scan(json.loads(blob) if path.endswith('.json') else blob.decode(),path)
