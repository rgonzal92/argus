import { test, expect } from '@playwright/test';

test.describe('catalog', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/catalog');
  });

  test('lists the items', async ({ page }) => {
    await expect(page.getByTestId('catalog-list')).toBeVisible();
    await expect(page.getByTestId('open-item').first()).toHaveAttribute('href', /\/catalog\/items\/\d+$/);
  });

  test('reserves an item from its page', async ({ page }) => {
    await page.goto('/catalog/items/1');
    const reserved = page.waitForResponse((r) => r.request().postDataJSON()?.operationName === 'ReserveItem');
    await page.locator('[data-testid="reserve-btn"]').click();
    await page.getByTestId('confirm-reserve').click();
    expect((await reserved).ok()).toBeTruthy();
  });
});
