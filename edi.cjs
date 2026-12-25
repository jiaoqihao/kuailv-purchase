'use strict';
const fs = require('node:fs/promises');
const path = require('node:path');
const os = require('node:os');
const base = 'https://fxghsedi.fxscm.net/cldEdi/pc/';
const ordersUrl = base + '#/main/restaurantOrders';
// 未登录时访问首页会被网站重定向到 HTTP，直接进入 HTTPS 登录页。
const loginUrl = base + '#/login';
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
        '页面已离开供货商平台的 HTTPS 地址，助手已停止。请勿在跳转后的页面输入密码');
}
async function chromeRunning(){
  if(process.platform!=='win32')return false;
  const {execFile}=require('node:child_process');
  try{
    const program=path.join(process.env.SystemRoot,'System32','tasklist.exe');
    const {stdout}=await require('node:util').promisify(execFile)(program,
      ['/FI','IMAGENAME eq chrome.exe','/FO','CSV','/NH'],{windowsHide:true,timeout:6000});
    return /"chrome\.exe"/i.test(stdout);
  }catch{return true}
}
async function launchSession(headless,options={}) {
  // 已有的外部 Chrome 不能被 Playwright 私有管道接管，改用隔离的后台 Edge。
  const desktop=process.env.KUAILV_DESKTOP==='1';
  const running=await chromeRunning();
  const background=!!options.autoLogin || (running && !desktop);
  const config={headless:headless||background, timeout:25000};
  const channel=running?'msedge':'chrome';
  const bundled=config.headless && process.env.KUAILV_BUNDLED_CHROMIUM==='1';
  let browser;
  try {
    browser=await chromium().launch(bundled?config:{...config, channel});
  } catch(error) {
    if(bundled || !desktop || running)throw error;
    browser=await chromium().launch({...config, channel:'msedge'});
  }
  try {
    const context = await browser.newContext({acceptDownloads:true, locale:'zh-CN', timezoneId:'Asia/Shanghai',
      viewport: {width:1600, height:950}});
    const page = context.pages()[0] || await context.newPage();
    page.setDefaultTimeout(9000);
    return {browser,page,background:background||!!options.autoLogin};
  } catch (e) {await browser.close();throw e;}
}
async function openSession(headless, fn) {
  const {browser,page}=await launchSession(headless);
  try {await fn(page);} finally {await browser.close();}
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
module.exports={openSession, launchSession, gotoSite, loginUrl, ordersUrl, assertSite, Notice, check, status};
if (require.main===module && process.argv[2]!=='--probe') require('./portal.cjs').main();
