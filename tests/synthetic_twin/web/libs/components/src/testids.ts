/** Spreads a `data-testid` (and optional `data-itemid`) into slot props, whose types do not list data attributes. */
export function testIds(testId: string, itemId?: string): Record<string, string> {
  return itemId === undefined ? { 'data-testid': testId } : { 'data-testid': testId, 'data-itemid': itemId };
}
