'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {iso,parseGrid,download}=require('../extract.cjs');
const {openSession,ordersUrl,assertSite}=require('../edi.cjs');
const fs=require('node:fs/promises');
const os=require('node:os');
const path=require('node:path');
const day='2026-12-15';
const headers=['订单单号','订货日期','含税金额','订单状态'];
const row=(id,date=day,state='未处理')=>({values:[id,date+' 11:13:55','0',state]});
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
