import pytest
from visual_style_agent.platforms.registry import installed
from visual_style_agent.platforms.admission import missing_evidence
from visual_style_agent.service import Service,ServiceError


def test_w_p13_w_p20_live_flag_cannot_replace_evidence(tmp_path,monkeypatch):
    from visual_style_agent.platforms import admission
    monkeypatch.setattr(admission,'ROOT',tmp_path)
    with pytest.raises(ServiceError,match='真实页面勘察'):
        svc=Service(tmp_path)
        try:
            monkeypatch.setenv('VSA_JD_LIVE_ENABLED','1')
            svc.write('/v1/workbench/collections',{'url':'https://item.jd.com/123.html'},'jd-1')
        finally:svc.close()
    assert not missing_evidence(installed()['tmall'])
    for name in ('jd','taobao','vip'):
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
        add('survey',{'status':'observed','product_id':str(i),'store':'store'+str(i%3),'category':'cat'+str(i%2),'store_type':'brand_direct' if i%3==0 else 'single_brand'})
    add('fixtures',{'order_reviewed':True,'reviewer':'fixture reviewer','platform_package_sha256':package.sha256})
    add('tmall_regression',{'platform':'tmall','order_reviewed':True,'passed':True,'run_id':'rp00','same_alibaba_identity':True})
    write_json(root/'review.json',review)
    assert not admission.missing_evidence(package,pilot=True)
    assert set(admission.missing_evidence(package))=={'三套真实采集','真实 Skill 验收'}
    original=list(review['survey'])
    review['survey']=[original[0]]*10
    write_json(root/'review.json',review)
    assert '真实页面勘察' in admission.missing_evidence(package,pilot=True)


def test_jd_admission_checks_store_types_originals_and_manual_recovery(tmp_path,monkeypatch):
    import hashlib
    from visual_style_agent.platforms import admission
    from visual_style_agent.storage import file_hash, write_json
    package=installed()['jd']
    monkeypatch.setattr(admission,'ROOT',tmp_path)
    root=tmp_path/'admissions/jd'/package.sha256
    review={'reviewer':'offline test fixture'}
    def record(section,**data):
        rows=review.setdefault(section,[])
        path=root/f'{section}-{len(rows)}.json'
        write_json(path,package.stamp | {'is_mock':False} | data)
        rows.append({'file':path.name,'sha256':file_hash(path)})
    def missing():
        write_json(root/'review.json',review)
        return admission.missing_evidence(package)
    for index in range(10):
        kind='direct' if index<5 else 'third_party'
        record('survey',status='observed',product_id=str(index),store='store'+str(index),category=str(index%2),store_type=kind)
    for index in range(3):
        record('captures',store=str(index),store_type='direct' if index<2 else 'third_party',order_reviewed=True,complete=True)
    record('tmall_regression',platform='tmall',passed=True,order_reviewed=True,run_id='fixture')
    record('fixtures',order_reviewed=True,reviewer='fixture')
    record('acceptance',passed=True,run_id='fixture')
    assert set(missing())=={'自营和第三方各两家实采','十张实页原图核对','真实受限暂停与人工恢复'}
    record('captures',store='3',store_type='third_party',order_reviewed=True,complete=True)
    for index in range(10):
        record('originals',larger=True,matches_zoom=True,image_sha256=hashlib.sha256(str(index).encode()).hexdigest())
    record('risk_review',paused=True,manual_recovery=True,automatic_retries=1)
    assert missing()==['真实受限暂停与人工恢复']
    record('risk_review',paused=True,manual_recovery=True,automatic_retries=0)
    assert missing()==[]
