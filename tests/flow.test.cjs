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
const {ship,status,requireReceipt}=require('../shipment.cjs');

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
   assert.equal(await page.locator('#mode,#intro,#rule,#cartNotice,#hint,.hero h1').count(),0);
   const prompt=page.getByRole('textbox',{name:'智能体系统提示词'});
   assert.equal(await prompt.isVisible(),false);
   const agent=page.getByRole('button',{name:'智能体采购',exact:true});
   const program=page.getByRole('button',{name:'程序采购',exact:true});
   const automatic=page.getByRole('switch',{name:'自动采购',exact:true});
   assert.equal(await automatic.getAttribute('aria-checked'),'true');
   assert.equal(await program.getAttribute('aria-pressed'),'true');
   await agent.click();
   await prompt.waitFor();
   const original=await prompt.inputValue();
   assert.match(original,/最近买过/);
   const custom='叶菜优先小包装。\n牛奶选择常买品牌。';
   await prompt.fill(custom);
   await page.waitForResponse(r=>r.url().endsWith('/status'));
   assert.equal(await prompt.inputValue(),custom);
   await page.getByRole('button',{name:'保存提示词'}).click();
   await page.locator('#promptMsg').filter({hasText:'已保存'}).waitFor();
   await page.reload();
   await page.locator('[data-engine=agent][aria-pressed=true]').waitFor();
   assert.equal(await prompt.inputValue(),custom);
   await page.getByRole('button',{name:'恢复默认'}).click();
   assert.equal(await prompt.inputValue(),original);
   await page.getByRole('button',{name:'保存提示词'}).click();
   await page.locator('#promptMsg').filter({hasText:'已保存'}).waitFor();
   const [clockRect,modeRect]=await Promise.all([page.locator('#scanTime').boundingBox(),page.locator('#engines').boundingBox()]);
   assert.equal(modeRect.y,clockRect.y);
   assert.equal(modeRect.height,clockRect.height);
   assert.ok(modeRect.x>clockRect.x);
   const autoRect=await automatic.boundingBox();
   assert.equal(autoRect.y,modeRect.y);
   assert.ok(clockRect.x+clockRect.width<=autoRect.x);
   assert.ok(autoRect.x+autoRect.width<=modeRect.x);
   await automatic.click();
   await page.getByRole('button',{name:'读取采购需求'}).waitFor();
   assert.ok(await agent.isDisabled()&&await program.isDisabled());
   assert.equal(await prompt.isVisible(),false);
   await page.reload();
   await page.locator('#autoPurchase[aria-checked=false]').waitFor();
   await automatic.click();
   await page.getByRole('button',{name:'立即采购'}).waitFor();
   assert.equal(await agent.getAttribute('aria-pressed'),'true');
   assert.ok(await agent.isEnabled());
   await program.click();
   await page.locator('[data-engine=program][aria-pressed=true]').waitFor();
   const time=page.locator('#scanTime');
   assert.equal(await time.inputValue(),'20:00');
   await time.fill('18:35');
   await toggle.click();
   await page.locator('#schedule[aria-checked=true][title*="18:35"]').waitFor();
   await page.reload();
   await page.getByRole('switch',{name:'定时扫描',checked:true}).waitFor();
   assert.equal(await time.inputValue(),'18:35');
   await time.fill('21:15');await time.press('Enter');
   await page.locator('#schedule[title*="21:15"]').waitFor();
   await toggle.click();
   await page.locator('#schedule[aria-checked=false]').waitFor();
   await page.setViewportSize({width:375,height:812});
   const left=await automatic.boundingBox(),right=await page.locator('#engines').boundingBox();
   assert.ok(left.x+left.width<=right.x&&Math.abs(left.y-right.y)<5);
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
 });
});

