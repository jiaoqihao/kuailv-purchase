'use strict';
// 只由下载器私有管道调用。回填的数量、金额来自已核验的逐行支付凭据。
const {assertSite,check,ordersUrl,Notice}=require('./edi.cjs');
const {iso,filters}=require('./extract.cjs');

function detail(page){
  assertSite(page.url());
  check(/^#\/main\/restaurantOrdersDetails\?id=[^&]+/.test(new URL(page.url()).hash),
    '未进入餐企订单详情，已停止回填');
}
async function findOrder(page,doc,query=false){
  assertSite(page.url());
  check(new URL(page.url()).hash.split('?')[0]===new URL(ordersUrl).hash,'当前不在餐企订单页');
  await filters(page,doc.day,true,'全部');
  const field=page.getByPlaceholder('请输入订单编号',{exact:true});
  await field.fill(doc.order);
  await page.getByText('查询',{exact:true}).click();
  const list=page.locator('.el-table:visible').filter({has:page.getByText('订单单号',{exact:true})});
  const row=list.locator('.el-table__body-wrapper tr.el-table__row').filter({has:page.getByText(doc.order,{exact:true})});
  await row.first().waitFor();
  check(await row.count()===1 && await field.inputValue()===doc.order,'找不到唯一的原始单据');
  const heads=(await list.locator('.el-table__header-wrapper th:not(.gutter)').allInnerTexts()).map(x=>x.trim());
  const cells=(await row.locator('td').allInnerTexts()).map(x=>x.trim());
  const before=['未处理','待发货'],after=['已发货','已收货','已完成'];
  const allowed=query==='state'?[...before,...after]:query?after:before;
  check(cells[heads.indexOf('订单单号')]===doc.order
    && allowed.includes(cells[heads.indexOf('订单状态')])
    && iso(cells[heads.indexOf('订货日期')]||'')===doc.day,'原单状态或订货日期已变化，停止发货');
  const state=cells[heads.indexOf('订单状态')];
  await row.locator('td').nth(heads.indexOf('订货日期')).dblclick();
  await page.waitForURL(url=>url.hash.startsWith('#/main/restaurantOrdersDetails?'),{timeout:10000});
  detail(page);
  return state;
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
      await read('品项单位')===item.unit && fixed(await read('订货数量'))===fixed(item.ordered),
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
function fixed(value,places=6){
  const text=String(value).trim();
  const found=/^([0-9]{1,12})(?:\.([0-9]{1,12}))?$/.exec(text);
  const decimals=(found?.[2]||'').replace(/0+$/,'');
  check(found&&decimals.length<=places,'数量或金额精度无效，已停止发货');
  return BigInt(found[1]+decimals.padEnd(places,'0'));
}
const cents=v=>fixed(v,2);
const sum=(rows,fn)=>rows.reduce((total,row)=>total+fn(row),0n);
const nearest=(n,d)=>(2n*n+d)/(2n*d);
function priceShown(actual,expected){
  const value=fixed(actual), target=fixed(expected);
  if(value===target)return true;
  const digits=Math.max(2,(String(actual).trim().split('.')[1]||'').length);
  if(digits>6)return false;
  const scale=10n**BigInt(6-digits);
  // 平台反算单价时，半分可能显示相邻的较低值。数量和价税合计仍逐行精确校验。
  const tie=2n*(target%scale)===scale;
  return value===nearest(target,scale)*scale || (tie && value===target/scale*scale);
}
function requireReceipt(doc){
  check(doc?.paid===true && doc.basis==='receipt' && Array.isArray(doc.references) && doc.references.length
    && doc.references.every(v=>typeof v==='string' && /^[a-zA-Z0-9][a-zA-Z0-9_-]{5,79}$/.test(v))
    && doc.receipt===doc.references.join(',') && new Set(doc.references).size===doc.references.length
    && typeof doc.order==='string' && doc.order && iso(doc.day)===doc.day
    && [doc.signature,doc.digest].every(v=>/^[a-f0-9]{64}$/.test(v))
    && Number.isSafeInteger(doc.version) && doc.version>0,'缺少有效的付款凭据或已确认对账版本');
  check(Array.isArray(doc.lines) && doc.lines.length && new Set(doc.lines.map(x=>x.code)).size===doc.lines.length,
    '缺少有效的商品明细，不能发货');
  for(const line of doc.lines){
    const qty=fixed(line.qty), cost=cents(line.amount), price=fixed(line.price);
    if(qty===0n){
      // 未采购的原单行（人工确认对账后）只能按 0 回填，绝不能套原订货量或估价。
      check(line.code && line.name && line.unit && fixed(line.ordered)>0n && price===0n && cost===0n
        && Array.isArray(line.allocations) && line.allocations.length===0,
        '未采购行必须为零数量、零单价、零金额，且不得有成交归属');
      continue;
    }
    check(line.code && line.name && line.unit && fixed(line.ordered)>0n && qty>0n && price>0n && cost>0n
      && nearest(cost*10n**10n,qty)===price && nearest(qty*price,10n**10n)===cost,
      '成交商品的数量、含税单价与价税合计不平');
    const parts=line.allocations;
    check(Array.isArray(parts) && parts.length && new Set(parts.map(p=>p.item)).size===parts.length
      && parts.every(p=>doc.references.includes(p.reference) && p.item.startsWith(p.reference+'/')
        && /^[1-9]\d*$/.test(p.item.slice(p.reference.length+1)) && p.name && p.spec
        && fixed(p.qty)>0n && fixed(p.size)*fixed(p.count)===fixed(p.qty)*1000000n)
      && sum(parts,p=>fixed(p.qty))===qty && sum(parts,p=>cents(p.amount))===cost,
      '成交凭据与商品分配不一致，不能发货');
  }
  check(sum(doc.lines,x=>cents(x.amount))===cents(doc.total)
    && cents(doc.total)+cents(doc.excluded)===cents(doc.goods)
    && cents(doc.goods)+cents(doc.freight)+cents(doc.fees)===cents(doc.paidTotal),
    '回填金额、商品实付、运费及其他费用不平');
}
async function verify(rows){
  for(const {cell,item} of rows){
    for(const [key,value] of [['发货数量',item.qty],['含税单价',item.price],['价税合计',item.amount]]){
      const input=cell(key).locator('input:visible');
      const actual=await input.count() ? await input.inputValue() : await cell(key).innerText();
      // 缩短显示精度时，单价必须是预期单价的对应舍入值，且同一行合计必须精确到分。
      const ok=key==='含税单价'?priceShown(actual,value):
         key==='价税合计'?cents(actual)===cents(value):fixed(actual)===fixed(value);
      check(ok,key==='发货数量' && fixed(item.qty)>fixed(item.ordered)
          ? '平台未接受超出订货量的实际发货数量，已暂停，请人工核对采购订单'
          : '发货数量、含税单价或价税合计回读不符，未确认本次发货');
    }
  }
}
async function ship(page,doc){
  requireReceipt(doc);
  try {
    await findOrder(page,doc);
    await fillOrder(page,doc);
  } catch(error) {
    const message=error instanceof Notice?error.message:'预填或读回明细中断';
    throw new Notice('发货按钮未提交，'+message);
  }
  await sendOrder(page,doc);
}
async function status(page,doc){
  requireReceipt(doc);
  const state=await findOrder(page,doc,true);
  if(state==='已发货')await page.getByText('取消发货',{exact:true}).filter({visible:true}).first().waitFor();
  await verify(await lines(page,doc));
  return 'shipped';
}
async function readState(page,doc){
  requireReceipt(doc);
  const state=await findOrder(page,doc,'state');
  await lines(page,doc);
  return state;
}
async function fillOrder(page,doc){
  await lines(page,doc);
  if(await page.getByText('同意',{exact:true}).filter({visible:true}).count()){
    await confirm(page,'同意',/是否同意此单据[?？]/,doc);
  }
  await page.getByText('发货',{exact:true}).first().waitFor();
  for(const {cell,item} of await lines(page,doc)){
    if(!await cell('发货数量').locator('input').count()) await cell('编辑状态').click();
    async function editable(key,value){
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
    await editable('发货数量',item.qty);
    const amount=cell('价税合计').locator('input:visible');
    const quantity=cell('发货数量').locator('input:visible');
    if(await quantity.count() && fixed(await quantity.inputValue())===fixed(item.qty) &&
       await amount.count() && await amount.isEditable()){
      if(cents(await amount.inputValue())!==cents(item.amount))await editable('价税合计',item.amount);
      // 商龙用逐行合计反算并显示单价。保留成交实付到分，避免先舍入单价造成差额。
      try{await verify([{cell,item}]);continue;}
      catch(error){if(!(error instanceof Notice))throw error;}
    }
    await editable('含税单价',item.price);
    if(await quantity.count() && fixed(await quantity.inputValue())===fixed(item.qty) &&
       await amount.count() && await amount.isEditable() && cents(await amount.inputValue())!==cents(item.amount))
      await editable('价税合计',item.amount);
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
module.exports={ship,status,readState,requireReceipt};
