'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {iso,parseGrid,download}=require('../extract.cjs');
const {openSession,launchSession,loginUrl,ordersUrl,assertSite}=require('../edi.cjs');
const {serve}=require('../portal.cjs');
const {PassThrough}=require('node:stream');
const {once}=require('node:events');
const fs=require('node:fs/promises');
const os=require('node:os');
const path=require('node:path');
const day='2026-12-15';
const headers=['订单单号','订货日期','含税金额','订单状态'];
const row=(id,date=day,state='未处理')=>({values:[id,date+' 11:13:55','0',state]});
test('直接进入 HTTPS 登录页，禁止降级到 HTTP 登录',()=>{
  assert.equal(loginUrl,'https://fxghsedi.fxscm.net/cldEdi/pc/#/login');
  assertSite(loginUrl);
  assert.throws(()=>assertSite(loginUrl.replace('https:', 'http:')), /HTTPS/);
});
test('限定供应商域名和加密连接',()=>{
  assertSite(ordersUrl);
  for (const url of ['https://fxghsedi.fxscm.net.invalid/cldEdi/pc/','http://fxghsedi.fxscm.net/cldEdi/pc/','https://fxghsedi.fxscm.net/login']){
    assert.throws(()=>assertSite(url));
  }
});
test('可解析日期和时间，保留零金额行，拒绝错日、错状态和重复订单',()=>{
  assert.equal(iso('2026 年 12 月 15 日'),day);
  assert.equal(iso(day+' 13:45:00'),day);
  const read=rows=>parseGrid({headers,rows,total:rows.length,current:1},day,1);
  assert.deepEqual(read([row('0001')]).ids,['0001']);
  assert.throws(()=>read([row('0001','2026-12-14')]));
  assert.throws(()=>read([row('0001',day,'已确认')]));
  assert.throws(()=>read([row('0001'),row('0001')]));
});
test('全状态只读导出覆盖待发货，仍要求日期、单号和可读状态',()=>{
  const read=rows=>parseGrid({headers,rows,total:rows.length,current:1},day,1,'全部');
  assert.deepEqual(read([row('0001'),row('0002',day,'待发货'),row('0003',day,'已发货')]).ids,['0001','0002','0003']);
  assert.throws(()=>read([row('0002',day,'')]));
  assert.throws(()=>read([row('0002','2026-12-14','待发货')]));
});
const fixture=`<!doctype html><meta charset="utf-8">
<input class="el-input__inner" placeholder="请选择" value="未处理">
<input class="el-input__inner" placeholder="请选择" value="订货日期">
<input placeholder="开始日期" value="2026 年 12 月 01 日" onclick="picker.hidden=false">
<input placeholder="结束日期" value="2026 年 12 月 31 日">
<input placeholder="请输入订货企业"><input placeholder="请输入订货机构">
<input placeholder="请输入收货机构"><input placeholder="请输入订单编号">
<div id="picker" class="el-date-range-picker" hidden>
<div class="el-date-range-picker__content is-left"><div class="el-date-range-picker__header">2026 年 12 月</div>
<table><tr><td class="available" onclick="pick()">15</td></tr></table></div></div>
<button onclick="show(1)">查询</button><button onclick="promptBox.hidden=false">导出</button>
<button onclick="throw Error('wrong export')">订货数据导出</button>
<div class="el-table"><div class="el-table__header-wrapper"><table><tr>
<th><label class="el-checkbox"><input type="checkbox" id="all" onchange="for (const cb of records.querySelectorAll('input')) cb.checked=this.checked"></label></th>
<th>订单单号</th><th>订货日期</th><th>含税金额</th><th>订单状态</th></tr></table></div>
<div class="el-table__body-wrapper"><table><tbody id="records"></tbody></table></div></div>
<div class="el-pagination"><span class="el-pagination__total">共 3 条</span><span class="el-pager"><span class="active" id="pageNo">1</span></span>
<button class="btn-next" onclick="show(2)">下一页</button></div>
<div class="el-message-box" hidden id="promptBox"><p>是否确定导出所选单据?</p><button onclick="save()">确定</button></div>
<script>
let clicks=0;
function pick(){if(++clicks===2){document.querySelector('[placeholder=开始日期]').value=document.querySelector('[placeholder=结束日期]').value='2026 年 12 月 15 日';picker.hidden=true}}
function show(n){
 document.getElementById('all').checked=false;pageNo.textContent=n;
 records.innerHTML=(n===1?['A','B']:['C']).map(id=>'<tr class="el-table__row"><td><input type="checkbox"></td><td>'+id+'</td><td>2026-12-15 01:19:00</td><td>0</td><td>未处理</td></tr>').join('');
}
function save(){
 promptBox.hidden=true;
 const ids=[...records.querySelectorAll('tr')].filter(tr=>tr.querySelector('input').checked).map(tr=>tr.cells[1].textContent);
 const file=document.createElement('a');file.href=URL.createObjectURL(new Blob([ids.join(',')]));file.download='test.xlsx';file.click();
}
</script>`;
test('空订单后保留窗口，第二次查询沿用首次登录，结束工作台后关闭窗口',
  {skip:!process.env.EDI_FIXTURE,timeout:35000},async t=>{
  const input=new PassThrough(), output=new PassThrough();
  const folder=await fs.mkdtemp(path.join(os.tmpdir(),'kuailv-session-'));
  const session=await launchSession(true);
  const {page}=session;
  t.after(async()=>{
    input.end();
    await session.browser.close();
    for(const name of ['first','second']){
      await fs.unlink(path.join(folder,name,'manifest.json')).catch(()=>{});
      await fs.rmdir(path.join(folder,name)).catch(()=>{});
    }
    await fs.rmdir(folder);
  });
  const body=fixture.replace('共 3 条','共 0 条').replace('onclick="show(1)"','onclick="records.innerHTML=\'\'"')
    + `<input placeholder="密码" type="password" id="pass"><button id="enter" onclick="
      sessionStorage.signedIn='yes';pass.hidden=true;this.hidden=true;location.hash='/main/home'">登录</button>
      <span>单据列表</span><script>
      if(sessionStorage.signedIn)pass.hidden=enter.hidden=true;
      </script>`;
  await page.route('**/*',r=>r.request().isNavigationRequest()?r.fulfill({contentType:'text/html; charset=utf-8',body}):r.abort());
  let launches=0;
  const worker=serve(input,output,async()=>{launches++;return {...session,background:false};});
  for(const name of ['first','second']){
    const dir=path.join(folder,name);
    await fs.mkdir(dir);
    const reply=once(output,'data');
    input.write(JSON.stringify({day,dir})+'\n');
    if(name==='first')await page.locator('#enter').click();
    assert.equal(String((await reply)[0]),'ok\n');
    assert.deepEqual(JSON.parse(await fs.readFile(path.join(dir,'manifest.json'),'utf8')),{day,pages:[]});
    assert.equal(page.isClosed(),false);
    assert.equal(page.url(),ordersUrl);
  }
  assert.equal(launches,1);
  input.end();
  await worker;
  assert.equal(page.isClosed(),true);
});
for(const [name,js,changed] of [
  ['表头延迟且只勾上首行时，补选漏掉的行', "setTimeout(()=>{records.querySelector('input').checked=this.checked},350)",false],
  ['勾选后订单单号改变时停止导出',"records.rows[0].cells[1].textContent='D'",true],
]){
  test(name,{skip:!process.env.EDI_FIXTURE},async t=>{
    const folder=await fs.mkdtemp(path.join(os.tmpdir(),'kuailv-grid-'));
    t.after(async()=>{for(const file of ['batch-1.xlsx','batch-2.xlsx','manifest.json'])await fs.unlink(path.join(folder,file)).catch(()=>{});await fs.rmdir(folder)});
    const body=fixture.replace("for (const cb of records.querySelectorAll('input')) cb.checked=this.checked",js);
    await openSession(true,async page=>{
      await page.route('**/*',route=>route.request().isNavigationRequest()?route.fulfill({contentType:'text/html; charset=utf-8',body}):route.abort());
      await page.goto(ordersUrl);
      if(changed){
        await assert.rejects(download(page,day,folder),/单号已改变/);
        assert.deepEqual(await fs.readdir(folder),[]);
      }else{
        await download(page,day,folder);
        assert.equal(await fs.readFile(path.join(folder,'batch-1.xlsx'),'utf8'),'A,B');
      }
    });
  });
}
test('模拟页面只导出选中行，跨页核对，并触发两次浏览器下载',{skip:!process.env.EDI_FIXTURE},async t=>{
  const folder=await fs.mkdtemp(path.join(os.tmpdir(),'kuailv-fixture-'));
  t.after(async()=>{for(const name of ['batch-1.xlsx','batch-2.xlsx','manifest.json'])await fs.unlink(path.join(folder,name)).catch(()=>{});await fs.rmdir(folder)});
  await openSession(true,async page=>{
    await page.route('**/*',route=>route.request().isNavigationRequest()?route.fulfill({contentType:'text/html; charset=utf-8',body:fixture}):route.abort());
    await page.goto(ordersUrl);
    await download(page,day,folder);
    const {pages}=JSON.parse(await fs.readFile(path.join(folder,'manifest.json'),'utf8'));
    assert.deepEqual(pages.map(p=>p.ids),[['A','B'],['C']]);
    for(const {file,ids} of pages)assert.equal(await fs.readFile(path.join(folder,file),'utf8'),ids.join(','));
  });
});
