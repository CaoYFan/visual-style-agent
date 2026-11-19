import json

import pytest

from visual_style_agent.domain import AgentError
from visual_style_agent.intake import Intake, canonical_url
from visual_style_agent.links import Ingress, LinkWorker, probe_url
from visual_style_agent.scheduler import Scheduler
from visual_style_agent.tmall import product_link


URL="https://detail.tmall.com/item.htm?id=975520433749"


def page(product="975520433749"):
    data={"@type":"Product","productID":product,"brand":{"name":"Offline fixture brand"},"category":"shoes"}
    return ("<title>Offline fixture</title><script type='application/ld+json'>"+json.dumps(data)+"</script>").encode()


def test_user_tmall_url_keeps_item_identity_and_removes_ad_and_sku_parameters():
    raw="https://detail.tmall.com/item.htm?ali_refid=fixture&ali_trackid=fixture&id=975520433749&skuId=5972695224390&spm=fixture&mi_id=fixture&utparam=fixture#photo"
    assert canonical_url(raw)==URL
    assert canonical_url(URL+"&skuId=another")==URL
    assert product_link(URL)=={"product_id":"975520433749","canonical_url":URL}


@pytest.mark.parametrize("query",["", "id=", "id=0", "id=abc", "id=1&id=2", "id=&id=975520433749", "id="+"1"*21])
def test_ambiguous_or_invalid_tmall_ids_are_not_accepted(query):
    with pytest.raises(AgentError):canonical_url("https://detail.tmall.com/item.htm?"+query)


def test_url_parsing_never_claims_brand_or_category_and_conflicting_id_is_rejected(tmp_path):
    scheduler=Scheduler(tmp_path)
    try:
        item,evidence=Intake(scheduler.store).prepare(URL,"custom")
        assert item["product_id"]=="975520433749" and not item["brand"] and not item["category"]
        assert evidence==[{"source":"tmall_url_parameter_unverified","value":"975520433749"}]
        _,evidence=Intake(scheduler.store).prepare({"value":URL,"brand":{"name":"Declared brand"}},"custom")
        assert evidence[-1]["source"]=="user_declared"
        with pytest.raises(AgentError,match="disagrees"):Intake(scheduler.store).prepare({"value":URL,"product_id":"different"},"custom")
    finally:scheduler.close()


@pytest.mark.parametrize("body",[b"<title>Tmall</title><div id='app'></div>",page("wrong-product")])
def test_http_200_shell_or_another_product_does_not_pass_tmall_validation(body):
    verdict=probe_url(URL,lambda u:(200,{"content-type":"text/html"},body))
    assert verdict["status"]=="needs_input" and verdict["reason"]=="tmall_session_verification_required"


def test_tmall_redirect_to_login_is_not_a_validated_product():
    def fetch(url):
        return (302,{"location":"https://login.taobao.com/member/login.jhtml"},b"") if url==URL else (200,{"content-type":"text/html"},page())
    verdict=probe_url(URL,fetch)
    assert verdict["status"]=="needs_input"


def test_tmall_matching_product_proof_and_sku_variants_deduplicate(tmp_path):
    scheduler=Scheduler(tmp_path)
    try:
        ident=Ingress(scheduler.store).submit({"items":[URL+"&skuId=1",URL+"&skuId=2"]})
        assert not scheduler.batch(ident)["runs"]
        worker=LinkWorker(tmp_path,lambda url:probe_url(url,lambda u:(200,{"content-type":"text/html"},page())))
        try:worker.drain()
        finally:worker.close()
        batch=scheduler.batch(ident)
        assert len(batch["runs"])==1 and [item["status"] for item in batch["items"]]==["grouped","duplicate"]
    finally:scheduler.close()


def test_declared_identity_cannot_bypass_tmall_session_verification(tmp_path):
    scheduler=Scheduler(tmp_path)
    try:
        ident=Ingress(scheduler.store).submit({"items":[{"value":URL,"brand":{"name":"Declared"},"category":"shoes"}]})
        worker=LinkWorker(tmp_path,lambda url:probe_url(url,lambda u:(200,{"content-type":"text/html"},b"<title>Tmall</title>")))
        try:worker.drain()
        finally:worker.close()
        batch=scheduler.batch(ident)
        assert not batch["runs"]
        with pytest.raises(AgentError,match="must succeed"):
            Ingress(scheduler.store).identify(batch["items"][0]["id"],{"brand":{"name":"Declared"},"category":"shoes"})
    finally:scheduler.close()
