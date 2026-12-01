import os
from pathlib import Path
import threading

from playwright.sync_api import expect, sync_playwright

from visual_style_agent.api import APIServer
from visual_style_agent.links import probe_url
from visual_style_agent.platforms import registry
from visual_style_agent.service import Service


def test_w_p14_platform_accounts_chrome(tmp_path,monkeypatch):
    monkeypatch.setenv('VSA_TMALL_LIVE_ENABLED','1')
    svc=Service(tmp_path/'data')
    try:
        _,batch=svc.write('/v1/workbench/collections',{'url':'https://detail.tmall.com/item.htm?id=100'},'sample')
        item=batch['items'][0]['id']
        with svc.store.transaction():
            svc.store.db.execute("UPDATE link_checks SET status='needs_input',result=? WHERE item_id=?",
                ('{"reason":"needs_platform_update","reason_detail":"主图区为空"}',item))
            svc.store.db.execute("UPDATE batch_items SET status='needs_identity',reason='needs_platform_update' WHERE id=?",(item,))
    finally:svc.close()
    server=APIServer(tmp_path/'data',port=0,token='offline',validator=probe_url)
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    try:
        with sync_playwright() as driver:
            browser=driver.chromium.launch(channel='chrome')
            origin=f'http://127.0.0.1:{server.server_port}'
            page=browser.new_page(viewport={'width':1280,'height':900})
            errors=[]
            page.on('pageerror',lambda exc:errors.append(str(exc)))
            page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin) else route.abort())
            page.goto(origin)
            expect(page.locator('#collection-pending')).to_contain_text('平台包 v'+registry.installed()[registry.LEGACY].config.version)
            expect(page.locator('#collection-pending')).to_contain_text('主图区为空')
            page.get_by_role('link',name='平台账号').click()
            expect(page.get_by_role('heading',name='平台账号')).to_be_visible()
            page.locator('#account-platform').select_option('taobao')
            expect(page.locator('#account-family-hint')).to_contain_text('共用节奏与风控记录')
            expect(page.locator('#account-family-hint')).to_be_visible()
            page.locator('#account-platform').select_option('jd')
            expect(page.locator('#account-family-hint')).to_be_hidden()
            page.get_by_label('账号备注').fill('测试账号')
            page.get_by_role('button',name='添加专用账号').click()
            expect(page.locator('#platform-accounts')).to_contain_text('测试账号')
            expect(page.locator('#platform-accounts')).to_contain_text('待登录')
            expect(page.locator('#platform-accounts')).to_contain_text('三套真实采集')
            screenshots=Path(os.environ.get('VSA_ACCEPTANCE_OUTPUT',tmp_path))
            screenshots.mkdir(parents=True,exist_ok=True)
            for width,height in [(1280,900),(390,844)]:
                page.set_viewport_size({'width':width,'height':height})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                # Capture one compositor viewport so a wrapped mobile header is not tiled at the bottom.
                content_height=page.evaluate('document.documentElement.scrollHeight')
                page.set_viewport_size({'width':width,'height':max(height,content_height)})
                page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
                page.screenshot(path=str(screenshots/f'platform-accounts-{width}.png'))
            page.reload()
            expect(page.locator('#platform-accounts')).to_contain_text('测试账号')
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
