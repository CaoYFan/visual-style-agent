import pytest
from visual_style_agent.platforms.registry import installed
from visual_style_agent.platforms.admission import missing_evidence
from visual_style_agent.service import Service,ServiceError


def test_w_p13_w_p20_live_flag_cannot_replace_evidence(tmp_path,monkeypatch):
    with pytest.raises(ServiceError,match='真实页面勘察'):
        svc=Service(tmp_path)
        try:
            monkeypatch.setenv('VSA_JD_LIVE_ENABLED','1')
            svc.write('/v1/workbench/collections',{'url':'https://item.jd.com/123.html'},'jd-1')
        finally:svc.close()
    assert not missing_evidence(installed()['tmall'])
    for name in ('jd','taobao','douyin','vip'):
        assert {'真实页面勘察','人工定稿夹具','三套真实采集','真实 Skill 验收'}<=set(missing_evidence(installed()[name]))


def test_w_p20_release_evidence_is_bound_to_distinct_real_products_and_stores(tmp_path,monkeypatch):
    from visual_style_agent.platforms import admission
    from visual_style_agent.storage import file_hash,write_json
    package=installed()['taobao']
    monkeypatch.setattr(admission,'ROOT',tmp_path)
    root=tmp_path/'admissions'/package.config.id/package.sha256
    review={'reviewer':'fixture reviewer'}
    def add(section,data):
        rows=review.setdefault(section,[])
        path=root/(section+'-'+str(len(rows))+'.json')
        write_json(path,{'platform':'taobao','is_mock':False} | data)
        rows.append({'file':path.name,'sha256':file_hash(path)})
    for i in range(10):
        add('survey',{'status':'observed','product_id':str(i),'store':'store'+str(i%3),'category':'cat'+str(i%2)})
    add('fixtures',{'order_reviewed':True,'reviewer':'fixture reviewer','platform_package_sha256':package.sha256})
    add('tmall_regression',{'platform':'tmall','order_reviewed':True,'passed':True,'run_id':'rp00'})
    write_json(root/'review.json',review)
    assert not admission.missing_evidence(package,pilot=True)
    assert set(admission.missing_evidence(package))=={'三套真实采集','真实 Skill 验收'}
    original=list(review['survey'])
    review['survey']=[original[0]]*10
    write_json(root/'review.json',review)
    assert '真实页面勘察' in admission.missing_evidence(package,pilot=True)
