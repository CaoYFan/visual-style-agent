"""Regression checks for measured conditions, publication isolation and blind validity."""
import json
import zipfile
from pathlib import Path

import pytest
from visual_style_agent.domain import AgentError
from visual_style_agent.skill_acceptance import BLIND_INSTRUCTION, blind_design
from visual_style_agent.skill_release import assemble
from visual_style_agent.visual_conditions import apply_conditions, generation_receipts, verify_receipts


def evidence(product, light, bg, height, *, role='hero'):
    return {'products':[product],'id':f'obs-{product}-{light}','role':role,'light_kind':light,
            'background_kind':bg,'crop':'knee_up','subject':{'x':.25,'width':.5,'height':height}}


def test_condition_facts_are_reproducible_and_protected():
    rows=[evidence(i,k,b,h) for k,b,heights in [('studio_soft','pure_white',[.86,.90]),
            ('natural_bright','outdoor_snow',[.72,.76])] for i,h in enumerate(heights,1)]
    products=[{'category':'羽绒服'}]*2
    rules,manual=apply_conditions([],rows,products)
    assert not manual
    rule,=rules
    assert rule['id']=='measured-hero' and rule['dimension']=='lighting' and rule['topic']=='background'
    studio=rule['conditions']['light']['studio_soft']
    assert all(v in studio for v in ('0.88','0.50','居中','商品 1、2'))
    assert '雪景' not in rule['conditions']['light']['natural_bright'] and '0.74' in rule['conditions']['background']['outdoor_snow']
    assert apply_conditions([],rows[::-1],products)==(rules,manual)
    origin=generation_receipts(rules,'unused')
    changed=rule | {'conditions':rule['conditions'] | {'studio_soft':'棚拍把高度改成 1.0'}}
    with pytest.raises(AgentError,match='回执不符'):
        verify_receipts([changed],origin)
    assert '0.88' in studio
    rows[0]=rows[0] | {'crop':None}
    _,manual=apply_conditions([],rows,products)
    assert any('需人工补充' in x['message'] and 'studio_soft' in x['message'] for x in manual)


def test_assembly_fails_on_one_unreceipted_rule():
    rules=[{'id':'r01'},{'id':'r23'}]
    receipts=generation_receipts(rules[:1],'visual_style_rules/fixture')
    for profile in ['learning','visual']:
        with pytest.raises(AgentError,match='缺少生成步骤回执'):
            assemble({'profile':profile,'brand':'示例','main_image_count':1,'blueprint':{},'slots':{},
                      'files':{'references/rules.json':json.dumps({'rules':rules}).encode()},'rule_generation':receipts})


def test_release_filters_research_and_checks_the_actual_package(tmp_path):
    from visual_style_agent.codex_skill import write_store_package
    from visual_style_agent.pipeline_collection import freeze_file
    from visual_style_agent.storage import Store,digest
    from visual_style_agent.skill_release import _manifest
    store=Store(tmp_path/'store')
    secret='ac'*32
    base={'SKILL.md':b'---\nname: sample\ndescription: Example.\n---\n# Sample\n',
          'references/research/holdout.json':json.dumps([{'sha256':secret}]).encode(),
          'references/research/observations.json':b'private measurements'}
    handoff=freeze_file(tmp_path/'handoff.json',{'holdout':[secret]})
    def release(job,extra):
        root=tmp_path/job/'sample'
        files=base | {'FIDELITY.md':extra}
        for path,blob in files.items():
            target=root/path;target.parent.mkdir(exist_ok=True,parents=True);target.write_bytes(blob)
        snap={'actions':['approve'],'root':str(root),'distilled':handoff,'files':_manifest(base),
              'fidelity_sha256':_manifest({'f':extra})['f']}
        store.put(job,'skill_reviews','review',{'snapshot':snap,'hash':digest(snap),'status':'decided','decision':{'action':'approve'}})
        return write_store_package(store,job,'review',files)
    try:
        package=release('good',b'Check complete')
        with zipfile.ZipFile(package['archive']) as z:
            assert all('research/' not in name and secret.encode() not in z.read(name) for name in z.namelist())
        assert not (Path(package['directory'])/'references/research').exists()
        assert (tmp_path/'good/sample/references/research/observations.json').read_bytes()==b'private measurements'
        for job,bad in [('path',b'references/research/result.json'),('hash',secret.upper().encode())]:
            with pytest.raises(AgentError,match='封存图哈希'):release(job,bad)
            assert not list((store.root/'jobs'/job).rglob('*.zip'))
    finally:store.close()


def test_blind_design_retries_only_the_incomplete_arm():
    valid={'is_mock':True,'composition':'居中','people':'无人','light':'柔光','overlays':'不叠加'}
    calls=[]
    def model(key,task,payload):
        calls.append((key,payload))
        return valid if key.endswith('retry') else valid | {'light':'没有图片，无法判断'}
    payload={'instruction':BLIND_INSTRUCTION}
    assert blind_design(model,'b',payload)[0]['light']=='柔光'
    assert calls==[('b',payload),('b-retry',payload)]
    value,reason=blind_design(lambda *_:valid | {'people':'缺少图片'},'b',payload)
    assert value is None and 'people' in reason
    value,reason=blind_design(lambda *_:valid | {'light':'缺少图片，请先上传参考图。'},'b',payload)
    assert value is None and 'light' in reason
    assert blind_design(lambda *_:valid | {'people':'无','overlays':'无'},'b',payload)[1] is None


def test_missing_condition_shows_on_personal_review_without_model_repair(tmp_path):
    from playwright.sync_api import sync_playwright
    from visual_style_agent.skill_review_page import export_page,find_review
    from visual_style_agent.storage import Store
    from visual_style_agent.domain import NeedsInput
    from visual_style_agent.visual_skill_standard import compile_rules
    from visual_style_agent.source_copy import CopyCheck,policy
    rows=[evidence(i,'studio_soft','pure_white',.8) | {'observed':'实测','crop':None} for i in (1,2)]
    products=[{'id':str(i),'category':'羽绒服'} for i in (1,2)]
    support={r['id']:{str(i)} for i,r in enumerate(rows,1)}
    store=Store(tmp_path)
    calls=[]
    def model(key,task,payload):
        calls.append(task)
        pytest.fail('测量缺项时不应调用模型')
    try:
        with pytest.raises(NeedsInput,match='需人工补充'):
            compile_rules(model,{'products':products,'occurrences':[]},rows,support,store,'example',1,0,
                          CopyCheck(policy([])),{}, {},on_exhausted=lambda issues:None)
        assert calls==[]
        page=export_page(store,find_review(store,'example'))
        assert not page['actions']
        with sync_playwright() as browser_api:
            browser=browser_api.chromium.launch(channel='chrome',headless=True)
            tab=browser.new_page();tab.goto(Path(page['file']).as_uri())
            tab.wait_for_function("document.querySelector('#scores').textContent.includes('studio_soft')")
            assert '定向重试' in tab.locator('#layers').inner_text()
            browser.close()
    finally:store.close()
