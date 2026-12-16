'use strict';
// 只由下载器私有管道调用。回填的数量、金额来自已核验的逐行支付凭据。
const {assertSite,check,ordersUrl,Notice}=require('./edi.cjs');
const {iso}=require('./extract.cjs');

function detail(page){
  assertSite(page.url());
  check(/^#\/main\/restaurantOrdersDetails\?id=[^&]+/.test(new URL(page.url()).hash),
    '未进入餐企订单详情，已停止回填');
}
async function findOrder(page,doc){
  assertSite(page.url());
  check(new URL(page.url()).hash.split('?')[0]===new URL(ordersUrl).hash,'当前不在餐企订单页');
  const field=page.getByPlaceholder('请输入订单编号',{exact:true});
  await field.fill(doc.order);
  await page.getByText('查询',{exact:true}).click();
  const list=page.locator('.el-table:visible').filter({has:page.getByText('订单单号',{exact:true})});
  const row=list.locator('.el-table__body-wrapper tr.el-table__row').filter({has:page.getByText(doc.order,{exact:true})});
  await row.first().waitFor();
  check(await row.count()===1 && await field.inputValue()===doc.order,'找不到唯一的原始单据');
  const heads=(await list.locator('.el-table__header-wrapper th:not(.gutter)').allInnerTexts()).map(x=>x.trim());
  const cells=(await row.locator('td').allInnerTexts()).map(x=>x.trim());
  check(cells[heads.indexOf('订单单号')]===doc.order && cells[heads.indexOf('订单状态')]==='未处理'
    && iso(cells[heads.indexOf('订货日期')]||'')===doc.day,'原单状态或订货日期已变化，停止发货');
  await row.locator('td').nth(heads.indexOf('订货日期')).dblclick();
  await page.waitForURL(url=>url.hash.startsWith('#/main/restaurantOrdersDetails?'),{timeout:10000});
  detail(page);
}
async function lines(page,doc){
  detail(page);
  await page.getByText(doc.order,{exact:true}).filter({visible:true}).first().waitFor();
  const table=page.locator('.el-table:visible').filter({has:page.getByText('品项编号',{exact:true})});
  const rows=table.locator('.el-table__body-wrapper tbody tr.el-table__row');
  await rows.first().waitFor();
  const heads=(await table.locator('.el-table__header-wrapper th:not(.gutter)').allInnerTexts()).map(x=>x.trim());
  function index(label){
    check(heads.filter(x=>x===label).length===1,'发货明细表头缺失或重复，请核对平台版本');
    return heads.indexOf(label);
  }
  check(doc.lines.length>0 && await rows.count()===doc.lines.length,'原单与采购明细行数不一致');
  const matched=new Map();
  for(let i=0;i<doc.lines.length;i++){
    const row=rows.nth(i), cell=key=>row.locator('td').nth(index(key));
    const read=async key=>(await cell(key).innerText()).trim();
    const code=await read('品项编号');
    const item=doc.lines.find(x=>x.code===code);
    check(item && !matched.has(code) && await read('品项名称')===item.name &&
      await read('品项单位')===item.unit && Number(await read('订货数量'))===Number(item.ordered),
      '品项编号、名称、单位或订货数量与采购订单不一致');
    matched.set(code,{cell,item});
  }
  return [...matched.values()];
}
async function confirm(page,label,question,doc){
  detail(page);
  await page.getByText(label,{exact:true}).first().click();
  const modal=page.locator('.el-message-box:visible,.el-dialog:visible').filter({hasText:question});
  await modal.waitFor();
  detail(page);
  check(await page.getByText(doc.order,{exact:true}).filter({visible:true}).count()===1,'弹窗下单号变化，停止操作');
  await modal.getByRole('button',{name:'确定',exact:true}).click();
  await modal.waitFor({state:'hidden'});
}
async function verify(rows){
  for(const {cell,item} of rows){
    for(const [key,value] of [['发货数量',item.qty],['含税单价',item.price],['价税合计',item.amount]]){
      const input=cell(key).locator('input:visible');
      const actual=await input.count() ? await input.inputValue() : await cell(key).innerText();
      // 平台按合计反算并将单价显示到分。数量、价税合计仍须逐项精确相等。
      const rounded=key==='含税单价' && Number(actual)===Math.round(Math.round(Number(value)*1e6)/10000)/100;
      check(actual.trim()!=='' && (Number(actual)===Number(value)||rounded),
        key==='发货数量' && Number(item.qty)>Number(item.ordered)
          ? '平台未接受超出订货量的实际发货数量，已暂停，请人工核对采购订单'
          : '发货数量、含税单价或价税合计回读不符，未确认本次发货');
    }
  }
}
async function ship(page,doc){
  check(doc.paid===true && doc.receipt && !doc.basis,'缺少有效的付款凭据');
  await submit(page,doc);
}
async function shipCart(page,doc){
  check(doc.paid===false && doc.basis==='cart' && !doc.receipt && doc.total &&
    doc.lines.reduce((s,r)=>s+Math.round(Number(r.amount)*100),0)===Math.round(Number(doc.total)*100),
    '购物车明细与回填合计不符');
  await submit(page,doc);
}
function verifiedQuantity(item){
  const ordered=Number(item.ordered), qty=Number(item.qty);
  if(![ordered,qty].every(n=>Number.isFinite(n)&&n>0))return false;
  if(qty*5>=ordered*4 && qty*5<=ordered*6)return true;
  const packs=item.nearestPacks;
  return Array.isArray(packs) && packs.length>0 &&
    packs.every(p=>Number.isInteger(p.count)&&p.count>0&&Number(p.size)>0) &&
    Math.abs(packs.reduce((n,p)=>n+Number(p.size)*p.count,0)-qty)<1e-9;
}
async function submit(page,doc){
  check(doc.lines.length && doc.lines.every(x=>verifiedQuantity(x) &&
    Number(x.amount)>0 && Number(x.price)>0 && Math.round(Number(x.price)*Number(x.qty)*100)===Math.round(Number(x.amount)*100)),
    '缺少有效的商品明细，不能发货');
  await findOrder(page,doc);
  await fillOrder(page,doc);
  await sendOrder(page,doc);
}
async function fillOrder(page,doc){
  await lines(page,doc);
  if(await page.getByText('同意',{exact:true}).filter({visible:true}).count()){
    await confirm(page,'同意',/是否同意此单据[?？]/,doc);
  }
  await page.getByText('发货',{exact:true}).first().waitFor();
  for(const {cell,item} of await lines(page,doc)){
    if(!await cell('发货数量').locator('input').count()) await cell('编辑状态').click();
    for(const [key,value] of [['发货数量',item.qty],['含税单价',item.price]]){
      detail(page);
      const field=cell(key).locator('input:visible');
      if(!await field.count()){
        await cell(key).click();
        if(!await field.count())await cell(key).dblclick();
        if(!await field.count())await cell('编辑状态').locator('i:visible').click();
      }
      await field.waitFor({timeout:2500});
      await field.click();
      await field.selectText();
      await field.pressSequentially(value,{delay:95});
      await field.press('Tab');
      await page.getByText(doc.order,{exact:true}).filter({visible:true}).click();
      await page.waitForTimeout(400);
    }
    const amount=cell('价税合计').locator('input:visible');
    const quantity=cell('发货数量').locator('input:visible');
    if(await quantity.count() && Number(await quantity.inputValue())===Number(item.qty) &&
       await amount.count() && await amount.isEditable() && Number(await amount.inputValue())!==Number(item.amount)){
      await amount.click();
      await amount.selectText();
      await amount.pressSequentially(item.amount,{delay:95});
      await amount.press('Tab');
      await page.waitForTimeout(400);
    }
    await verify([{cell,item}]);
  }
  await verify(await lines(page,doc));
}
async function sendOrder(page,doc){
  await verify(await lines(page,doc));
  await confirm(page,'发货',/是否确定发货[?？]/,doc);
  await page.getByText('取消发货',{exact:true}).first().waitFor();
  await verify(await lines(page,doc));
}
module.exports={ship,shipCart};
