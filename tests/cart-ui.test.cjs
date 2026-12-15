'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {once} = require('node:events');
const {openSession} = require('../edi.cjs');

async function startWorkbench(t) {
  const child = spawn('python', ['-B', '-X', 'utf8', 'workbench.py', '--demo', '--no-browser'], {
    cwd: require('node:path').resolve(__dirname, '..'),
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'inherit'],
  });
  t.after(() => child.kill());
  const [line] = await Promise.race([
    once(child.stdout, 'data'),
    once(child, 'exit').then(() => { throw Error('演练工作台启动失败'); }),
  ]);
  return line.toString().match(/http:\/\/127\.0\.0\.1:\d+\//)[0];
}

async function capture(page, name) {
  if (process.env.CART_UI_SHOTS) {
    await page.screenshot({path: 'output/' + name + '.png'});
  }
}

test('无手机浏览器演练：组合装、暂停续跑、跨店、重置及重复加购保护',
  {skip: !process.env.EDI_FIXTURE, timeout: 55000}, async t => {
    const url = await startWorkbench(t);
    await openSession(true, async page => {
      page.setDefaultTimeout(5000);
      await page.setViewportSize({width:1250, height:825});
      const errors = [];
      const steps = [];
      page.on('pageerror', e => errors.push(e.message));
      page.on('request', req => {
        const address = new URL(req.url());
        if (address.origin !== new URL(url).origin) errors.push('离线演练发起了外部请求');
        if (req.method() === 'POST') {
          if (address.pathname === '/cart/step') steps.push(req.postDataJSON().row);
          if (req.postDataJSON().mode === 'usb') errors.push('演练进入了手机模式');
        }
      });
      const click = label => page.getByRole('button', {name:label,exact:true}).click();
      const dialog = page.locator('#cartDialog');
      const row = n => page.locator('#purchase-' + n);
      const dismiss = () => page.locator('#cartCancel').click();
      const run = () => click('加入模拟购物车');
      const preview = async () => {
        await page.locator('#cartBatch').click();
        await click('演练搜索与比价');
        await page.locator('#cartStatus').filter({hasText:'默认跳过'}).waitFor();
      };
      await page.goto(url);
      await page.locator('#items tr').first().waitFor();
      assert.equal(await page.locator('#download').isVisible(), false);
      assert.equal(await page.locator('#items tr').count(), 4);
      await capture(page,'cart-list');
      await preview();
      assert.equal(await row(2).locator('input:checked').count(), 1);
      assert.match(await row(3).locator('.cartOption:has(:checked)').innerText(), /13\.00/);
      assert.equal(await row(4).locator('input:checked').inputValue(), '');
      assert.match(await row(5).innerText(), /整包/);
      const firstRadio=dialog.locator('input[type=radio]').first();
      assert.ok((await firstRadio.boundingBox()).width < 30);
      await row(2).locator('.cartOption').filter({hasText:'10斤'}).click();
      assert.match(await page.locator('#cartTotal').innerText(), /40\.80/);
      await capture(page,'cart-choices');

      // Stop as the first response is in transit. The next tap must wait for a new preview.
      let resume;
      const gate = new Promise(resolve => {resume = resolve;});
      let firstResponse;
      const waiting = new Promise(resolve => {firstResponse = resolve;});
      await page.route('**/cart/step', async route => {
        const response = await route.fetch();
        firstResponse();
        await gate;
        await route.fulfill({response});
      }, {times:1});
      await run();
      await waiting;
      await click('暂停');
      resume();
      await page.locator('#cartStatus').filter({hasText:'已暂停'}).waitFor();
      assert.deepEqual(steps, [2]);
      await dismiss();

      await preview();
      assert.match(await row(2).innerText(), /未完成/);
      assert.match(await page.locator('#cartTotal').innerText(), /22\.30/);
      await run();
      await page.locator('#cartStatus').filter({hasText:'本轮结束'}).waitFor();
      assert.deepEqual(steps, [2,2,3]);
      assert.match(await row(2).innerText(), /10斤.*1 \/ 1.*5斤.*1 \/ 1/s);
      await capture(page,'cart-receipt');
      await dismiss();
      await preview();
      assert.match(await row(2).innerText(), /已处理过/);
      assert.match(await row(3).innerText(), /已处理过/);
      await dismiss();
      await page.getByRole('button',{name:/示例西店/}).click();
      await page.locator('#items [data-cart]').first().click();
      await click('演练搜索与比价');
      await run();
      await page.locator('#cartStatus').filter({hasText:'本轮结束'}).waitFor();
      assert.deepEqual(steps,[2,2,3,6,6]);
      await dismiss();

      await click('重置演练');
      await page.locator('#items [data-cart="2"]').waitFor();
      await page.setViewportSize({width:390,height:832});
      await preview();
      await capture(page,'cart-mobile');
      assert.equal(await dialog.evaluate(d => d.scrollWidth <= d.clientWidth),true);
      assert.equal(await page.locator('#cartBody').evaluate(d => d.scrollWidth <= d.clientWidth),true);
      assert.ok((await dialog.locator('.cartOption .parts').first().boundingBox()).width > 170);
      await dismiss();
      await page.locator('#search').fill('菠菜');
      assert.equal(await page.locator('#items tr').count(),1);
      await page.locator('#cartStores').click();
      await click('演练搜索与比价');
      await page.locator('#cartStatus').filter({hasText:'默认跳过'}).waitFor();
      assert.equal(await dialog.locator('article').count(),5);
      await run();
      await page.locator('#cartStatus').filter({hasText:'本轮结束'}).waitFor();
      assert.match(await row(2).innerText(),/5 \/ 5/);
      assert.match(await row(6).innerText(),/2 \/ 2/);
      assert.deepEqual(steps.slice(steps.length-8),[2,2,2,2,2,3,6,6]);
      assert.deepEqual(errors,[]);
    });
  });
