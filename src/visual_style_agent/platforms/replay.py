"""Replay inert, local DOM fixtures in a disposable Chrome context."""
import json
from pathlib import Path
import sys
from playwright.sync_api import sync_playwright

from ..domain import AgentError


def replay(directory):
    fixtures=sorted((directory/'fixtures').glob('*/page.html'))
    if not fixtures:raise AgentError('平台包没有可执行的页面夹具')
    script=(directory/'snapshot.js').read_text().replace('__DOM_IMAGE_LIMIT__','200')
    media=json.loads((directory/'platform.json').read_bytes())['media']
    with sync_playwright() as driver:
        browser=driver.chromium.launch(channel='chrome')
        try:
            context=browser.new_context(java_script_enabled=False,service_workers='block',accept_downloads=False,offline=True)
            context.route('**/*',lambda route:route.abort())
            for fixture in fixtures:
                page=context.new_page()
                try:
                    page.set_content(fixture.read_text(),wait_until='domcontentloaded')
                    expected=json.loads(fixture.with_name('expected.json').read_bytes())
                    rows=page.evaluate(script,media)['images']
                    actual=[{'url':r['url'],'role':r['role']} for r in rows]
                    if not expected or not any(r['role']=='main' for r in expected) or actual!=expected:
                        raise AgentError('分区或顺序不符合期望：'+fixture.parent.name)
                finally:page.close()
        finally:browser.close()
    return len(fixtures)


if __name__=='__main__':
    print(replay(Path(sys.argv[1])))
