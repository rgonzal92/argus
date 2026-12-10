export async function loadMessages(lang: string) {
  return import(`./locales/${lang}.json`);
}
