// Screenshots of the cards at chosen moments, through host.html and the preview server.
//
//   python3 service/cards/preview/server.py &
//   NODE_PATH=<dir holding playwright-core> CHROME=<chrome binary> node service/cards/preview/shoot.js [name ...]
//
// Each shot opens a host page, waits `at` seconds (card time), optionally clicks, and saves
// shots/<name>.png at 2x. Console errors of the card fail the run.
const path = require('path');
const { chromium } = require('playwright-core');

const BASE = process.env.PREVIEW || 'http://127.0.0.1:18399';
const OUT = path.join(__dirname, 'shots');
const SHOTS = [
  // explore, five steps (授信调查)
  { name: 'credit5-1-gates', q: 'card=explore&scenario=credit5', at: 4.3 },
  { name: 'credit5-2-evidence', q: 'card=explore&scenario=credit5', at: 7.2 },
  { name: 'credit5-3-ranked', q: 'card=explore&scenario=credit5', at: 9.6 },
  { name: 'credit5-4-graph', q: 'card=explore&scenario=credit5', at: 13 },
  { name: 'credit5-5-record', q: 'card=explore&scenario=credit5', at: 15, click: '[data-act="record"]', after: 0.6 },
  { name: 'credit5-6-narrow', q: 'card=explore&scenario=credit5&w=420', at: 7.6 },
  { name: 'credit5-7-narrow-graph', q: 'card=explore&scenario=credit5&w=420', at: 15, click: '[data-act="record"]', after: 0.6 },
  { name: 'credit5-8-late-mount', q: 'card=explore&scenario=credit5&late=6', at: 1.6 },
  { name: 'credit5-9-running', q: 'card=explore&scenario=credit5', at: 15, click: '[data-act="confirm"]', after: 5.5 },
  // steps nobody can take (not granted / offline / no candidate), long titles, a step after the check
  { name: 'gaps-1-evidence', q: 'card=explore&scenario=gaps', at: 6 },
  { name: 'gaps-2-unfilled', q: 'card=explore&scenario=gaps', at: 10 },
  { name: 'gaps-3-graph', q: 'card=explore&scenario=gaps', at: 18 },
  { name: 'gaps-4-record', q: 'card=explore&scenario=gaps', at: 19, click: '[data-act="record"]', after: 0.6 },
  // real runs of the service, replayed (snapshot.py)
  { name: 'real11-1-evidence', q: 'card=explore&scenario=real-11steps', at: 7 },
  { name: 'real11-2-graph', q: 'card=explore&scenario=real-11steps', at: 17 },
  { name: 'real11-3-record', q: 'card=explore&scenario=real-11steps', at: 17, click: '[data-act="record"]', after: 0.6 },
  { name: 'real11-4-narrow-graph', q: 'card=explore&scenario=real-11steps&w=420', at: 17 },
  { name: 'realcredit6-1-evidence', q: 'card=explore&scenario=real-credit6', at: 6 },
  { name: 'realcredit6-2-record', q: 'card=explore&scenario=real-credit6', at: 14, click: '[data-act="record"]', after: 0.6 },
  { name: 'realoverdue-1-record', q: 'card=explore&scenario=real-overdue', at: 7, click: '[data-act="record"]', after: 0.6 },
  // explore, one step (逾期名单)
  { name: 'overdue1-1-seated', q: 'card=explore&scenario=overdue1', at: 2.6 },
  { name: 'overdue1-2-graph', q: 'card=explore&scenario=overdue1', at: 6, click: '[data-act="record"]', after: 0.6 },
  // twelve steps: the camera
  { name: 'many12-1-start', q: 'card=explore&scenario=many12', at: 6 },
  { name: 'many12-2-camera', q: 'card=explore&scenario=many12', at: 13 },
  { name: 'many12-3-graph', q: 'card=explore&scenario=many12', at: 19 },
  // old six stations (年报): unchanged
  { name: 'annual-1-explore', q: 'card=explore&scenario=annual', at: 3.2 },
  { name: 'annual-2-graph', q: 'card=explore&scenario=annual', at: 9 },
  // readiness, saved steps
  { name: 'check5-1-gates', q: 'card=readiness&scenario=check-credit5', at: 2.2 },
  { name: 'check5-2-replaced', q: 'card=readiness&scenario=check-credit5', at: 4.3 },
  { name: 'check5-3-graph', q: 'card=readiness&scenario=check-credit5', at: 9 },
  // capability contracts (contracts §10, draft): a step's delivery, the step that used its fields, a rejected delivery
  { name: 'contract-1-delivery', q: 'card=explore&scenario=contract-credit5-ok', at: 15,
    clicks: [['[data-act="confirm"]', 6.5], ['.node[data-id="profile-customer-data"]', 0.8]] },
  { name: 'contract-2-uses', q: 'card=explore&scenario=contract-credit5-ok', at: 15,
    clicks: [['[data-act="confirm"]', 6.5], ['.node[data-id="risk-risk-analyst"]', 0.8]] },
  { name: 'contract-3-rejected', q: 'card=explore&scenario=contract-credit5', at: 15, clicks: [['[data-act="confirm"]', 3.6]] },
  { name: 'contract-4-passed', q: 'card=explore&scenario=contract-credit5', at: 15, clicks: [['[data-act="confirm"]', 7.4]] },
];

(async () => {
  const only = process.argv.slice(2);
  const browser = await chromium.launch({ executablePath: process.env.CHROME || undefined, headless: true });
  let failed = 0;
  for (const s of SHOTS.filter((x) => !only.length || only.some((o) => x.name.startsWith(o)))) {
    const page = await browser.newPage({ viewport: { width: 640, height: 1100 }, deviceScaleFactor: 2 });
    const errors = [];
    page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
    page.on('pageerror', (e) => errors.push(String(e)));
    await page.goto(`${BASE}/host.html?${s.q}`);
    const frame = await (await page.waitForSelector('iframe')).contentFrame();
    await frame.waitForFunction(() => document.readyState === 'complete');
    const t0 = Date.now();
    await page.waitForTimeout(s.at * 1000);
    for (const [sel, after] of s.clicks || (s.click ? [[s.click, s.after]] : [])) {
      await frame.click(sel);
      await page.waitForTimeout((after || 0.5) * 1000);
    }
    await page.waitForTimeout(100);
    await (await page.$('iframe')).screenshot({ path: path.join(OUT, `${s.name}.png`), omitBackground: true });
    const errs = errors.filter((e) => !/EventSource|ERR_INCOMPLETE_CHUNKED_ENCODING|404|409/.test(e));
    console.log(`${s.name}.png  ${((Date.now() - t0) / 1000).toFixed(1)}s${errs.length ? '  ERRORS: ' + errs.join(' | ') : ''}`);
    if (errs.length) failed++;
    await page.close();
  }
  await browser.close();
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
