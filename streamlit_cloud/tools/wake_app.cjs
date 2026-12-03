// Opens the public Streamlit app in a real browser and, if Streamlit Community Cloud has put it to
// sleep for inactivity, presses its own "Yes, get this app back up!" button, then waits until the app
// has rendered. A plain HTTP request does not count as a visit (Streamlit needs a browser session).
// Exit 0 = app rendered; 1 = it did not render within the time limit (the workflow run fails visibly).
const {chromium} = require('playwright');

const URL = process.env.APP_URL || 'https://georgia-windcast.streamlit.app/';

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage();
  await page.goto(URL, {waitUntil: 'domcontentloaded', timeout: 90000});
  await page.waitForTimeout(8000);
  const wake = page.getByRole('button', {name: /get this app back up/i});
  const slept = (await wake.count()) > 0;
  if (slept) await wake.click();
  let ready = false;
  for (let i = 0; i < 48 && !ready; i++) {  // up to about 4 minutes for a cold start
    await page.waitForTimeout(5000);
    const app = page.frames().find(f => f.url().includes('/~/+/'));
    ready = Boolean(app && await app.locator('[data-testid="stSidebar"]').count());
  }
  console.log(JSON.stringify({url: URL, was_asleep: slept, rendered: ready, at: new Date().toISOString()}));
  await browser.close();
  process.exit(ready ? 0 : 1);
})().catch(err => { console.log('wake failed: ' + err.message); process.exit(1); });
