import { test, expect } from '@playwright/test';
import { UnitsListPage } from '../pom/UnitsListPage';

test.describe('units', () => {
  test.beforeEach(async ({ page }) => {
    await new UnitsListPage(page).goto();
  });

  test('lists the units', async ({ page }) => {
    const units = new UnitsListPage(page);
    await expect(units.title()).toHaveText('Units');
    await expect(units.statusChip('TEST-UNIT-01')).toBeVisible();
  });

  test('schedules a check from a unit page', async ({ page }) => {
    await page.goto('/devices/units/TEST-UNIT-01/overview');
    const frame = page.frameLocator('#module-main');
    const created = page.waitForResponse((r) => r.request().postDataJSON()?.operationName === 'CreateUnitCheck');
    await frame.locator('[data-testid="UnitOverview-scheduleCheck-button"]').click();
    await frame.getByTestId('ConfirmCheckDialog-confirm-button').click();
    expect((await created).ok()).toBeTruthy();
  });
});
