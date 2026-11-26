import json
from types import SimpleNamespace

from visual_style_agent import notify_desktop as notice
from visual_style_agent.storage import Store, canonical


def collection(store,item,run,title):
    batch='collection-'+item
    with store.transaction():
        store.db.execute('INSERT INTO batches VALUES(?,?,?,?)',(batch,item,'{"config":{"collection_only":true}}',1))
        store.db.execute("""INSERT INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,created_at)
            VALUES(?,'task','scope',?,'{}','product_art','','completed',1)""",(run,batch))
        store.db.execute("""INSERT INTO batch_items(id,batch_id,position,source,data,status,evidence,run_id)
            VALUES(?,?,0,'null','{}','grouped','[]',?)""",(item,batch,run))
        store.db.execute("INSERT INTO link_checks(item_id,status,created_at,result) VALUES(?,'valid',1,?)",
                         (item,canonical({'title':title})))
    return batch


def test_notification_ownership_filename_deduplication_and_completion(tmp_path,monkeypatch):
    desktop=tmp_path/'Desktop'
    monkeypatch.setenv('VSA_DESKTOP_NOTIFY_ENABLED','1')
    monkeypatch.setenv('VSA_DESKTOP_NOTIFY_DIR',str(desktop))
    monkeypatch.setattr(notice,'sys',SimpleNamespace(platform='darwin'))
    commands=[]
    monkeypatch.setattr(notice.subprocess,'run',lambda command,**kwargs:commands.append(command))
    data=tmp_path/'.agent-data'
    store=Store(data)
    title='  准者 / \\: *? "<>| 外套\x01 ' + '款'*80
    try:
        batch=collection(store,'item-123456','run-a',title)
        collection(store,'item-abcdef','run-b',title)
        status={'status':'waiting_input','reason':'learning_review','config':{'execution':'custom'}}
        store.put('item-123456','collection_control','distill',{'batch_id':'distill-1'})
        with store.transaction():
            store.db.execute("INSERT INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,reason,created_at) VALUES('run-d','task','scope','distill-1','{}','product_art','','waiting_input','learning_review',1)")
            store.db.execute("INSERT INTO batch_items(id,batch_id,position,source,data,status,evidence,run_id) VALUES('distill-item','distill-1',0,'null','{}','grouped','[]','run-d')")
        store.put('run-d','learning_reviews','learning-review-1',{'id':'learning-review-1','hash':'h1','status':'pending','snapshot':{'artifact':{'revision':1}}})
        notice.notify_run(store,{'id':'run-d'}|status,{'hash':'h1'})
        name=store.get('item-123456','collection_control','notice_file')
        assert name==f'VSA-{notice.clean_name(title)}.html' and len(notice.clean_name(title))==60
        assert notice.clean_name(' A / \\: *? "<> | B\x00 ')=='A-B'
        first=desktop/name
        assert 'Skill 待审核' in first.read_text() and '?run=run-a' in first.read_text()
        notice.notify_run(store,{'id':'run-d'}|status,{'hash':'h1'})
        assert len(commands)==1
        notice.notify_links(store,batch,'custom')
        assert list(desktop.iterdir())==[first]
        assert len(commands)==1
        notice.notify_run(store,{'id':'run-b'}|status)
        assert store.get('item-abcdef','collection_control','notice_file').endswith('-abcdef.html')
        store.db.execute("UPDATE link_checks SET result=? WHERE item_id='item-123456'",(json.dumps({'title':'renamed'}),))
        store.db.commit()
        store.put('item-123456','collection_control','effect',{'run_id':'run-e','source_run_id':'run-d'})
        with store.transaction():
            store.db.execute("INSERT INTO runs(id,task_id,scope_id,batch_id,config,mode,brief,status,reason,created_at) VALUES('run-e','task','scope','effect-1','{}','product_art','','waiting_input','image_set_review',1)")
        store.put('run-e','waiting','current',{'review_id':'image-review','hash':'h2'})
        store.put('run-e','image_set_reviews','image-review',{'id':'image-review','snapshot':{'report':{'ordered_outputs':[]}}})
        notice.notify_run(store,{'id':'run-e'}|status|{'reason':'image_set_review'}, {'hash':'h2'})
        assert '效果图待审核' in first.read_text()
        assert len(commands)==2 and all(parts[0]=='osascript' for parts in commands)
        assert len(list((data/'notices').iterdir()))==2 and not (desktop/'.vsa-notice-events').exists()
        store.put('run-e','image_set_verdicts','image-review',{'decision':{'action':'approve'}})
        with store.transaction():
            store.db.execute("UPDATE runs SET status='completed',reason=NULL WHERE id='run-e'")
        notice.notify_run(store,{'id':'run-e'}|status|{'reason':None,'status':'completed'})
        assert len(commands)==2
        assert '已完成，可关闭' in first.read_text() and 'Skill 待审核' in first.read_text()
        assert store.get('item-123456','collection_control','notice_file')==name
        notice.notify_run(store,{'id':'unknown'}|status)
        notice.notify_links(store,batch,'mock')
        assert len(list(desktop.iterdir()))==2
    finally:store.close()


def test_failed_links_show_per_item_details_only_in_html(tmp_path,monkeypatch):
    desktop=tmp_path/'Desktop'
    monkeypatch.setenv('VSA_DESKTOP_NOTIFY_ENABLED','1')
    monkeypatch.setenv('VSA_DESKTOP_NOTIFY_DIR',str(desktop))
    monkeypatch.setattr(notice,'sys',SimpleNamespace(platform='darwin'))
    commands=[]
    monkeypatch.setattr(notice.subprocess,'run',lambda command,**kwargs:commands.append(command))
    store=Store(tmp_path/'data')
    try:
        batch=collection(store,'item-123456','run-a','已知商品')
        with store.transaction():
            store.db.execute("UPDATE batch_items SET source=?,status='invalid',reason='page_not_found',run_id=NULL WHERE id='item-123456'",
                             (canonical('https://detail.tmall.com/item.htm?id=456&private=hidden'),))
            store.db.execute("""INSERT INTO batch_items(id,batch_id,position,source,data,status,reason,evidence)
                VALUES(?,?,1,?,'{}','invalid','product_unavailable','[]')""",
                ('item-second',batch,canonical({'value':'https://item.taobao.com/item.htm?id=789'})))
        notice.notify_links(store,batch,'custom')
        notice.notify_links(store,batch,'custom')
        content=next(desktop.glob('VSA-*.html')).read_text()
        assert '失效链接' in content
        assert '第 1 项 · detail.tmall.com · 商品 456 · 商品可能下架或页面不存在' in content
        assert '第 2 项 · item.taobao.com · 商品 789 · 商品页不可用' in content
        assert 'private=hidden' not in content
        assert len(commands)==1 and commands[0][-1]=='2 个商品链接无法使用'
    finally:store.close()
