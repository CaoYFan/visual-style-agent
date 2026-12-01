import json
import shutil
from pathlib import Path

import pytest
from visual_style_agent.domain import AgentError
from visual_style_agent.platforms import registry,repair


def test_w_p17_w_p18_isolated_changes_review_and_pinned_replay(tmp_path,monkeypatch):
    base=registry.installed()['tmall']
    monkeypatch.setattr(registry,'ROOT',tmp_path/'packages')
    monkeypatch.setattr(registry,'bundled',lambda:{'tmall':base})
    registry.active_packages.cache_clear()
    ident=repair.ticket(tmp_path,'fixture-owner',base,'主图区为空')
    config=json.loads((base.path/'platform.json').read_bytes())
    major,minor,patch=map(int,config['version'].split('.'))
    config['version']=f'{major}.{minor}.{patch+1}'
    fixture=base.path/'fixtures'/'dom-order'
    old=(base.path/'snapshot.js').read_text()
    # Preserve the old class as well as the changed main picture class.
    updated=old.replace('mainPic--|thumbnailPic--','mainPic--|newMain--|thumbnailPic--').replace(
        "i.className.startsWith('mainPic--')?","(i.className.startsWith('mainPic--')||i.className.startsWith('newMain--'))?")
    changes={'platform.json':json.dumps(config,ensure_ascii=False),'snapshot.js':updated,
             'fixtures/revised/page.html':(fixture/'page.html').read_text().replace('mainPic--','newMain--'),
             'fixtures/revised/expected.json':(fixture/'expected.json').read_text()}
    with pytest.raises(AgentError,match='范围'):
        repair.propose(tmp_path,ident,changes|{'../contract.py':'pass'},'bad path')
    with pytest.raises(AgentError,match='回放失败'):
        repair.propose(tmp_path,ident,changes|{'snapshot.js':old.replace('mainPic--','newMain--')},'old fixture fails')
    record=repair.propose(tmp_path,ident,changes,'为新版图片容器保留顺序')
    assert record['status']=='review' and record['report']['dom_fixtures']==2
    assert registry.installed()['tmall'].sha256==base.sha256
    with pytest.raises(AgentError,match='变化'):repair.decide(tmp_path,ident,'f'*64,True)
    repair.decide(tmp_path,ident,record['candidate_sha256'],True)
    current=registry.installed()['tmall']
    assert current.config.version==config['version'] and current.sha256!=base.sha256
    assert registry.pinned(base.stamp)==base and registry.pinned(current.stamp)==current
    assert current.factory().__module__!=base.factory().__module__
    registry.active_packages.cache_clear()


def test_worker_proposes_only_once_with_separate_repair_config(tmp_path,monkeypatch):
    from visual_style_agent.domain import AgentConfig
    from visual_style_agent.storage import write_json
    pack=registry.installed()['tmall']
    evidence=tmp_path/'observed.json';write_json(evidence,{'images':[]})
    ident=repair.ticket(tmp_path,'item',pack,'主图区为空',evidence)
    calls=[]
    def propose_once(root,ticket,config,project):
        calls.append(ticket)
        raise AgentError('页面证据不足')
    monkeypatch.setattr(repair,'generate',propose_once)
    assert repair.dispatch_one(tmp_path,tmp_path) is None
    write_json(tmp_path/'platform-repair.json',AgentConfig().model_dump())
    assert repair.dispatch_one(tmp_path,tmp_path)=={'platform_repair':ident,'status':'needs_review','reason':'页面证据不足'}
    assert repair.dispatch_one(tmp_path,tmp_path) is None and calls==[ident]
    assert repair.queue(tmp_path)[0]['status']=='open'


def test_manifest_owns_regression_suite(tmp_path):
    base = registry.bundled()['tmall']
    shutil.copytree(base.path, tmp_path/'tmall')
    path = tmp_path/'tmall/platform.json'
    manifest = json.loads(path.read_bytes())
    assert len(manifest['repair_suite']) == 3
    del manifest['repair_suite']
    path.write_text(json.dumps(manifest))
    candidate = registry.read_package(path.parent)
    assert candidate.config.repair_suite == ['test_platform_dom_product.py']
    with pytest.raises(AgentError, match='保留原有回归测试集'):
        repair.validate_changes(base, candidate)
    path.write_text(json.dumps(manifest | {'repair_suite':['../test_queue.py']}))
    with pytest.raises(AgentError, match='Invalid platform package'):
        registry.read_package(path.parent)
