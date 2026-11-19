from __future__ import annotations

import html
from pathlib import Path

from .domain import AgentError
from .storage import Store, canonical, digest, file_hash, write_json


def build_review(store: Store, job: str, artifact: dict, run: dict, revision: int, evidence: dict | None=None):
    key=f"review-{revision}"
    prior=store.get(job,"reviews",key)
    if prior:
        return prior
    request=store.job(job)["request"]
    outputs=run["outputs"]
    rounds=evidence["rounds"] if evidence else store.rounds(job)
    bundle={"job":job,"skill_hash":artifact["sha256"],"artifact":artifact,"run":run,
            "outputs":outputs,"rounds":rounds,"is_mock":run["is_mock"],
            "learning_source":"archive" if evidence else "job",
            "effective_reference_count":len(rounds),"target":request.get("target")}
    snapshot=digest(bundle)
    row={"id":key,"hash":snapshot,"bundle":bundle,"status":"pending"}
    notification={"id":key,"review_hash":snapshot,"status":"pending","attempts":0}
    with store.db:
        # Review and outbox are inserted together before notification delivery.
        store.db.execute("INSERT INTO records VALUES(?,?,?,?)",(job,"reviews",key,canonical(row)))
        store.db.execute("INSERT INTO records VALUES(?,?,?,?)",(job,"outbox",key,canonical(notification)))
    directory=store.root/"jobs"/job/"reviews"/key
    write_json(directory/"bundle.json",row)
    figures="".join(f'<figure><img width="400" src="{html.escape(Path(o["path"]).as_uri())}"><figcaption>{o["sha256"][:20]}</figcaption></figure>' for o in outputs)
    text=f'''<!doctype html><html lang="zh"><meta charset="utf-8"><title>待确认结果</title>
    <body><h1>{'MOCK 演示，非真实生图' if run['is_mock'] else '待确认结果'}</h1>
    <p>任务 {html.escape(job)}；审核 {key}；快照 {snapshot}</p>
    <p>本次实际加载 skill：{artifact['sha256']}</p>{figures}
    <p>页面只预览。通过 CLI approve / changes / reject 明确提交决定；打开页面不表示接受。</p>
    <p>图片接受与 skill 接受分开；mock 不会变为真实效果验证。</p></body></html>'''
    from .storage import atomic_write
    atomic_write(directory/"index.html",text.encode())
    return row


def deliver(store: Store, job: str, review_id: str, fail: bool=False):
    notice=store.get(job,"outbox",review_id)
    if notice["status"]=="sent":
        return notice
    notice["attempts"]+=1
    if fail:
        notice.update(status="failed",error="MOCK notification delivery failure")
    else:
        path=store.root/"jobs"/job/"notifications"/f"{review_id}.json"
        write_json(path,{"job":job,"review_id":review_id,"snapshot":notice["review_hash"],
                         "channel":"local","message":"Result awaits explicit user confirmation", 
                         "preview":str(store.root/"jobs"/job/"reviews"/review_id/"index.html")})
        notice.update(status="sent",channel="local",path=str(path))
    store.put(job,"outbox",review_id,notice)
    return notice


def validate_decision(review: dict, decision: dict):
    if digest(review['bundle'])!=review['hash']:raise AgentError('Review snapshot changed')
    allowed={"action","hash","scope","feedback","change_scope","output_ids","assessment"}
    if set(decision)-allowed or decision.get("action") not in {"approve","changes","reject"}:
        raise AgentError("Invalid decision")
    if review["status"]!="pending" or decision.get("hash")!=review["hash"]:
        raise AgentError("Stale or mismatched review snapshot")
    if decision.get("scope","generation") not in {"generation","skill"}:
        raise AgentError("Invalid acceptance scope")
    if decision.get("change_scope","task") not in {"task","skill"}:
        raise AgentError("Invalid change scope")
    if decision["action"]=="changes" and not decision.get("feedback","").strip():
        raise AgentError("Changes need feedback")
    card=review['bundle']['run'].get('style_card')
    if card and decision['action']=='approve':
        from .controlled import human_assessment
        if decision.get('scope','generation')!='generation':raise AgentError('Use the independent learning review for skill acceptance')
        if any(c['status']=='mismatch' and not c['aspect'].startswith('layout:') and c['aspect'] not in {'presentation','text'} for c in review['bundle']['run']['evaluation'].get('checks',[])):
            raise AgentError('Recorded product mismatch must be repaired before acceptance')
        assessment=human_assessment(card,decision.get('assessment'))
        if not assessment['eligible']:raise AgentError('Product must pass and style must meet the frozen acceptance threshold')
    outputs=review["bundle"]["outputs"]
    selected=decision.get("output_ids",list(range(len(outputs))))
    if not selected or len(selected)!=len(set(selected)) or any(type(i) is not int or i<0 or i>=len(outputs) for i in selected):
        raise AgentError("Invalid selected outputs")
    for output in outputs:
        if file_hash(Path(output["path"]))!=output["sha256"]:
            raise AgentError("Review output changed after snapshot")
    artifact=review["bundle"]["artifact"]
    if file_hash(Path(artifact["archive"]))!=artifact["sha256"]:
        raise AgentError("Reviewed skill changed after snapshot")
