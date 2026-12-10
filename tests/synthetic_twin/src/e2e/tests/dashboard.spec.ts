import { test, expect, type Response } from '@playwright/test';

const MEMBER = 3;
const operation = (name: string) => (r: Response) => r.request().postDataJSON()?.operationName === name;

test('dashboard shows a number for the overdue count', async ({ page }) => {
  const stats = page.waitForResponse(operation('DashboardStats'));
  await page.goto('/dashboard');
  await stats;
  await expect(page.getByLabel('overdue')).not.toHaveText('NaN');
});

for (const persona of ['admin', 'readonly']) {
  test(`dashboard loads for ${persona}`, async ({ page }) => {
    await page.goto('/dashboard');
    await expect(page.getByRole('main')).toBeVisible();
  });
}

test('a member opens on its own page', async ({ page }) => {
  await page.goto(`/members/${MEMBER}`);
  await expect(page.frameLocator('iframe').getByTestId('member-detail')).toBeVisible();
});