test('采购运行中撤销，保留已加商品并阻止后续点击', {skip:!process.env.EDI_FIXTURE,timeout:33000},async t=>{
 const boot=[
   "import workbench as w,tempfile,time",
   "from tests.test_direct import DirectTests",
   "from purchase import cancellation",
   "temp=tempfile.TemporaryDirectory(); w.DATA=w.Path(temp.name)",
   "w.advisor.environment_key=lambda: ''",
   "def offline(self,report,*,confirmed_order=None):",
   "    case=DirectTests('test_cart_mismatch');case.setUp()",
   "    try:",
   "        case.line.update(qty='15')",
   "        self.workflow.batch_enabled=False  # 在第一份与第二份之间触发撤销",
   "        self.phone=case.phone",
   "        def observe(step,msg):",
   "            report(step,msg)",
   "            if '已加 1/' in msg:",
   "                for _ in range(300):",
   "                    if cancellation.current().requested: break",
   "                    time.sleep(.05)",
   "        result=self.process(case.plan,observe)",
   "        assert self.phone.counts=={case.winner.sku:1}",
   "        return result",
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
   await page.getByRole('button',{name:'立即采购'}).click();
   await page.locator('#message').filter({hasText:'已加 1/'}).waitFor({timeout:12000});
   const stop=page.locator('#cancelPanel').getByRole('button',{name:'撤销本次采购'});
   page.once('dialog',dialog=>dialog.accept());
   await stop.click();
   await page.locator('#message').filter({hasText:'本次采购已撤销'}).waitFor({timeout:7000});
   await page.getByRole('button',{name:'重新采购',exact:true}).waitFor();
   assert.equal(await stop.isVisible(),false);
   assert.equal(await page.locator('#manualCarts').isVisible(),false);
 });
});

test('本次人工采购只读需求，自己付款后按购买记录生成回填预览', {skip:!process.env.EDI_FIXTURE,timeout:36000},async t=>{
 const boot=[
   "import workbench as w,tempfile",
   "from tests.test_direct import DirectTests",
   "from tests.receipt_fixtures import ReceiptPhone",
   "from purchase.agent.checkpoint import task,order_source",
   "from unittest.mock import Mock",
   "temp=tempfile.TemporaryDirectory(); w.DATA=w.Path(temp.name)",
   "w.advisor.environment_key=lambda: ''",
   "def offline(self,report,*,confirmed_order=None):",
   "    case=DirectTests('test_cart_mismatch')",
   "    case.setUp()",
   "    try:",
   "        case.store['app']='演练东店'",
   "        case.line.update(name='员工餐-豆皮',qty='2',unit='斤')",
   "        self.session.ship=Mock(side_effect=AssertionError('不应发货'))",
   "        assert confirmed_order or not self.auto_purchase",
   "        if confirmed_order:",
   "            at=task(self.db,order_source(confirmed_order))['declared']",
   "            self.phone=ReceiptPhone([dict(name='豆皮',spec='250g/袋',count=2,net='12.50',listed='6.25')],at)",
   "        return self.process(case.plan,report,confirmed_order=confirmed_order)",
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
   const automatic=page.getByRole('switch',{name:'自动采购'});
   await page.getByRole('button',{name:'本次人工采购'}).click();
   const panel=page.locator('#manualCarts');
   await panel.filter({hasText:'等待人工采购及付款'}).waitFor({timeout:10000});
   const demand=panel.getByRole('table',{name:'原始采购需求'});
   assert.match(await demand.innerText(),/员工餐-豆皮/);
   assert.equal(await demand.locator('tbody td').last().innerText(),'2斤');
   assert.doesNotMatch(await panel.innerText(),/实配|加购完成|建议合计|¥/);
   assert.doesNotMatch(await page.locator('#steps').innerText(),/比价|加购/);
   assert.equal(await automatic.getAttribute('aria-checked'),'true');
   const undo=panel.getByRole('button',{name:'撤销本次采购'});
   const a=await undo.boundingBox(),b=await panel.getByRole('button',{name:'我已付款'}).boundingBox();
   assert.ok(a.x+a.width<=b.x);
   page.once('dialog',d=>d.dismiss());
   await undo.click();
   await undo.waitFor();
   page.once('dialog',d=>d.accept());
   await undo.click();
   await panel.waitFor({state:'hidden',timeout:6500});
   await page.locator('#orders .tag').filter({hasText:'已撤销'}).waitFor();
   await page.reload();
   await automatic.click();
   await page.getByRole('button',{name:'读取采购需求'}).waitFor();
   page.once('dialog',d=>d.accept());
   await page.getByRole('button',{name:'重新采购',exact:true}).click();
   await demand.waitFor({timeout:8000});
   await page.setViewportSize({width:375,height:812});
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
   await page.reload();
   page.once('dialog',d=>d.accept());
   await panel.getByRole('button',{name:'我已付款'}).click();
   await panel.getByRole('checkbox',{name:'KL99000001'}).check();
   assert.equal(await undo.count(),0);
   await panel.getByRole('button',{name:'按所选订单对账'}).click();
   await panel.getByText('商龙回填预览',{exact:true}).waitFor();
   const preview=panel.locator('.fillTable');
   assert.match(await preview.innerText(),/2斤/);
   assert.equal(await preview.locator('.different').textContent(),'1斤');
   assert.doesNotMatch(await panel.innerText(),/推荐重合|查看付款前建议|新增商品/);
   assert.equal(await panel.getByRole('button',{name:'按成交明细回填并发货'}).count(),0);
 });
});

