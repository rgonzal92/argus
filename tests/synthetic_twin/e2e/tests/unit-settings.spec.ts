import { test, expect } from '@playwright/test';

const UNIT = 'TEST-UNIT-01';

test.describe('unit settings', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto(`/devices/units/${UNIT}/settings`);
  });

  test.describe('airflow section', () => {
    test('saves the airflow limit', async ({ page }) => {
      const frame = page.frameLocator('#module-main');
      await frame.getByTestId('UnitSettings-edit-button').click();
      const saved = page.waitForRequest((r) => r.postDataJSON()?.operationName === 'UpdateUnitSettings');
      await frame.getByTestId('UnitSettings-save-button').click();
      expect((await saved).postDataJSON().variables.input.airflowLimit).toBe(120);
    });
  });

  test.fixme('rejects an airflow limit above 200', async ({ page }) => {
    const frame = page.frameLocator('#module-main');
    await frame.getByRole('spinbutton', { name: 'Airflow limit' }).fill('201');
    await frame.getByTestId('UnitSettings-save-button').click();
    await expect(frame.getByRole('alert')).toContainText('200');
  });
});
