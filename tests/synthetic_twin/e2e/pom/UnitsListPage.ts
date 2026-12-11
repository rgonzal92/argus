import type { FrameLocator, Page } from '@playwright/test';

/** The units list page, as seen through the shell's main-module iframe. */
export class UnitsListPage {
  readonly frame: FrameLocator;

  constructor(private readonly page: Page) {
    this.frame = page.frameLocator('#module-main');
  }

  async goto() {
    await this.page.goto('/devices/units');
  }

  title() {
    return this.frame.getByTestId('PageTitle-title-display');
  }

  filteredCount() {
    return this.frame.getByTestId('PageTitle-filteredCount-display');
  }

  async search(text: string) {
    await this.frame.getByTestId('SearchField-search-input').fill(text);
  }

  statusChip(unitId: string) {
    return this.frame.locator(`[data-testid="Status-chip"][data-itemid="${unitId}"]`);
  }
}
