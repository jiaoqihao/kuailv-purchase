'use strict';
const {assertSite,check,ordersUrl,Notice}=require('./edi.cjs');
const fs=require('node:fs/promises');
const path=require('node:path');
const {setTimeout:pause}=require('node:timers/promises');
function pageIsOrders(page){
  assertSite(page.url());
  check(new URL(page.url()).hash.split('?')[0]===new URL(ordersUrl).hash,'当前不在餐企订单页，已停止');
}
function iso(value){
  const m=/^(\d{4})\s*[-年/]\s*(\d{1,2})\s*[-月/]\s*(\d{1,2})\s*日?(?:\s+\d\d:\d\d(?::\d\d)?)?$/.exec(value.trim());
  return m ? m[1]+'-'+m[2].padStart(2,'0')+'-'+m[3].padStart(2,'0') : '';
}
async function filters(page,day,edit=false,state='未处理'){
  pageIsOrders(page);
  const select=page.locator('input.el-input__inner[placeholder="请选择"]:visible');
  for(const [i,value] of [state,'订货日期'].entries()){
    const field=select.nth(i);
    if(edit && await field.inputValue()!==value){
      await field.click();
      await page.locator('.el-select-dropdown:visible').getByText(value,{exact:true}).click();
    }
    check(await field.inputValue()===value,'请检查订单状态和日期类型');
  }
  for (const prompt of ['请输入订货企业','请输入订货机构','请输入收货机构','请输入订单编号']){
    const field=page.getByPlaceholder(prompt,{exact:true});
    if(edit && await field.inputValue()) await field.fill('');
    check((await field.inputValue()).trim()==='','网页保留了其他筛选条件，已暂停');
  }
  const start=page.getByPlaceholder('开始日期',{exact:true}), end=page.getByPlaceholder('结束日期',{exact:true});
  if(edit && (iso(await start.inputValue())!==day||iso(await end.inputValue())!==day)){
    await start.click();
    const panel=page.locator('.el-date-range-picker:visible');
    const left=panel.locator('.el-date-range-picker__content.is-left');
    const [year,month,number]=day.split('-').map(Number);
    const header=left.locator('.el-date-range-picker__header');
    for(let i=0;i<=36;i++){
      const title=(await header.innerText()).replace(/\s/g,'');
      const shown=/^(\d{4})年0?(\d{1,2})月$/.exec(title);
      check(shown,'无法确认商龙日历月份');
      const diff=(year-Number(shown[1]))*12+month-Number(shown[2]);
      if(!diff)break;
      check(i<36 && Math.abs(diff)<=36,'无法定位原订货月份');
      const control=header.locator(diff<0?'.el-icon-arrow-left':'.el-icon-arrow-right');
      check(await control.count()===1,'无法确认切换日历月份的控件');
      await control.click();
    }
    const cell=left.locator('td.available:not(.prev-month):not(.next-month):not(.disabled)').filter({hasText:new RegExp('^\\s*'+number+'\\s*$')});
    await cell.click();await cell.click();
    await panel.waitFor({state:'hidden'});
  }
  check(iso(await start.inputValue())===day && iso(await end.inputValue())===day,'网页日期未锁定为原订货日，已取消导出');
}
function parseGrid({headers,rows,total,current},day,number,want='未处理'){
  const fields=['订单单号','订货日期','订单状态'].map(label=>{
    check(headers.filter(x=>x===label).length===1,'餐企订单表头变化，无法核对订单号、订货日期和状态');
    return headers.indexOf(label);
  });
  check(Number.isInteger(total)&&total>=0&&current===number,'无法核对订单总数或当前页码');
  check((total===0)===(rows.length===0)&&rows.length<=total,'订单行数与分页信息不符');
  const ids=rows.map(({values})=>{
    const [id,date,state]=fields.map(i=>values[i]||'');
    check(id && iso(date)===day && state && (want==='全部'||state===want),
      '网页出现缺少单号、日期或状态不符的订单，已停止');
    return id;
  });
  check(ids.length===new Set(ids).size,'同一页出现重复订单号，已停止');
  return {ids,total};
}
async function grid(page){
  const table=page.locator('.el-table:visible').filter({has:page.locator('th').filter({hasText:'订单单号'})});
  const headers=(await table.locator('.el-table__header-wrapper th:not(.gutter)').allInnerTexts()).map(x=>x.trim());
  const tr=table.locator('.el-table__body-wrapper tbody tr.el-table__row');
  const rows=await tr.evaluateAll(els=>els.map(row=>({
    values:Array.from(row.cells,c=>c.innerText.trim()),
    selected:!!(row.querySelector('.el-table-column--selection')||row.cells[0])?.querySelector(
      'input[type=checkbox]:checked,.el-checkbox.is-checked,.el-checkbox__input.is-checked,[role=checkbox][aria-checked=true]')
  })));
  const pager=page.locator('.el-pagination:visible');
  const totalText=await pager.locator('.el-pagination__total').innerText();
  const match=/共\s*(\d+)\s*条/.exec(totalText);
  const current=Number((await pager.locator('.el-pager .active').first().innerText()).trim());
  return {headers,rows,total:match?Number(match[1]):NaN,current,table,tr,pager};
}
async function waitGrid(page,day,number,want='未处理'){
  await page.waitForLoadState('networkidle',{timeout:7000}).catch(()=>{});
  let last='',stable=0,issue;
  for(let i=0;i<25;i++){
    await pause(200);
    pageIsOrders(page);
    if(await page.locator('.el-loading-mask:visible').count()){stable=0;continue;}
    try{
      const data=await grid(page);
      const info=parseGrid(data,day,number,want);
      const key=JSON.stringify(info);
      stable=key===last?stable+1:0;last=key;
      if(stable>=(info.total===0?6:2))return {...data,...info};
    }catch(e){
      if(!(e instanceof Notice))throw e;
      issue=e;stable=0;
    }
  }
  throw issue||new Notice('查询结果尚未稳定，请稍后重试');
}
async function checkedGrid(page,view,day,number,want='未处理'){
  pageIsOrders(page);
  await filters(page,day,false,want);
  const current=await grid(page);
  const now=parseGrid(current,day,number,want);
  check(now.total===view.total && JSON.stringify(now.ids)===JSON.stringify(view.ids),
    '第'+number+'页的订单数量、顺序或单号已改变，未导出，请重新查询');
  return current;
}
async function selectRows(page,view,day,number,selected,want='未处理'){
  let data=await checkedGrid(page,view,day,number,want);
  const done=()=>data.rows.every(row=>row.selected===selected);
  if(!done() && data.rows.every(row=>row.selected!==selected)){
    const head=data.table.locator('.el-table__header-wrapper th .el-checkbox:visible');
    if(await head.count()===1)await head.click();
  }
  // Element 表头全选有防抖。等待列表稳定后，仅补点仍缺失的行。
  for(let i=0;i<10&&!done();i++){
    await pause(120);
    data=await checkedGrid(page,view,day,number,want);
  }
  if(!done()){
    for(let i=0;i<data.rows.length;i++){
      if(data.rows[i].selected===selected)continue;
      const row=data.tr.nth(i), column=row.locator('td.el-table-column--selection');
      const cell=await column.count()?column:row.locator('td:first-child');
      const label=cell.locator('label.el-checkbox:visible,[role=checkbox]:visible').first();
      const target=await label.count()?label:cell.locator('input[type=checkbox]:visible');
      check(await target.count()===1 && await target.isEnabled(),
        '第'+number+'页第'+(i+1)+'行无法勾选，请检查是否禁用');
      await target.click();
      for(let k=0;k<10;k++){
        await pause(100);
        data=await checkedGrid(page,view,day,number,want);
        if(data.rows[i].selected===selected)break;
      }
      check(data.rows[i].selected===selected,'第'+number+'页第'+(i+1)+'行勾选状态未更新，已停止');
    }
  }
  await pause(180);
  data=await checkedGrid(page,view,day,number,want);
  check(done(),'第'+number+'页勾选状态未稳定，已停止');
}
async function exportOne(page,view,day,number,directory,want='未处理'){
  const {ids}=view;
  await selectRows(page,view,day,number,true,want);
  pageIsOrders(page);
  await page.getByText('导出',{exact:true}).click();
  const modal=page.locator('.el-message-box:visible,.el-dialog:visible').filter({hasText:/是否确定导出所选单据[?？]?/});
  await modal.waitFor({state:'visible'});
  const ok=modal.getByRole('button',{name:'确定',exact:true});
  pageIsOrders(page);
  const confirmed=await checkedGrid(page,view,day,number,want);
  check(confirmed.rows.every(row=>row.selected),'确认导出前勾选发生变化，已停止');
  const [download]=await Promise.all([page.waitForEvent('download',{timeout:45000}),ok.click()]);
  check(/\.xlsx$/i.test(download.suggestedFilename()),'导出结果并非 Excel 清单');
  const file='batch-'+number+'.xlsx';
  await download.saveAs(path.join(directory,file));
  return {file,ids};
}
async function download(page,day,directory,setStage=()=>{},want='未处理'){
  check(/^\d{4}-\d\d-\d\d$/.test(day),'订货日期格式错误');
  await filters(page,day,true,want);
  setStage('查询当天未处理订单');
  await page.getByText('查询',{exact:true}).click();
  const pages=[], seen=new Set();
  let expected;
  for(let number=1;;number++){
    setStage('核对第'+number+'页订单');
    const view=await waitGrid(page,day,number,want);
    await filters(page,day,false,want);
    if(expected===undefined)expected=view.total;
    check(view.total===expected,'导出期间订单总数发生变化，请重新下载');
    if(!expected)break;
    for(const id of view.ids){
      check(!seen.has(id),'分页之间出现重复订单，已停止');seen.add(id);
    }
    check(seen.size<=expected,'分页记录超出网页订单数');
    setStage('导出第'+number+'页勾选订单');
    pages.push(await exportOne(page,view,day,number,directory,want));
    if(seen.size===expected)break;
    const next=view.pager.locator('button.btn-next');
    check(await next.isEnabled(),'下一页不可用，未保存不完整清单');
    await selectRows(page,view,day,number,false,want);
    await next.click();
  }
  check(seen.size===expected,'订单导出未完成');
  await fs.writeFile(path.join(directory,'manifest.json'),JSON.stringify({day,pages}),{flag:'wx'});
}
module.exports={download,iso,parseGrid,filters};
