// webhook_ui_narrow_check.mjs: trang Webhook ở bề ngang điện thoại (390 px), chạy trong trình duyệt
// thật (spec §12/§15 UI).
//
//   node tools/webhook_ui_narrow_check.mjs http://127.0.0.1:7791 /tmp/shots
//
// Trước đó chạy một Naota TRÊN MÁY với thư mục trạng thái tạm và chặn mọi lời gọi ra ngoài, tạo một
// hook rồi gửi cho nó vài sự kiện (docs/webhook-platform/staging-pilot-pack.md, mục "UI check").
// Script mở trang Webhooks và cửa sổ của hook đầu tiên, chụp bốn phần (Cấu hình, Sự kiện với một sự
// kiện đang mở, Sức khoẻ, bản xem trước lần gửi thử) thành file PNG, và báo hỏng khi trang cuộn
// ngang hay ném lỗi. Nó không bao giờ bấm Gửi, Ngừng nhận, Xoá hay Xem bản thô.
import { createRequire } from 'module';

const require = createRequire(import.meta.url);
const VIEW_WIDTH = 390;
const MIN_FONT_PX = 16;

function loadPlaywright() {
  try {
    return require('playwright');
  } catch (_notLocal) {
    return require('/opt/node-tools/node_modules/playwright');
  }
}

const [, , baseArg, outArg] = process.argv;
const base = baseArg || 'http://127.0.0.1:7791';
const shotsDir = outArg || '.';
const shot = (name) => ({ path: `${shotsDir}/${name}.png` });

const playwright = loadPlaywright();
const chromiumPath = process.env.CHROMIUM_PATH || undefined;
const browser = await playwright.chromium.launch(
  chromiumPath ? { executablePath: chromiumPath } : {},
);
const page = await browser.newPage({ viewport: { width: VIEW_WIDTH, height: 900 } });
const pageErrors = [];
page.on('pageerror', (error) => pageErrors.push(error.message));

await page.goto(`${base}/`, { waitUntil: 'networkidle' });
await page.waitForFunction(() => window.NaotaNav && window.NaotaNav.go, null, { timeout: 20000 });
await page.evaluate(() => {
  document.getElementById('setupWizard')?.remove();
  window.NaotaNav.go('webhooks');
});
await page.waitForSelector('.wh-row', { timeout: 15000 });
await page.screenshot(shot('0-list'));
await page.locator('.wh-row').first().click();

const dialog = page.locator('.wh-dlg');
const openTab = (tab) => dialog.locator(`.whTab[data-tab="${tab}"]`).click();
const settle = () => page.waitForTimeout(800);

await openTab('cfg');
await dialog.screenshot(shot('1-config'));
await openTab('ev');
const eventInfo = dialog.locator('.whEvInfo');
if (await eventInfo.count()) {
  await eventInfo.first().click();
  await settle();
}
await dialog.screenshot(shot('2-events'));
await openTab('health');
await settle();
await dialog.screenshot(shot('3-health'));
await openTab('cfg');
await dialog.locator('.whTest').click();
await dialog.locator('.whTestPreview').click();
await settle();
await dialog.screenshot(shot('4-test-preview'));

const scrollWidth = await page.evaluate(() => document.documentElement.scrollWidth);
// Phần tử đang hiện, có chữ trực tiếp bên trong, mà cỡ chữ dưới ngưỡng đọc được trên điện thoại.
const tinyText = await page.evaluate((minPx) => {
  const hasOwnText = (el) =>
    [...el.childNodes].some((node) => node.nodeType === 3 && node.textContent.trim());
  return [...document.querySelectorAll('#whSection *, #whModal *')]
    .filter((el) => el.offsetParent && el.childNodes.length && hasOwnText(el))
    .filter((el) => parseFloat(getComputedStyle(el).fontSize) < minPx)
    .map((el) => el.className || el.tagName)
    .slice(0, 5);
}, MIN_FONT_PX);
await browser.close();

console.log(
  `scrollWidth ${scrollWidth} (viewport ${VIEW_WIDTH}), page errors ${pageErrors.length}, text under 16px ${tinyText.length}`,
);
if (pageErrors.length) console.log('errors:', pageErrors.join(' | '));
if (tinyText.length) console.log('under 16px:', tinyText.join(', '));
const failed = scrollWidth > VIEW_WIDTH || pageErrors.length > 0 || tinyText.length > 0;
process.exit(failed ? 1 : 0);
