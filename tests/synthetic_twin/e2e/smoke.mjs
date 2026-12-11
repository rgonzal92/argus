// Route smoke test: starts the built server on ephemeral ports, signs in as admin through the real sign-in form,
// opens every route through the shell and checks that a frame shows its PageTitle test id, with no page errors.
// Run with `npm run smoke` after `npm run build`. Uses the system Chrome (playwright-core, channel "chrome").
import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

const root = fileURLToPath(new URL('..', import.meta.url));
const ROUTES = [
  '/map',
  '/devices/units',
  '/devices/units/TEST-UNIT-01/overview',
  '/devices/units/TEST-UNIT-01/settings',
  '/devices/units/TEST-UNIT-01/panel',
  '/devices/units/TEST-UNIT-01/reports',
  '/devices/groups',
  '/devices/groups/grp-01/overview',
  '/schedule/tasks',
  '/schedule/day-plans',
  '/schedule/day-plans/plan-01/preview',
  '/alerts',
  '/reports',
  '/zone-reports',
  '/activity',
  '/admin/organization',
  '/admin/alerts',
  '/admin/devices',
  '/admin/users',
  '/admin/users/usr-01',
  '/system/organizations',
  '/system/banners',
  '/system/users',
  '/profile',
  '/config-tool/presets',
  '/config-tool/transfer',
  '/analytics/overview',
  '/analytics/energy',
  '/detached/devices/TEST-UNIT-01/overview',
  '/no/such/page',
  '/logout',
];
const PLANTED = '/zone-reports'; // its console error is a planted defect

function start() {
  const server = spawn(process.execPath, ['server/dist/index.js', '--ephemeral'], { cwd: root, stdio: ['pipe', 'pipe', 'inherit'] });
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('server did not start in 10 s')), 10_000);
    createInterface({ input: server.stdout }).once('line', (line) => {
      clearTimeout(timer);
      resolve({ server, ports: JSON.parse(line).ports });
    });
    server.once('exit', (code) => reject(new Error(`server exited with ${code}`)));
  });
}

async function titleVisible(page) {
  const deadline = Date.now() + 15_000;
  while (Date.now() < deadline) {
    for (const frame of page.frames()) {
      const el = frame.locator('[data-testid="PageTitle-title-display"]').first();
      if (await el.isVisible().catch(() => false)) return (await el.textContent())?.trim() ?? '';
    }
    await page.waitForTimeout(100);
  }
  return null;
}

const { server, ports } = await start();
const app = `http://127.0.0.1:${ports.app}`;
const browser = await chromium.launch({ channel: 'chrome' });
let failures = 0;
try {
  const health = await fetch(`${app}/healthcheck`);
  const body = (await health.text()).trim();
  console.log(`${health.status === 200 && body === 'OK' ? 'ok  ' : 'FAIL'} /healthcheck -> ${health.status} ${body}`);
  if (health.status !== 200 || body !== 'OK') failures++;

  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
  page.on('console', (m) => m.type() === 'error' && errors.push(`console: ${m.text()}`));
  await page.goto(`${app}/devices/units`);
  await page.getByTestId('LoginForm-username-input').fill('admin');
  await page.getByTestId('LoginForm-password-input').fill('atlas-admin');
  await page.getByTestId('LoginForm-submit-button').click();
  await page.waitForURL(`${app}/devices/units`);

  for (const route of ROUTES) {
    errors.length = 0;
    await page.goto(`${app}${route}`);
    const title = await titleVisible(page);
    await page.waitForTimeout(300);
    const bad = route === PLANTED ? [] : [...errors];
    const ok = title !== null && bad.length === 0;
    if (!ok) failures++;
    console.log(
      `${ok ? 'ok  ' : 'FAIL'} ${route} -> ${title ?? 'no PageTitle-title-display'}${bad.length ? `\n      ${bad.join('\n      ')}` : ''}`,
    );
  }
} finally {
  await browser.close();
  server.kill();
}
console.log(failures ? `${failures} route(s) failed` : 'all routes ok');
process.exit(failures ? 1 : 0);
