// jsdom does not fetch subresources by default. Only the installed selector runs.
import {readFileSync} from 'node:fs';
import {JSDOM} from 'jsdom';

const {script, pages} = JSON.parse(readFileSync(0, 'utf8'));
const results = pages.map(({html, url}) => {
  const dom = new JSDOM(html, {url, runScripts: 'outside-only'});
  try {
    const page = dom.window;
    for (const name of ['fetch', 'XMLHttpRequest', 'WebSocket']) {
      Object.defineProperty(page, name, {value: undefined});
    }
    return page.eval('(' + script + ')')();
  } finally {
    dom.window.close();
  }
});
process.stdout.write(JSON.stringify(results));
