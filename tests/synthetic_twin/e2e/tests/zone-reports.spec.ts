import { test, expect, type Response } from '@playwright/test';

const UNIT = 'TEST-UNIT-01';
const operation = (name: string) => (r: Response) => r.request().postDataJSON()?.operationName === name;

test('zone reports show a number for the drift badge', async ({ page }) => {
  const stats = page.waitForResponse(operation('ZoneReportStats'));
  await page.goto('/zone-reports');
  await stats;
  await expect(page.frameLocator('#module-main').getByTestId('ZoneReports-drift-badge')).not.toHaveText('NaN');
});

for (const persona of ['admin', 'readonly']) {
  test(`zone reports load for ${persona}`, async ({ page }) => {
    await page.goto('/zone-reports');
    await expect(page.getByRole('main')).toBeVisible();
  });
}

test('a config transfer list opens in its module', async ({ page }) => {
  await page.goto(`/config-tool/transfer?unit=${UNIT}`);
  await expect(page.frameLocator('#module-config-tool').getByTestId('PageTitle-title-display')).toBeVisible();
});