test('声明付款只读成交记录，核对归属及发货后继续同店下一单', {skip:!process.env.EDI_FIXTURE, timeout:57000},async t=>{
 const boot=[
   "import workbench as w,tempfile",
   "from tests.test_direct import DirectTests",
   "from unittest.mock import Mock",
   "from tests.paid_fixture import sample",
   "from purchase.agent.receipt_reader import ReceiptReader",
   "def detail(self,t):",
   "    host=type('Offline',(),dict(root=w.DATA,db=self.trace.db))()",
   "    return [sample(host,t)],[]",
   "ReceiptReader.read=detail",
   "temp=tempfile.TemporaryDirectory(); w.DATA=w.Path(temp.name)",
   "w.advisor.environment_key=lambda: ''",
   "def offline(self,report,*,confirmed_order=None):",
   "    case=DirectTests('test_each_new_order_clears_only_once')",
   "    case.setUp()",
   "    try:",
   "        self.phone=case.phone",
   "        self.session.ship=Mock()",
   "        self.export_day=lambda day:case.plan",
   "        case.store['lines'].append(dict(case.line,order_id='NEXT',row=3))",
   "        if confirmed_order:",
   "            case.store['app']=case.phone.stores[0]",
   "            if self.db.execute(\"SELECT 1 FROM purchase_runs p JOIN manual_carts m ON p.source=m.source WHERE m.order_id=? AND p.stage='cart_shipped'\",(confirmed_order,)).fetchone():return 'done','已发货'",
   "        return self.process(case.plan, report,confirmed_order=confirmed_order)",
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
   await page.locator('#orders').filter({hasText:'等上一单完成对账'}).waitFor({timeout:12000});
   await page.reload();
   const panel=page.locator('#manualCarts'), confirm=panel.getByRole('button',{name:'我已付款'});
   await confirm.waitFor();
   assert.match(await panel.innerText(),/等待人工付款/);
   assert.match(await panel.innerText(),/EXAMPLE/);
   await panel.getByText('查看加购记录',{exact:true}).click();
   assert.match(await panel.getByRole('table',{name:'加购明细'}).innerText(),/5\.23/);
   assert.equal(await page.locator('#orders .orderTable>thead th').count(),6);
   await page.locator('#history .eventTable').waitFor();
   await page.setViewportSize({width:375,height:812});
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
   await page.locator('#orders .purchase-entry').nth(1).waitFor();
   assert.equal(await page.locator('#orders .remove-record').count(),0);
   page.once('dialog',d=>d.dismiss());
   await confirm.click();
   assert.match(await panel.innerText(),/EXAMPLE/);
   page.once('dialog',d=>d.accept());
   await confirm.click();
   for(const order of ['EXAMPLE','NEXT']){
    if(order==='NEXT'){
     await panel.filter({hasText:'NEXT'}).waitFor({timeout:15000});
     page.once('dialog',d=>d.accept());
     await confirm.click();
    }
    const active=panel.locator('article[data-order="'+order+'"]');
    const choose=active.getByRole('button',{name:'按所选订单对账'});
    await choose.waitFor({timeout:14000});
    assert.equal(await active.getByRole('button',{name:'按成交明细回填并发货'}).count(),0);
    if(order==='EXAMPLE'){
     assert.equal(await panel.locator('[data-order=NEXT]').count(),0);
     await page.reload();await choose.waitFor();
    }
    await active.getByRole('checkbox',{name:'KL_'+order}).check();
    await choose.click();
    await active.getByText('商龙回填预览',{exact:true}).waitFor();
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
    assert.equal(await active.locator('.fillTable tbody td').nth(3).textContent(),'¥1.046');
    await active.getByRole('button',{name:'保存分配并重新计算'}).click();
    await active.getByText('第 2 版',{exact:true}).waitFor();
    assert.equal(await active.getByRole('button',{name:'按成交明细回填并发货'}).count(),0);
    page.once('dialog',d=>d.accept());
    await active.getByRole('button',{name:'确认本版对账'}).click();
    const send=active.getByRole('button',{name:'按成交明细回填并发货'});
    await send.waitFor();
    page.once('dialog',d=>d.dismiss());
    await send.click();
    await send.waitFor();
    page.once('dialog',d=>d.accept());
    await send.click();
    await active.waitFor({state:'detached'});
   }
   await panel.waitFor({state:'hidden'});
   await page.reload();
   await page.locator('#orders .tag').filter({hasText:'成交已核实'}).first().waitFor();
   assert.equal(await panel.isVisible(),false);
   const first=page.locator('#orders .purchase-entry').filter({hasText:'EXAMPLE'}).first();
   await first.locator('.expandRecord').first().click();
   const replay=first.locator('.replay');
   for(const label of ['回填依据','采购过程','候选比价','替代原因','异常恢复','实购差异','模型费用','商品截图']){
    await replay.getByRole('button',{name:'查看'+label}).click();
    await replay.locator('h3').filter({hasText:label}).waitFor({timeout:3000});
    if(label==='回填依据')assert.match(await replay.innerText(),/KL_EXAMPLE/);
    if(label==='商品截图'){
     await replay.locator('img').waitFor({timeout:3000});
     assert.equal(await replay.locator('img').evaluate(el=>el.naturalWidth),1080);
     await replay.getByRole('combobox',{name:'按品项筛选'}).selectOption('01');
    }
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
   }
   await replay.getByRole('button',{name:'收起回放'}).click();
   assert.equal(await replay.locator('.log').isVisible(),false);
 });
});

