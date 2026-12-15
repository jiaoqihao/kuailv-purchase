'use strict';
const fs = require('node:fs/promises');
const path = require('node:path');
const os = require('node:os');
const base = 'https://fxghsedi.fxscm.net/cldEdi/pc/';
const ordersUrl = base + '#/main/restaurantOrders';
const loginUrl = base + '#/main/home';
class Notice extends Error {}
function check(ok, message) { if (!ok) throw new Notice(message); }
function chromium() {
  try {return require('playwright').chromium;}
  catch {
    try {return require(path.join(os.homedir(), '.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright')).chromium;}
    catch {throw new Notice('找不到 Playwright，请先安装项目依赖');}
  }
}
function assertSite(url) {
  const target = new URL(url);
  check(target.origin === new URL(base).origin && target.pathname.startsWith('/cldEdi/pc/'),
        '域名或路径不符，未提交任何登录信息');
}
async function openSession(headless, fn) {
  const browser = await chromium().launch({channel:'chrome', headless, timeout:25000});
  try {
    const context = await browser.newContext({acceptDownloads:true, locale:'zh-CN', timezoneId:'Asia/Shanghai',
      viewport: {width:1600, height:950}});
    const page = await context.newPage();
    page.setDefaultTimeout(9000);
    await fn(page);
  } finally {await browser.close();}
}
async function gotoSite(page, url) {
  assertSite(url);
  try {await page.goto(url,{waitUntil:'domcontentloaded',timeout:35000});}
  catch(e) {
    const flag = String(e.message).match(/net::(ERR_[A-Z_]+)/)?.[1] || '超时';
    throw new Notice('无法连接供应商网站，浏览器提示 ' + flag);
  }
  assertSite(page.url());
}
async function probe() {
  await openSession(true, async page=>{
    await gotoSite(page, loginUrl);
    await page.locator('input:visible').first().waitFor({timeout:15000}).catch(()=>{});
    assertSite(page.url());
    console.log('网站页面', await page.title(), '表单控件',await page.locator('input:visible').evaluateAll(
      list=>list.map(el=>[el.type,el.placeholder])
    ),'登录按钮数',await page.getByText(/^\s*登\s*录\s*$/).count());
  });
}
function status(e) {
  if (e instanceof Notice) return e.message;
  return '导出中断，请检查 Chrome、网络与网站页面是否可用';
}
if (require.main === module && process.argv[2]==='--probe') probe().catch(e=>{console.error(status(e));process.exitCode=1});
module.exports={openSession, gotoSite, loginUrl, ordersUrl, assertSite, Notice, check, status};
if (require.main===module && process.argv[2]!=='--probe') require('./portal.cjs').main();
