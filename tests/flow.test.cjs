'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const {once}=require('node:events');
const path=require('node:path');
const fs=require('node:fs/promises');
const os=require('node:os');
const {openSession,ordersUrl}=require('../edi.cjs');
const {offline}=require('../rehearsal.cjs');
const {ship,shipCart}=require('../shipment.cjs');

test('交互工作台仅人工付款，每日扫描时间可修改和关闭', {skip:!process.env.EDI_FIXTURE, timeout:30000},async t=>{
 const boot="import workbench as w,tempfile; temp=tempfile.TemporaryDirectory(); w.DATA=w.Path(temp.name); w.main()";
 const child=spawn('python',['-B','-X','utf8','-c',boot,'--interactive','--no-browser'],{
   windowsHide:true,cwd:path.resolve(__dirname,'..'),stdio:['ignore','pipe','inherit']
 });
 t.after(()=>child.kill());
 const [line]=await once(child.stdout,'data');
 const url=line.toString().match(/http:\/\/127\.0\.0\.1:\d+\//)[0];
 await openSession(true,async page=>{
   await page.goto(url);
   const toggle=page.getByRole('switch',{name:'定时扫描'});
   await toggle.waitFor();
   assert.equal(await page.locator('#payment,#minutes').count(),0);
   assert.equal(await page.getByText('自动付款').count(),0);
   assert.equal(await toggle.getAttribute('aria-checked'),'false');
   assert.match(await page.locator('#mode').innerText(),/人工付款/);
   const time=page.locator('#scanTime');
   assert.equal(await time.inputValue(),'20:00');
   await time.fill('18:35');
   await toggle.click();
   await page.locator('#hint').filter({hasText:'每天 18:35 扫描一次，下次执行'}).waitFor();
   await page.reload();
   await page.getByRole('switch',{checked:true}).waitFor();
   assert.equal(await time.inputValue(),'18:35');
   await time.fill('21:15');await time.press('Enter');
   await page.locator('#hint').filter({hasText:'每天 21:15'}).waitFor();
   await toggle.click();
   await page.locator('#hint').filter({hasText:'已关闭'}).waitFor();
   await page.setViewportSize({width:375,height:812});
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
 });
});

test('人工付款快照刷新后可见，确认后继续同店下一单', {skip:!process.env.EDI_FIXTURE, timeout:32000},async t=>{
 const boot=[
   "import workbench as w,tempfile",
   "from tests.test_direct import DirectTests",
   "from unittest.mock import Mock",
   "temp=tempfile.TemporaryDirectory(); w.DATA=w.Path(temp.name)",
   "w.advisor.environment_key=lambda: ''",
   "def offline(self,report):",
   "    case=DirectTests('test_each_new_order_clears_only_once')",
   "    case.setUp()",
   "    try:",
   "        self.phone=case.phone",
   "        self.session.ship=Mock()",
   "        case.store['lines'].append(dict(case.line,order_id='NEXT',row=3))",
   "        return self.process(case.plan, report)",
   "    finally: case.doCleanups()",
   "w.Pipeline.run=offline",
   "w.main()"
 ].join('\n');
 const child=spawn('python',['-B','-X','utf8','-c',boot,'--interactive','--no-browser'],{
   windowsHide:true,cwd:path.resolve(__dirname,'..'),stdio:['ignore','pipe','inherit']
 });
 t.after(()=>child.kill());
 const [line]=await once(child.stdout,'data');
 const url=line.toString().match(/http:\/\/127\.0\.0\.1:\d+\//)[0];
 await openSession(true,async page=>{
   await page.goto(url);
   await page.locator('#start').click();
   await page.locator('#orders').filter({hasText:'等上一单付款'}).waitFor({timeout:12000});
   await page.reload();
   const panel=page.locator('#manualCarts'), confirm=panel.getByRole('button',{name:'我已付款'});
   await confirm.waitFor();
   assert.match(await panel.innerText(),/加购完成，可以人工付款/);
   assert.match(await panel.innerText(),/EXAMPLE/);
   assert.match(await panel.innerText(),/5\.23/);
   await page.setViewportSize({width:375,height:812});
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
   assert.equal(await page.locator('#orders .remove-record').count(),1);
   page.once('dialog',d=>d.dismiss());
   await confirm.click();
   assert.match(await panel.innerText(),/EXAMPLE/);
   page.once('dialog',d=>d.accept());
   await confirm.click();
   await panel.filter({hasText:'NEXT'}).waitFor({timeout:10000});
   await page.locator('#message').filter({hasText:'发货完成 2 单'}).waitFor();
   assert.match(await page.locator('#orders').innerText(),/人工确认已付/);
   page.once('dialog',d=>d.accept());
   await confirm.click();
   await panel.waitFor({state:'hidden'});
   await page.reload();
   await page.locator('#orders .tag').nth(1).filter({hasText:'人工确认已付'}).waitFor();
   assert.equal(await panel.isVisible(),false);
 });
});

test('直接回填通路，虚拟购物车到离线平台。未付款但回填并发货，按合计反算两位单价',
 {skip:!process.env.EDI_FIXTURE,timeout:35000},async t=>{
 const {execFileSync}=require('node:child_process');
 const doc=JSON.parse(execFileSync('python',['-B','-X','utf8','-c',[
   "import json",
   "from tests.test_direct import DirectTests",
   "case=DirectTests('test_direct_cart_verification_and_no_duplicate')",
   "case.setUp()",
   "case.test_nearest_outside_window_and_roundtrip()",
   "print(json.dumps(case.pipe.session.ship.call_args.args[0]))",
   "case.doCleanups()"].join('\n')],{windowsHide:true,encoding:'utf8'}));
 const dir=await fs.mkdtemp(path.join(os.tmpdir(),'kuailv-direct-'));
 await fs.writeFile(path.join(dir,'example.xlsx'),'fixture');
 t.after(async()=>{await fs.unlink(path.join(dir,'example.xlsx'));await fs.rmdir(dir)});
 const {page,browser}=await offline(true,{day:doc.day,dir});
 t.after(()=>browser.close());
 await page.goto(ordersUrl);
 await page.evaluate(row=>{
   document.querySelector('#list tbody td:nth-child(2)').textContent=row.order;
   document.querySelector('#detail span').textContent=row.order;
   window.details=()=>{
      location.hash='/main/restaurantOrdersDetails?id=cart';
      orders.hidden=true;detail.hidden=false;
      const tr=lines.insertRow();tr.className='el-table__row';
      for(const value of ['编辑',row.code,row.name,'斤',row.ordered,row.ordered,0,0])tr.insertCell().textContent=value;
      tr.cells[0].onclick=()=>{
        if(ship.hidden)return;
        for(const idx of [5,6,7]){
         const field=document.createElement('input');field.type='number';field.value=tr.cells[idx].innerText;
         tr.cells[idx].replaceChildren(field);
         field.onchange=()=>{
          if(idx===7)tr.cells[6].firstChild.value=(+field.value/5).toFixed(2);
          else{
           const p=tr.cells[6].firstChild;p.value=Math.trunc(+p.value*100)/100;
           tr.cells[7].firstChild.value=(+p.value*5).toFixed(2);
          }
         };
        }
      };
   };
   window.finish=()=>{
     if([...lines.querySelectorAll('input')].map(i=>Number(i.value)).join(',')!=='5,1.05,5.23')return;
     ship.hidden=true;sent.hidden=false;
   };
 },{order:doc.order,...doc.lines[0]});
 await assert.rejects(ship(page,doc),/付款凭据/);
 const altered=structuredClone(doc);altered.lines[0].nearestPacks[0].count=2;
 await assert.rejects(shipCart(page,altered),/有效的商品明细/);
 await shipCart(page,doc);
 assert.equal(await page.locator('#sent').isVisible(),true);
});

test('手动与每日定时采购，隔离查询、导出、加购、确认付款和超量回填',
  {skip:!process.env.EDI_FIXTURE,timeout:65000},async t=>{
    const boot=`import workbench as w, tempfile
from datetime import datetime, timedelta
from time import monotonic
temp=tempfile.TemporaryDirectory()
w.DATA=w.Path(temp.name)
class DemoScanner(w.Scanner):
    def schedule(self, scan_time, enabled):
        if enabled:
            start=monotonic()
            self.now=lambda: datetime(2026,12,16,19,59,58)+timedelta(seconds=monotonic()-start)
        return super().schedule(scan_time, enabled)
w.Scanner=DemoScanner
w.main()`;
    const child=spawn('python',['-B','-X','utf8','-c',boot,'--rehearsal','--no-browser'],{
      windowsHide:true,cwd:path.resolve(__dirname,'..'),stdio:['ignore','pipe','inherit']
    });
    t.after(()=>child.kill());
    const [line]=await once(child.stdout,'data');
    const url=line.toString().match(/http:\/\/127\.0\.0\.1:\d+\//)[0];
    await openSession(true,async page=>{
      const errors=[];
      page.on('pageerror',e=>errors.push(e.message));
      await page.setViewportSize({width:375,height:812});
      await page.goto(url);
      const mode=page.getByRole('switch');
      await mode.waitFor();
      assert.equal(await mode.getAttribute('aria-checked'),'false');
      assert.equal(await page.locator('input:visible').count(),1);
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
      const start=page.getByRole('button',{name:'立即采购'});
      const done=page.locator('#message').filter({hasText:'已核验付款并发货 1 单'});
      await start.click();
      await page.locator('#confirm').waitFor({timeout:25000});
      assert.equal(await page.locator('#payment').count(),0);
      await page.locator('#orders').filter({hasText:'等待人工确认'}).waitFor();
      assert.match(await page.locator('#orders').innerText(),/SIM001/);
      assert.match(await page.locator('#bill').innerText(),/24.96/);
      await page.locator('#confirm').click();
      await done.waitFor({timeout:25000});
      for(const text of ['订货日期','多 1斤','3斤 × 2','24.96 元','运费 2.5 元','发货状态']){
        assert.ok((await page.locator('#history').innerText()).includes(text));
      }
      await mode.click();
      await page.getByRole('switch',{checked:true}).waitFor();
      await page.locator('#time').filter({hasText:'定时'}).waitFor({timeout:12000});
      await mode.click();
      await page.locator('#confirm').click({timeout:25000});
      await page.locator('#hint').filter({hasText:'关闭'}).waitFor();
      await done.waitFor({timeout:25000});
      assert.equal(await page.locator('.step.past').count(),5);
      await page.reload();
      await page.locator('#archive').filter({hasText:'模拟付款与回填完成'}).waitFor();
      await page.locator('#orders summary').click();
      assert.match(await page.locator('#orders').innerText(),/含税单价 1.66/);
      const archived=page.locator('#archive .remove-record').first();
      page.once('dialog',d=>d.dismiss());
      await archived.click();
      assert.ok(await archived.isVisible());
      page.once('dialog',d=>d.accept());
      await archived.click();
      await page.locator('#archive .remove-record').waitFor({state:'detached'});
      assert.equal(await page.locator('#orders .remove-record').count(),1);
      await page.reload();
      await page.locator('#orders .remove-record').waitFor();
      assert.equal(await page.locator('#archive .remove-record').count(),0);
      assert.deepEqual(errors,[]);
    });
  });

test('网页拒绝超发时暂停，不能把 6 斤悄悄改回 5 斤后发货',
  {skip:!process.env.EDI_FIXTURE,timeout:20000},async t=>{
    const dir=await fs.mkdtemp(path.join(os.tmpdir(),'kuailv-limit-'));
    const day='2026-12-16';
    await fs.writeFile(path.join(dir,'example.xlsx'),'fixture');
    t.after(async()=>{await fs.unlink(path.join(dir,'example.xlsx'));await fs.rmdir(dir)});
    const {page,browser}=await offline(true,{day,dir});
    t.after(()=>browser.close());
    await page.goto(ordersUrl);
    await page.evaluate(()=>document.addEventListener('change',e=>{
      if(e.target.closest('td')?.cellIndex===5)e.target.value=Math.min(+e.target.value,5);
    },true));
    const doc={order:'SIM001',paid:true,receipt:'mock',day,lines:[
      {code:'001',name:'小白菜',unit:'斤',ordered:'5',qty:'6',price:'1.66',amount:'9.96'},
      {code:'002',name:'番茄',unit:'斤',ordered:'5',qty:'5',price:'2.60',amount:'13'}
    ]};
    await assert.rejects(ship(page,doc),/未接受超出/);
    assert.equal(await page.locator('#sent').isVisible(),false);
    assert.equal(await page.locator('#ship').isVisible(),true);
  });