test('离线商龙拒绝购物车明细，已付成交按合计反算平台显示单价并核实',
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
 await assert.rejects(ship(page,{...doc,basis:'cart',paid:false}),/付款凭据/);
 const altered=structuredClone(doc);altered.lines[0].allocations[0].count='2';
 await assert.rejects(ship(page,altered),/商品分配/);
 await ship(page,doc);
 assert.equal(await page.locator('#sent').isVisible(),true);
 const backToList=()=>page.evaluate(url=>{
    location.hash=new URL(url).hash;
    orders.hidden=false;detail.hidden=true;
    document.querySelector('#orders .el-input__inner').value='全部';
    document.querySelector('#list tbody td:nth-child(5)').textContent='已发货';
    window.writes=0;
    for(const target of [ship,agree,sent,confirmButton])target.onclick=()=>{window.writes++};
    window.details=()=>{
     location.hash='/main/restaurantOrdersDetails?id=readOnly';
     orders.hidden=true;detail.hidden=false;
    };
 },ordersUrl);
 await backToList();
 assert.equal(await status(page,doc),'shipped');
 assert.equal(await page.evaluate(()=>window.writes),0);
 await backToList();
 await page.locator('#lines tr td').last().locator('input').evaluate(el=>{el.value='5.22'});
 await assert.rejects(status(page,doc),/合计回读不符/);
 assert.equal(await page.evaluate(()=>window.writes),0);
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
      await page.locator('#orders .expandRecord').click();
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
    const doc={order:'SIM001',paid:true,basis:'receipt',receipt:'KL99000017',references:['KL99000017'],
     signature:'a'.repeat(64),digest:'b'.repeat(64),version:1,total:'22.96',goods:'22.96',excluded:'0',
     paidTotal:'25.46',freight:'2.5',fees:'0',day,lines:[
      {code:'001',name:'小白菜',unit:'斤',ordered:'5',qty:'6',price:'1.66',amount:'9.96'},
      {code:'002',name:'番茄',unit:'斤',ordered:'5',qty:'5',price:'2.60',amount:'13'}
    ]};
    doc.lines.forEach((x,i)=>x.allocations=[{reference:doc.receipt,item:doc.receipt+'/'+(i+1),
       name:x.name,spec:x.qty+'斤',count:'1',size:x.qty,qty:x.qty,amount:x.amount}]);
    await assert.rejects(ship(page,doc),/未接受超出/);
    assert.equal(await page.locator('#sent').isVisible(),false);
    assert.equal(await page.locator('#ship').isVisible(),true);
  });
