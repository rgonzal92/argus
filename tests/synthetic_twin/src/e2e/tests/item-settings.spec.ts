import { test, expect } from '@playwright/test';

const ITEM = 1;

test.describe('item settings', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto(`/catalog/items/${ITEM}/settings`);
  });

  test.describe('loans/limits section', () => {
    test('saves the loan limits', async ({ page }) => {
      await page.getByTestId('settings-tree').getByRole('button', { name: 'Limits' }).click();
      const saved = page.waitForRequest((r) => r.postDataJSON()?.operationName === 'UpdateLoanLimits');
      await page.getByTestId('save-limits').click();
      expect((await saved).postDataJSON().variables.input.maxLoans).toBe(5);
    });
  });

  test.fixme('rejects a negative loan limit', async ({ page }) => {
    await page.getByRole('spinbutton', { name: 'Max loans' }).fill('-1');
    await page.getByTestId('save-limits').click();
    await expect(page.getByRole('status')).toContainText('negative');
  });
});
