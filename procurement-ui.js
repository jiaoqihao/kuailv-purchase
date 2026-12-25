// 付款前采购建议与成交对账分开呈现。所有来自页面、模型和用户的文字通过 textContent 展示。
async function detailRequest(action,data){
 const reading=['status','records','stores','purchase-trace','replay-screen','candidates'].includes(action);
 const model=action==='deepseek'&&data.op==='test'||action==='review-line'&&data.op==='reselect';
 const controller=new AbortController();
 const timer=setTimeout(()=>controller.abort(),model?150000:reading?12000:25000);
 try{
  const response=await fetch('/'+action,{method:'POST',signal:controller.signal,
   headers:{'X-Desk':init.token,'Content-Type':'application/json'},body:JSON.stringify(data)});
  if(response.status===403)throw Error('工作台已重启，请刷新网页');
  const result=await response.json();
  if(!response.ok)throw Error(result.error||'操作未完成，请核对当前状态');
  return result;
 }catch(error){
  if(controller.signal.aborted||error instanceof TypeError||error instanceof SyntaxError){
   const problem=controller.signal.aborted?'请求超时':'连接中断或响应不完整';
   throw Error(problem+(reading?'，请检查工作台连接。':model&&action==='deepseek'?'，请检查模型连接。':
    '，操作结果待核实。请先查看订单最新状态，勿重复提交。'));
  }
  throw error;
 }finally{clearTimeout(timer)}
}
function buttonFor(text,run,kind=''){
 const button=tag('button',text,kind);
 button.type='button';
 button.onclick=async()=>{
  if(button.disabled)return;
  button.disabled=true;
  try{await run(button)}
  catch(e){
   const msg=e.message||'操作未完成，请刷新核对';
   $('message').textContent=msg;$('message').className='warn';
   const parent=button.closest('article');
   if(parent){
    parent.querySelector('.mutationError')?.remove();
    const note=tag('p',msg,'mutationError');note.setAttribute('role','alert');button.after(note);
   }
  }
  finally{button.disabled=false}
 };
 return button;
}
function money(value){
 return value!==null&&value!==undefined&&value!==''?'¥'+Number(value).toFixed(2):'待核实';
}
function toolsRow(...items){
 const row=tag('div','','ops');
 row.append(...items);
 return row;
}
function taskChange(c,op,code='',extra={}){
 // 让 buttonFor 把失败原因留在订单内，避免顶部提示被状态轮询覆盖。
 return changeDeal(c,'review-line',{op,code,...extra});
}
function blocksAccept(v){
 return !v.manual&&['信息不足','数量或金额冲突','明确选错'].includes(v.status);
}
function isEstimated(q){
 return !!(q?.estimated||q?.portions?.some(p=>p.estimated));
}
function extraGoods(c){
 return [...(c.differences?.existing||[]),...(c.differences?.extras||[])];
}
// 只移动视图和键盘焦点，不触发接受、排除、保存等操作。各单引用自己的卡片。
function issueIndex(host,groups){
 if(!groups.some(([,items])=>items.length))return;
 const index=tag('div','','issueIndex');
 for(const [title,items] of groups){
  if(!items.length)continue;
  index.append(tag('b',title+' · '+items.length+' 项'));
  const list=tag('div','','issueLinks');
  for(const {label,target,focus} of items){
   const jump=tag('button',label,'issueLink');
   jump.type='button';
   jump.onclick=()=>{
    target.tabIndex=-1;
    const control=focus?.()||target;
    control.scrollIntoView({block:'center'});
    control.focus({preventScroll:true});
   };
   list.append(jump);
  }
  index.append(list);
 }
 host.append(index);
}
function reviewRisk(v){
 const q=v.selected||{}, labels=[];
 if(isEstimated(q))labels.push('估算，须核实');
 if(v.verified===false||!q.title)labels.push('加购未核实');
 if(v.replacement)labels.push('换品待核实');
 if(!['完全符合','同品异名'].includes(v.status))labels.push(v.status);
 if(q.warning&&!labels.includes('包装替代')&&!isEstimated(q))labels.push('包装待核实');
 if(q.unit===v.original.unit&&q.actual!=null&&Number(q.actual)!==Number(v.original.qty)){
  labels.push(v.original.qty+q.unit+' → '+q.actual+q.unit);
 }
 if(!labels.length&&v.status==='同品异名')labels.push('同品异名');
 return labels.join(' · ');
}
function reviewReminder(c){
 if(c.differences?.cartUnverified)return tag('p','请在手机核对全部商品，再点「人工接管购物车」。若已经付款，请勿再次付款。','attention');
 const reviews=c.reviews||[],pending=reviews.filter(v=>!v.accepted&&!v.manual);
 const blocked=reviews.filter(blocksAccept),others=c.checkedExtra?0:extraGoods(c).length;
 const box=tag('div','','subtle');
 box.append(tag('strong','复查完成后才能回填。若已在快驴付款，请勿重复付款。'));
 if(pending.length){
  box.append(tag('p','还有 '+pending.length+' 个品项待复查。请对照实际购买记录逐项核对。'));
  if(blocked.length)box.append(tag('p','请先核实上方 '+blocked.length+' 个异常品项并逐项「标记人工处理」，之后再核对其他品项。'));
  if(pending.some(v=>!blocksAccept(v)))box.append(tag('p','符合实购情况的品项可点「接受」，有差异时请逐项处理。'));
 }
 if(others)box.append(tag('p','另有 '+others+' 项原有或额外商品待核对。请核对上方清单后点「已核对额外商品」。'));
 return box;
}
function offerText(q){
 return q.title+(q.purchase_label?' · '+q.purchase_label:'')+' · '+q.package+' × '+q.count+' · '+(isEstimated(q)?'估算 ':'')+q.actual+q.unit+' · '+money(q.total);
}
async function showOptions(c,v,target){
 if(target.childElementCount){target.replaceChildren();return}
 const result=await detailRequest('candidates',{order:c.order,code:v.code});
 target.append(tag('b','其他候选与计算报价'));
 const photos=new Map();
 for(const picture of result.pictures||[]){
  for(const key of picture.candidate_ids)photos.set(key,picture.src);
 }
 if(photos.size)target.append(tag('small','图片来自选品时的快驴商品页。重量、包装和库存以商品规格及实购记录为准。'));
 for(const q of result.quotes){
  const row=tag('div','','offer');
  const src=photos.get(q.candidate_id);
  if(src){
   const picture=tag('img','','candidatePhoto');
   picture.src=src;picture.alt=q.title+' 的商品图';picture.loading='lazy';
   row.append(picture);
  }
  row.append(tag('span',offerText(q)),tag('small',(q.supplier||'商户未显示')+' · '+money(q.unit_price)+'/'+q.unit+' · 数量差 '+q.delta_percent+'%'));
  if(q.appearance)row.append(tag('small',q.appearance));
  if(q.blocked)row.append(tag('small',q.blocked,'attention'));
  else if(q.candidate_id!==(v.selected||{}).candidate_id){
   row.append(buttonFor('指定候选',()=>taskChange(c,'designate',v.code,{candidate:q.candidate_id}),'smallButton'));
  }else row.append(tag('small','当前推荐'));
  target.append(row);
 }
 if(!result.quotes.length)target.append(tag('p','暂无可核实报价，可人工选购。'));
 for(const [key,why] of Object.entries(result.excluded)){
  const card=result.cards.find(a=>a.candidate_id===key);
  target.append(tag('small',(card?.title||key)+' · '+why));
 }
}
function reviewPanel(c,panel){
 const ops=toolsRow();
 const blocked=[],pending=[],handled=[],cards=[];
 const unverified=!!c.differences?.cartUnverified;
 const optional=c.phase==='等待人工付款';
 if(!optional&&c.reviews.length&&!unverified){
  const all=buttonFor('全部接受',()=>taskChange(c,'accept-all'));
  const estimate=c.reviews.some(v=>!v.manual&&!v.accepted&&isEstimated(v.selected));
  all.disabled=c.reviews.some(blocksAccept)||estimate;
  ops.append(all);
  if(estimate)ops.append(tag('small','估算项请先核实实际包装，再逐项接受或标记人工处理。','attention'));
  else if(all.disabled)ops.append(tag('small','请先核对未核实或冲突的商品，并标记人工处理。'));
 }
 if(!optional&&(!c.takeover||unverified&&c.phase==='等待人工复查'))ops.append(buttonFor('人工接管购物车',()=>{
  const message=unverified?'已在快驴逐项核对门店、商品、包装、数量和额外商品，确认接管本单？不会自动下单或付款。':
   '接管后本单将停止自动调整购物车，缺漏和换品请在快驴处理。';
  if(confirm(message))return taskChange(c,'takeover');
 },'quiet'));
 else if(c.takeover)ops.append(tag('b','已人工接管，自动调整已关闭'));
 for(const v of c.reviews){
  const original=v.original,q=v.selected||{},risk=reviewRisk(v);
  const estimated=isEstimated(q),done=v.manual||v.accepted,urgent=blocksAccept(v)||v.verified===false||estimated;
  const card=tag('div','','purchaseLine'+(urgent?' issueBlock':risk?' issueReview':''));
  if(!done||risk){
   const group=done?handled:urgent?blocked:pending;
   group.push({label:original.name+' · '+(v.manual?'人工处理 · ':v.accepted?'已接受 · ':'')+(risk||v.status),target:card});
  }
  const head=tag('div','','row');
  head.append(tag('b',original.name+' · 订 '+original.qty+original.unit),tag('span',
   (v.manual?'人工处理 · ':v.accepted?'已接受 · ':'')+(estimated?'估算 · ':'')+v.status,done&&!risk?'pass':'attention'));
  card.append(head);
  const evidence=disclosure('查看选品与复核依据');
  if(q.title){
   for(const part of q.portions||[])card.append(tag('p',offerText(part)+(typeof part.shortage==='string'?' · '+part.shortage:'')));
   card.append(tag('p',offerText(q)),tag('small','数量差 '+q.delta+q.unit+'（'+q.delta_percent+'%） · 单价 '+money(q.unit_price)+'/'+q.unit+' · 与合适低价差 '+money(q.difference_to_lowest)));
   if(q.reason)evidence.append(tag('small',q.reason));
   for(const part of q.portions||[q])if(part.visual)evidence.append(tag('p','图片判断 · '+part.visual));
   const warnings=new Set([q.warning,...(q.portions||[]).map(p=>p.warning)].filter(Boolean));
   for(const warning of warnings)card.append(tag('p',warning,'attention'));
  }
  if(v.reason&&v.reason!==q.warning)(urgent?card:evidence).append(tag('p',v.reason));
  if(v.evidence)evidence.append(tag('small',v.evidence));
  if(v.advice)(risk||!done?card:evidence).append(tag('p',v.advice));
  if(evidence.children.length>1)card.append(evidence);
  if(v.replacement){
   card.append(tag('b','换品建议 · '+offerText(v.replacement)),tag('small',v.replacement.reason),
    tag('p','请在快驴核实库存和新价格，手工换品。原购物车尚未改变。','attention'));
  }
  if(v.preference)card.append(tag('small','长期偏好 · '+v.preference));
  const options=tag('div',''),lineOps=toolsRow();
  if(!optional&&!unverified&&!v.accepted&&!v.manual&&!blocksAccept(v)){
   lineOps.append(buttonFor('接受',()=>{
    if(estimated&&!confirm(original.name+' 的数量含估算。已核实实际包装和数量，并接受此建议？'))return;
    return taskChange(c,'accept',v.code);
   },'smallButton'));
  }
  lineOps.append(buttonFor('重新挑选',()=>taskChange(c,'reselect',v.code),'quiet'),
   buttonFor('其他候选',()=>showOptions(c,v,options),'quiet'));
  if(!optional&&!unverified&&!v.manual)lineOps.append(buttonFor('标记人工处理',()=>{
   if(confirm('此品项改为人工核对，本单购物车将由你接管。'))return taskChange(c,'manual',v.code);
  },'quiet'));
  lineOps.append(buttonFor('保存长期偏好',()=>{
   const note=prompt('以后在本店购买 '+original.name+' 时优先考虑什么？',v.preference||'');
   if(note?.trim())return taskChange(c,'remember',v.code,{note:note.trim()});
  },'quiet'));
  if(v.preference)lineOps.append(buttonFor('取消长期偏好',()=>taskChange(c,'forget',v.code),'quiet'));
  card.append(lineOps,options);cards.push(card);
 }
 issueIndex(panel,[[optional?'未核实品项':'先核实购物车',blocked],[optional?'选购差异':'待复查',pending],['已处理，仍请留意差异',handled]]);
 panel.append(ops,...cards);
 const others=extraGoods(c);
 if(others.length){
  panel.append(tag('b','原有或额外商品 · 本单建议金额已排除'));
  for(const r of others)panel.append(tag('p',r.name+' · '+r.spec+' × '+r.count+' · 每份 '+money(r.price)));
  if(!optional&&!c.checkedExtra)panel.append(buttonFor('已核对额外商品',()=>taskChange(c,'extra'),'quiet'));
 }
}

function groupHeading(title,detail=''){
 const heading=tag('div','','groupHead');
 heading.append(tag('strong',title),tag('small',detail));
 return heading;
}
function disclosure(title){
 const el=tag('details','');
 el.append(tag('summary',title));
 return el;
}
function entry(label,control){
 const el=tag('label','','entry');
 if(control.type==='checkbox')el.append(control,document.createTextNode(label));
 else el.append(document.createTextNode(label),control);
 return el;
}
function field(value,type='text'){
 const el=tag('input','');
 el.type=type;
 if(type==='checkbox')el.checked=Boolean(value);
 else{el.value=value??'';el.inputMode='decimal';el.autocomplete='off'}
 return el;
}
function productCell(name,detail){
 const cell=tag('span',name||'—');
 if(detail)cell.append(tag('small',detail));
 return cell;
}
function actualQty(ordered,actual){
 return actual&&ordered&&ordered!==actual?tag('span',actual,'different'):actual||'—';
}
function packLines(c,host){
 if(c.demandOnly){
  const table=dataTable('原始采购需求',['品项','商品编码','规格','订货量'],'lineTable demandTable');
  const body=table.createTBody();
  for(const line of c.demand)dataRow(body,[line.name,line.item_code,line.spec||'—',line.qty+line.unit]);
  host.append(table);
  return;
 }
 if(!c.packs.length)return;
 const table=dataTable('加购明细',['原单品项','快驴商品 / 规格','订货量','实配量','份数','每份单价','小计'],'lineTable packTable');
 const body=table.createTBody();
 for(const pack of c.packs){
  dataRow(body,[pack.requested||'—',productCell(pack.name,pack.spec),pack.requestedQty,
   actualQty(pack.requestedQty,pack.suppliedQty),pack.count,money(pack.price),money(pack.amount)]);
 }
 host.append(table);
}
// 同一订单的复查和对账操作共用票据，禁止并发提交旧版本。
const savingDeals=new Set();
async function changeDeal(c,action,args={}){
 if(savingDeals.has(c.order))throw Error('本单上一步仍在处理中，请稍后再操作。');
 savingDeals.add(c.order);
 try{
  const n=++serial;
  const result=await detailRequest(action,{order:c.order,ticket:c.ticket,...args});
  if(n>shown){shown=n;render(result)}
 }finally{savingDeals.delete(c.order)}
 await records();
}
function reviewBeforePayment(c,panel){
 const unverified=!!c.differences?.cartUnverified;
 const ready=c.legacy||c.phase==='等待人工付款';
 if(ready&&unverified)panel.append(tag('p','付款按快驴实际结算，回填以已付款记录为准。','subtle'));
 else if(c.reviewNote)panel.append(tag('p',c.reviewNote,unverified?'attention':'subtle'));
 if(!ready||c.demandOnly){
  if(c.reviews?.length)reviewPanel(c,panel);
  else packLines(c,panel);
 }
 const btn=buttonFor(c.legacy?'旧单已处理':'已付款 · 一键回填商龙',async()=>{
  const msg=c.legacy?'已核实旧单付款及发货情况，允许同店下一单继续？':
    '确认已在快驴完成付款？\n系统先在本地对账，无法匹配的商品可由已配置的模型辅助核对。核对通过后将回填商龙并提交真实发货，漏买项按 0 回填。不会再次扣款。';
  if(confirm(c.order+' · '+c.store+'\n'+msg))await changeDeal(c,'one-click-backfill');
 });
 btn.disabled=!ready;
 const actions=tag('div','','payActions');
 if(c.canWithdraw){
  actions.append(buttonFor('撤销本次采购',async()=>{
   if(confirm(c.order+' · '+c.store+'\n确认尚未付款并撤销本次本地采购？快驴购物车和采购记录将保留。定时扫描会跳过此单，当日可在采购记录中手动重新采购。')){
    await changeDeal(c,'withdraw-purchase');
   }
  },'withdraw'));
 }
 if(ready&&!c.legacy)actions.append(buttonFor('我已付款，仅核对',()=>{
  if(confirm(c.order+' · '+c.store+'\n确认已在快驴付款？仅登记付款并读取成交记录，不会自动回填或发货。'))
   return changeDeal(c,'manual-paid');
 },'quiet'));
 actions.append(btn);
 const paymentRow=toolsRow(tag('b',c.demandOnly?'原单共 '+c.demand.length+' 个品项':c.total==null||unverified?'金额以快驴成交为准':'采购建议合计 '+money(c.total)),actions);
 paymentRow.classList.add('paymentRow');
 if(!ready&&c.phase==='等待人工复查'){
  panel.append(reviewReminder(c),paymentRow);
  return;
 }
 panel.append(paymentRow,
  tag('small',c.demandOnly?(c.takeover?'请先核对购物车已有商品，再在快驴完成采购及付款。':'请按需求自行在快驴选购并付款。')+
   '付款后连接并解锁手机，打开快驴，再点击「已付款 · 一键回填商龙」。':
   c.legacy?'先核对旧单，避免重复付款。':ready?
   '付款后保持手机解锁。「仅核对」只读成交记录，「一键回填商龙」核对通过后会提交真实发货。':
   '请先复核替代、缺项及数量差异。接管后可在快驴手动调整本单。'));
 if(ready&&!c.demandOnly&&(c.reviews?.length||c.packs?.length)){
  const details=disclosure('查看加购记录');
  if(c.reviews?.length)reviewPanel(c,details);
  else packLines(c,details);
  panel.append(details);
 }
}
function receiptChoices(c,panel,canEdit,onDraft=()=>{}){
 const checks=[];
 panel.append(groupHeading('快驴购买记录','按门店、时间和实际购买内容核对'));
 for(const r of c.receipts){
  const block=tag('div','','purchaseLine'), m=r.match;
  const mark=field(r.selected,'checkbox');
  mark.disabled=!canEdit||!m.eligible;
  checks.push([mark,r.reference]);
  block.append(entry(r.reference+' · '+r.status+' · 实付 '+money(r.total),mark),
   tag('small',r.store+' · 下单 '+r.placed+' · 付款 '+(r.paid_at||'未显示时间')),
   tag('small','商品 '+money(r.goods)+' · 运费 '+money(r.freight)+' · 订单优惠 '+money(r.order_discount)),
   tag('small','明细 '+r.items.length+' 项 · 共 '+m.count+' 份 · '+(c.demandOnly?'':'推荐重合 '+m.overlap+' 项 · ')+(m.address?'地址匹配':'请核对地址')));
  if(r.parent||r.children.length)block.append(tag('small','主单 '+(r.parent||r.reference)+' · 子单 '+r.children.join('、')));
  if(!m.eligible)block.append(tag('p',m.reasons.join('，')||'无法证实本单已付款','attention'));
  else if(m.exact)block.append(tag('span','金额及件数吻合，请核实单号','pass'));
  if(r.needs_allocation)block.append(tag('p','需逐行确认优惠分摊','attention'));
  const d=disclosure('查看订单明细和优惠');
  for(const item of r.items){
   d.append(tag('p',(item.gift?'【零元赠品】':'')+item.name+' · '+item.spec+' × '+item.count+' · '+money(item.net)),
    tag('small',(item.supplier||'供应商未显示')+' · 标价 '+money(item.listed)+' · 商品优惠 '+money(item.discount)));
  }
  for(const [k,v] of Object.entries(r.summary))d.append(tag('small',k+' '+money(v)));
  block.append(d);panel.append(block);
 }
 if(canEdit){
  const submit=buttonFor(c.reconciliation?'重新选择并对账':'按所选订单对账',()=>{
   const references=checks.filter(([mark])=>mark.checked&&!mark.disabled).map(([,ref])=>ref);
   if(!references.length)throw Error('请选择本次购买的已付款订单，可多选');
   if(c.reconciliation&&!confirm('重新选择会生成新版本并取消原确认，凭据未变的已保存分配会保留。继续？'))return;
   return changeDeal(c,'choose-receipts',{references});
  });
  const update=()=>onDraft(checks.some(([mark])=>mark.checked&&!mark.disabled));
  for(const [mark] of checks)mark.onchange=update;
  update();
  submit.disabled=!checks.some(([mark])=>!mark.disabled);
  panel.append(tag('small','分次付款或多供应商拆单可多选。主单和子单只选一层。'),toolsRow(submit));
 }
}
function allocationEditor(c,actual,original,changed,readOnly){
 const box=tag('div','','purchaseLine'), it=actual.item, fields=[];
 box.append(tag('b',it.name+' · '+it.spec+' × '+it.count),
   tag('small',actual.key+' · '+(it.supplier||'供应商未显示')+' · 订单行金额 '+money(it.net)));
 if(it.gift){
  box.append(tag('p','零元赠品 · 仅核对订单件数，不计入商龙回填数量和金额。','subtle'));
  return {box,read:()=>[actual.key,actual.mapped]};
 }
 if(actual.changes.length)box.append(tag('p',actual.changes.join(' · '),'attention'));
 if(readOnly){
  box.append(tag('p','净实付 '+money(actual.net)+(actual.mapped.exclude?' · 已排除':'')));
  for(const p of actual.mapped.allocations)box.append(tag('small','归属 '+p.code+' '+original[p.code].name+' · '+p.count+' 份 · '+money(p.amount)));
  return {box};
 }
 const exclude=field(actual.mapped.exclude,'checkbox'), net=field(actual.net);
 const area=tag('div','');
 const compact=s=>String(s||'').normalize('NFKC').replace(/\s+/g,'');
 const singleBag=/^(?:\d+(?:\.\d+)?(?:kg|g|克|千克|公斤|斤)(?:\/(袋|包))?|1(袋|包))$/i.exec(compact(it.spec));
 const canCount=singleBag&&!/\d个/.test(compact(it.name).replace(/约\d+个/g,''));
 if(actual.needsAllocation){
  box.append(entry('优惠后本行净实付（元）',net));
  net.oninput=()=>{if(fields.length===1)fields[0].amount.value=net.value};
 }else box.append(tag('p','净实付 '+money(actual.net)));
 const newPart=(p={})=>{
  const row=tag('div','','allocation');
  const code=tag('select','');
  code.append(new Option('请选择商龙原品项',''));
  for(const [key,v] of Object.entries(original)){
   code.append(new Option(key+' · '+v.name+' · 原订 '+v.qty+v.unit,key));
  }
  code.value=p.code||'';
  const count=field(p.count??(fields.length?'':String(it.count)));
  const amount=field(p.amount??(fields.length?'':net.value));
  const equivalent=field(p.equivalent,'checkbox');
  const pieces=field(p.piecesPerPack??'');
  pieces.inputMode='numeric';
  pieces.maxLength=6;
  const pieceField=entry('已核实每'+(singleBag?.[1]||singleBag?.[2]||'份')+'个数（按实购填写）',pieces);
  const part={code,count,amount,equivalent,pieces,pieceField};
  fields.push(part);
  const remove=buttonFor('移除分配',()=>{
   fields.splice(fields.indexOf(part),1);row.remove();changed();
  },'quiet');
  const eq=entry('已核实每内袋或单包装销售份对应原单一袋或一包',equivalent);
  const update=()=>{
   const unit=original[code.value]?.unit;
   eq.hidden=!['包','袋'].includes(unit);
   if(eq.hidden)equivalent.checked=false;
   pieceField.hidden=unit!=='个'||!canCount;
  };
  code.onchange=()=>{equivalent.checked=false;pieces.value='';update()};update();
  row.append(entry('归属原品项',code),toolsRow(entry('购买份数',count),entry('分配金额（元）',amount),remove),eq,pieceField);
  area.append(row);
 };
 for(const p of actual.mapped.allocations)newPart(p);
 if(!fields.length)newPart();
 area.append(buttonFor('拆分给其他品项',()=>{newPart();changed()},'quiet'));
 area.hidden=exclude.checked;
 exclude.onchange=()=>{area.hidden=exclude.checked};
 box.append(entry('确认与原单无关，从回填中排除',exclude),area);
 box.addEventListener('input',changed);
 const read=()=>{
  const data={exclude:exclude.checked,allocations:[]};
  if(actual.needsAllocation){
   if(!net.value.trim())throw Error('请填写 '+it.name+' 优惠后的净实付');
   data.net=net.value.trim();
  }
  if(!exclude.checked){
   for(const p of fields){
    if(!p.code.value){
     if(fields.length>1)throw Error('请完善 '+it.name+' 的拆分归属或移除空行');
     continue;
    }
    const part={code:p.code.value,count:p.count.value.trim(),amount:p.amount.value.trim(),equivalent:p.equivalent.checked};
    if(!p.pieceField.hidden&&p.pieces.value.trim()){
     if(fields.length!==1||!/^[1-9]\d{0,5}$/.test(p.pieces.value.trim()))throw Error(it.name+' 的每袋个数须为正整数，仅适用于整行分配。');
     part.piecesPerPack=p.pieces.value.trim();
    }
    data.allocations.push(part);
   }
  }
  return [actual.key,data];
 };
 const focusFor=code=>{
  if(exclude.checked)return null;
  const part=fields.find(p=>p.code.value===code);
  if(!part)return null;
  if(!part.pieceField.hidden&&fields.length===1)return part.pieces;
  return original[code]?.unit==='包'||original[code]?.unit==='袋'?part.equivalent:part.code;
 };
 return {box,read,focusFor,net};
}

function needsMapping(row){
 return !row.mapped.exclude&&!row.mapped.allocations.length;
}
function mappingSummary(data){
 const assigned=data.actual.filter(row=>row.mapped.allocations.length).length;
 const missing=data.actual.filter(needsMapping).length;
 const excluded=data.actual.length-assigned-missing;
 const gifts=data.actual.filter(row=>row.item.gift).length;
 return tag('p','已归属 '+assigned+' 项 · 待归属 '+missing+' 项'+(excluded?' · 已排除 '+excluded+' 项':'')+(gifts?'（含赠品 '+gifts+' 项）':''),missing?'attention':'pass');
}
function conversionGaps(actual,lines){
 // 旧版没有逐行错误字段。按成交行号核对，以免同一原单下的成功行掩盖失败行。
 const issues=new Map((actual.conversionIssues||[]).map(i=>[i.code,i.reason]));
 for(const p of actual.mapped.allocations){
  const line=lines.get(p.code);
  if(!line||issues.has(p.code)||actual.needsAllocation&&!p.amount)continue;
  if(!line.allocations.length||actual.key&&line.allocations.every(a=>a.item&&a.item!==actual.key)){
   issues.set(p.code,'包装换算待核实');
  }
 }
 return issues;
}
function reconcilePanel(c,panel,readOnly,onDraft=()=>{}){
 const {data,version,digest,confirmed}=c.reconciliation;
 panel.append(groupHeading('成交归属与优惠分配','第 '+version+' 版'+(confirmed?' · 已确认':'')));
 const approval=buttonFor('确认本版对账',()=>{
  if(confirm(c.order+' · 请确认所有实购差异、替代、排除项和优惠分摊。回填合计 '+money(data.total)+'，此步不会发货。'))
   return changeDeal(c,'approve-deal',{version,digest});
 });
 const send=buttonFor('按成交明细回填并发货',()=>{
  if(confirm(c.store+' · '+c.order+'\n成交订单 '+Object.keys(data.receipt_hashes).join('、')+'\n将向商龙回填 '+money(data.total)+' 并实际发货，确定继续？'))
   return changeDeal(c,'ship-deal',{version,digest});
 });
 const dirty=tag('p','未保存的修改，先重新计算对账。','attention');dirty.hidden=true;
 const changed=()=>{dirty.hidden=false;approval.disabled=send.disabled=true;onDraft(true)};
 // 只调整显示顺序，仍按原凭据行号保存分配。
 const orderedRows=readOnly?data.actual:[...data.actual].sort((a,b)=>Number(needsMapping(b))-Number(needsMapping(a)));
 const byCode=new Map(data.lines.map(row=>[row.code,row])), incomplete=new Set();
 const unresolved=[],conversions=[],amounts=[],shortfalls=[],discounts=[],pendingAmount=new Set();
 const index=tag('div','');
 const editors=orderedRows.map(a=>{
  const editor=allocationEditor(c,a,data.original,changed,readOnly);
  if(needsMapping(a))unresolved.push({label:a.item.name,target:editor.box,focus:()=>editor.focusFor?.('')});
  if(a.needsAllocation&&!a.mapped.net){
   discounts.push({label:a.item.name,target:editor.box,focus:()=>editor.net});
   for(const p of a.mapped.allocations)if(!p.amount)pendingAmount.add(p.code);
  }
  for(const [code,reason] of conversionGaps(a,byCode)){
   incomplete.add(code);
   const name=byCode.get(code)?.name||a.item.name;
   const detail=editor.focusFor?.(code)?.inputMode==='numeric'?'核实每袋个数':'包装待换算';
   conversions.push({label:name+' · '+detail+(a.key?' · 第 '+a.key.split('/').at(-1)+' 行':''),
    target:editor.box,focus:()=>editor.focusFor?.(code)});
   editor.box.append(tag('p',name+' · '+reason,'attention'));
  }
  return editor;
 });
 panel.append(mappingSummary(data),index);
 for(const {box} of editors)panel.append(box);
 if(!readOnly){
  panel.append(toolsRow(buttonFor('保存分配并重新计算',()=>{
   const edits=Object.fromEntries(editors.map(e=>e.read()));
   return changeDeal(c,'map-items',{edits,version});
  },'quiet'),dirty));
 }
 panel.append(groupHeading('商龙回填预览','实际数量与含税单价'));
 const lines=dataTable('商龙回填预览',['品项 / 成交依据','订货量','发货量','含税单价','价税合计'],'lineTable fillTable');
 const body=lines.createTBody();
 let missing=false;
 for(const row of data.lines){
  const details=productCell(row.name,row.code);
  for(const p of row.allocations)details.append(tag('small',p.item+' · '+p.name+' '+p.spec+' × '+p.count+' · '+p.qty+row.unit+' · '+money(p.amount)+(p.note?' · '+p.note:'')));
  if(incomplete.has(row.code)){
   details.append(tag('span',row.allocations.length?'部分已换算，合计待核实':'已归属，包装换算待核实','attention'));
   dataRow(body,[details,row.ordered+row.unit,'待换算','待换算','待换算']);
   continue;
  }
  if(pendingAmount.has(row.code)){
   details.append(tag('span','已归属，请核对优惠后的实付金额','attention'));
   dataRow(body,[details,row.ordered+row.unit,'待核对','待核对','待核对']);
   continue;
  }
  if(!row.allocations.length){
   if(unresolved.length){
    details.append(tag('span','仍有商品待归属，请核对是否漏买','attention'));
    dataRow(body,[details,row.ordered+row.unit,'待核对','待核对','待核对']);
    continue;
   }
   missing=true;
   shortfalls.push({label:row.name+' · 原订 '+row.ordered+row.unit,target:details});
   details.append(tag('span','未采购 · 本单按0回填','attention'));
  }else if(Number(row.ordered)!==Number(row.qty)){
   amounts.push({label:row.name+' · '+row.ordered+row.unit+' → '+row.qty+row.unit,target:details});
  }
  const ordered=row.ordered+row.unit;
  dataRow(body,[details,ordered,actualQty(ordered,row.qty+row.unit),row.price?'¥'+row.price:'未采购',money(row.amount)]);
 }
 panel.append(lines);
 issueIndex(index,[['成交商品待归属',unresolved],['已归属，包装换算待核实',conversions],['优惠后实付待核实',discounts],
  ['数量差异（原订 → 实配）',amounts],['未采购，按 0 回填',shortfalls]]);
 if(missing) panel.append(tag('p','有未采购品项：确认本版对账后，商龙将按发货数量 0、含税单价 0、价税合计 0 回填；不套用原订货量或估价。','attention'));
 const totals=tag('div','','sumGrid');
 for(const [label,key] of [['商品实付','goods'],['运费','freight'],['其他费用','fees'],['快驴实付','paid'],['已排除','excluded'],['商龙回填','total']]){
  const name=key==='total'&&data.problems.length?label+'（暂计）':label;
  const el=tag('div','');el.append(tag('small',name),tag('strong',money(data[key])));totals.append(el);
 }
 panel.append(totals);
 if(data.problems.length){
  for(const error of data.problems)panel.append(tag('p',error,'attention'));
 }else if(!readOnly){
  if(confirmed)panel.append(tag('p','成交金额与归属已确认。回填前会重新核对商龙原单。','pass'),toolsRow(send));
  else panel.append(toolsRow(approval));
 }
}
function afterPayment(c,panel){
 const locked=['商龙回填中','等待核实发货结果'].includes(c.phase);
 const interrupted=['读取购买记录','对账中'].includes(c.phase);
 const done=c.phase==='已完成';
 const saved=disclosure(c.demandOnly?'查看原始采购需求':'查看付款前建议 · '+money(c.total));packLines(c,saved);
 panel.append(saved,tag('small','付款声明 '+c.declared+' · 本店订单保护中'));
 // 本单实际占用队列时才锁住操作。重启后，旧的申请记录不能代表任务还在运行。
 if(c.processing&&!done){
  if(c.reconciliation)panel.append(mappingSummary(c.reconciliation.data));
  panel.append(tag('p',c.matching?'已保留本机分配，正在核对剩余商品。完成后即可修改。':
   '本单正在排队或处理中，进度会自动更新。请勿重复付款或提交。','subtle'));
  return;
 }
 if(c.message&&!interrupted&&!c.matching)panel.append(tag('p',c.message,c.phase==='异常挂起'?'attention':''));
 if(done){
  const d=c.reconciliation?.data;
  panel.append(tag('p','已自动回填商龙并核实发货。','pass'));
  if(d)panel.append(tag('small','商龙回填合计 '+money(d.total)+' 元 · 已排除 '+money(d.excluded)+' 元 · '+d.lines.filter(x=>!x.allocations.length).length+' 项未采购按 0 回填'));
 }else if(locked){
  if(['cart_filling','paid'].includes(c.stage)){
   panel.append(tag('p','发货结果尚未核实。只能查询商龙，不会重复提交。','attention'),
    toolsRow(buttonFor('只读查询发货结果',()=>changeDeal(c,'query-shipment'))));
  }else if(c.phase==='商龙回填中'&&c.stage==='cart_ready'&&c.reconciliation?.confirmed){
   panel.append(tag('p','回填在提交商龙前中断。请核对已确认的成交明细后再继续。','attention'),
    toolsRow(buttonFor('恢复回填并发货',()=>{
     const {version,data}=c.reconciliation;
     if(confirm(c.store+' · '+c.order+'\n将重新核对商龙原单，按已确认的第 '+version+' 版回填 '+money(data.total)+' 并提交真实发货。确定继续？'))
      return changeDeal(c,'resume-deal');
    })));
  }else{
   panel.append(tag('p','发货状态与本地凭据不一致，请人工核实商龙订单，切勿重复发货。','attention'));
  }
 }else{
  const selecting=c.phase==='等待选择购买订单'&&c.receipts?.length>0;
  const editing=c.phase==='等待确认差异'&&c.reconciliation&&!c.reconciliation.confirmed;
  const verified=c.phase==='成交已核验'&&c.reconciliation?.confirmed&&c.stage==='cart_ready';
  let unsaved=false;
  const proceed=buttonFor('继续自动回填',()=>{
   if(unsaved)throw Error('请先提交所选订单或保存对账修改。');
   const action=c.phase==='等待选择购买订单'?'系统将自动选择已付款订单并核对成交。':'系统将继续核对成交。';
   if(confirm(c.store+' · '+c.order+'\n'+action+'核对通过后会回填商龙并提交真实发货，不会再次扣款。确定继续？'))
    return changeDeal(c,'auto-fill');
  });
  const preview=buttonFor('仅自动对账（不发货）',()=>{
   if(unsaved)throw Error('请先保存对账修改。');
   return changeDeal(c,'auto-reconcile');
  },'quiet');
  const onDraft=dirty=>{unsaved=dirty;proceed.disabled=preview.disabled=dirty};
  if(interrupted){
   panel.append(tag('p','上次读取或对账未完成。付款声明已保存，请打开快驴重新读取购买记录，无需再次付款。','attention'));
  }
  if(selecting){
   panel.append(tag('p','勾选本次购买的订单，点「按所选订单对账」会自动分配商品并生成预览。已配置的模型只辅助核对剩余项。本步不会发货。','subtle'));
   receiptChoices(c,panel,true,onDraft);
  }
  if(editing||verified){
   if(editing)panel.append(toolsRow(preview),tag('small','先在本机匹配，再用已配置的模型核对未分配的商品。保留已分配或排除的行，核对后再决定是否发货。'));
   const details=disclosure('核对成交明细与回填数量');
   details.open=true;
   details.append(tag('p',verified?'已确认本版对账。修改分配并保存后需要重新确认。':
    '请核对商品归属、包装换算和金额。修改后点「保存分配并重新计算」，核对无误后点「确认本版对账」。','subtle'));
   reconcilePanel(c,details,false,onDraft);
   panel.append(details);
  }
  if((selecting&&c.receipts.some(r=>r.match.eligible))||editing){
   panel.append(tag('p','点击「继续自动回填」后，核对通过将向商龙提交真实发货，不会再次扣款。','subtle'),toolsRow(proceed));
  }
  if(interrupted||['异常挂起','等待选择购买订单','等待确认差异','成交已核验'].includes(c.phase)){
   panel.append(toolsRow(buttonFor('重新读取购买记录',()=>{
    if(confirm('将重新打开快驴订单详情，已有对账确认和未保存的修改会失效。本次只读取记录，不提交发货。确定继续？'))return changeDeal(c,'reread');
   },'quiet')));
  }
  if(selecting)return;
  if((editing||verified)&&!c.receipts?.length)return;
 }
 const details=disclosure('查看回填明细（只读）');
 if(c.receipts?.length)receiptChoices(c,details,false);
 if(c.reconciliation&&(locked||done))reconcilePanel(c,details,true);
 if(c.receipts?.length||c.reconciliation&&(locked||done))panel.append(details);
}
let buildRevision='';
function renderBuilds(builds,automatic){
 const section=$('interruptedBuilds'),key=JSON.stringify([builds,automatic]);
 if(key===buildRevision)return;
 const entries=builds.map(c=>{
  const panel=tag('article','');
  panel.append(tag('h2','加购中断 · 进度已保存'),tag('p',c.order+' · '+c.store+' · '+engineNames[c.engine]),
   tag('small',c.updated+' · '+c.phase+(c.message?' · '+c.message:'')));
  const ops=toolsRow();
  if(c.today&&automatic){
   ops.append(buttonFor('恢复本单加购',()=>{
    if(confirm(c.order+' · '+c.store+'\n请确认尚未付款，手机已解锁并打开快驴。将重新核对原单和购物车，继续本单加购。已手动改车或已付款请转待付款。'))
     return changeDeal(c,'resume-build');
   }));
  }
  ops.append(buttonFor('转待付款',()=>{
   if(confirm(c.order+' · '+c.store+'\n将结束本单自动加购，保留现有记录，转入等待人工付款。'))
    return changeDeal(c,'review-build');
  },'quiet'));
  panel.append(tag('p',!c.today?'已跨日，请先核实原单日期和快驴成交记录。':
   !automatic?'重新开启自动采购可恢复本单。已手动改车或已付款请转待付款。':
   '如已手动调整或已付款，请转待付款。','attention'),ops);
  return panel;
 });
 section.replaceChildren(...entries);
 section.hidden=!entries.length;
 buildRevision=key;
}
function renderCarts(carts){
 const section=$('manualCarts'), key=JSON.stringify(carts);
 if(key===lastCarts)return;
 section.hidden=!carts.length;
 const panels=new Map([...section.children].map(el=>[el.dataset.order,el]));
 const entries=carts.map(c=>{
  const old=panels.get(c.order),revision=JSON.stringify(c);
  if(old?.revision===revision)return old;
  const panel=tag('article','');
  panel.dataset.order=c.order;
  panel.revision=revision;
  if(c.readError){
   panel.append(tag('h2','订单记录待核实'),tag('p',c.order+' · '+c.store),tag('p',c.readError,'attention'));
   return panel;
  }
  const title=c.legacy?'旧版订单 · 请核对付款状态':c.declared?c.phase:
    c.phase==='等待人工付款'&&!c.demandOnly?'等待人工付款':
    c.differences?.cartUnverified?(c.phase==='等待人工复查'?'购物车未核实 · 请人工复查':'已人工接管 · 请核对付款状态'):
    c.demandOnly?(c.takeover?'已转人工采购 · 等待付款':'采购需求已读取，等待人工采购及付款'):
    c.phase==='等待人工复查'?'采购建议 · 请逐项复查':'加购完成，可以人工付款';
  const head=tag('div','','orderTitle');
  head.append(tag('h2',title),tag('small',(c.demandOnly?'人工采购':engineNames[c.engine])+' · '+c.created));
  panel.append(head,tag('p',c.order+' · '+c.store));
  if(c.declared)afterPayment(c,panel);
  else reviewBeforePayment(c,panel);
  return panel;
 });
 for(const el of [...section.children])if(!entries.includes(el))el.remove();
 entries.forEach((el,i)=>{if(section.children[i]!==el)section.insertBefore(el,section.children[i]||null)});
 lastCarts=key;
}

function tracePanel(order){
 const panel=tag('div','','replay'), menu=toolsRow(), body=tag('div','','log');
 body.hidden=true;
 let cache=null,active=0,choice='',buttons=[];
 const tabs=['采购过程','候选比价','商品截图','替代原因','异常恢复','实购差异','回填依据','模型费用'];
 const labels={confirmed:'已核实',intent:'已登记',unknown:'待核实',failed:'未生效',reversed:'已撤回',corrected:'已纠正'};
 const raw=(title,value)=>{
  const el=disclosure(title);el.append(tag('pre',JSON.stringify(value,null,2)));body.append(el);
 };
 const entry=(title,msg='',note='')=>{
  const el=tag('div','','replayItem');
  el.append(tag('b',title));
  if(msg)el.append(tag('p',msg));
  if(note)el.append(tag('small',note));
  body.append(el);return el;
 };
 const empty=text=>body.append(tag('p',text));
 const load=async index=>{
  const req=++active;
  body.hidden=false;
  body.replaceChildren(tag('p','正在读取本机记录…'));
  buttons.forEach((button,i)=>button.setAttribute('aria-pressed',String(i===index)));
  let data;
  try{data=cache||await detailRequest('purchase-trace',{order});cache=data}
  catch(e){body.replaceChildren(tag('p',e.message,'attention'));return}
  if(req!==active)return;
  const names=new Map(data.original.map(r=>[r.item_code,r.name]));
  const name=code=>names.get(code)||({'@receipt':'成交订单','@review':'独立复核'})[code]||code||'整单';
  const select=tag('select','');
  select.setAttribute('aria-label','按品项筛选');
  select.append(new Option('全部品项',''));
  for(const [code,title] of names)select.append(new Option(title,code));
  select.value=choice;
  select.onchange=()=>{choice=select.value;load(index)};
  const relevant=x=>!choice||!x.code||x.code===choice||x.code.startsWith('@');
  const line=tag('div','','ops');
  line.append(select,buttonFor('刷新记录',()=>{cache=null;return load(index)},'quiet'),
    buttonFor('收起回放',()=>{active++;body.hidden=true;buttons.forEach(b=>b.setAttribute('aria-pressed','false'))},'quiet'));
  body.replaceChildren(line,tag('h3',tabs[index]+' · '+data.phase));
  const size=body.childElementCount;
  if(index===0){
   for(const r of data.original.filter(v=>!choice||choice===v.item_code)){
    entry(r.item_code+' · '+r.name,r.qty+r.unit+' '+(r.spec||''),(data.seconds[r.item_code]||'0')+' 秒 · 累计执行');
   }
   for(const x of data.actions.filter(relevant)){
    const args=x.data.args||{};
    entry(x.at.slice(11)+' · '+name(x.code),x.tool+' '+(args.text||args.direction||(args.button?'#'+args.button:''))+
      ' · '+(labels[x.status]||x.status),typeof x.result==='string'?x.result:x.result?.error);
   }
   for(const x of data.writes.filter(relevant))entry(x.at.slice(11)+' · '+x.title,x.before+' → '+x.after+' 份 · '+(labels[x.status]||x.status));
   raw('状态、购物车和操作证据',data.events.filter(relevant));
  }else if(index===1){
   for(const [code,q] of Object.entries(data.quotes)){
    if(choice&&choice!==code)continue;
    for(const v of q.quotes)entry(name(code),offerText(v),
     (v.supplier||'商户未显示')+' · 单价 '+v.unit_price+' 元/'+v.unit+' · 数量差 '+v.delta_percent+'% · 合适低价差 '+money(v.difference_to_lowest)+
     ' · '+[v.blocked,v.warning,v.promotion].filter(Boolean).join(' · '));
   }
   const all=data.candidates.filter(relevant);
   if(all.length)raw('原始候选、可见身份及历史报价',all);
  }else if(index===2){
   const visible=data.observations.filter(relevant);
   if(visible.length){
    const selectShot=tag('select',''), proof=tag('div','');
    selectShot.setAttribute('aria-label','选择历史画面');
    visible.forEach((s,i)=>selectShot.append(new Option((i+1)+' · '+s.at.slice(11)+' · '+name(s.code)+' · '+s.page+(s.available?'':'（已过期）'),String(i))));
    let seq=0;
    const show=async i=>{
     if(i<0||i>=visible.length)return;
     const v=visible[i],tick=++seq;
     selectShot.value=String(i);
     proof.replaceChildren(tag('p',v.available?'正在核对截图…':'此诊断截图已过保留期'));
     if(!v.available)return;
     try{
      const frame=await detailRequest('replay-screen',{order,observation:v.id});
      if(req!==active||seq!==tick)return;
      const img=tag('img','');img.src=frame.image;img.alt=v.at+' '+name(v.code)+' 页面截图';
      const rows=disclosure('查看本页控件、可用按钮及识别证据');
      rows.append(tag('pre',JSON.stringify({buttons:frame.buttons,observation:frame.observation},null,2)));
      proof.replaceChildren(img,tag('b','历史操作与执行结果'),tag('pre',frame.actions.length?JSON.stringify(frame.actions,null,2):'此帧仅用于核对'),rows);
     }catch(e){proof.replaceChildren(tag('p',e.message,'attention'))}
    };
    selectShot.onchange=()=>show(Number(selectShot.value));
    body.append(selectShot,toolsRow(buttonFor('上一帧',()=>show(Number(selectShot.value)-1),'quiet'),
      buttonFor('下一帧',()=>show(Number(selectShot.value)+1),'quiet')),proof);
    await show(0);
   }
  }else if(index===3){
   for(const r of data.decisions.filter(relevant)){
    const v=r.data;
    entry(name(r.code)+' · '+v.difference,offerText(v),[v.reason,v.visual&&'图片判断 · '+v.visual].filter(Boolean).join('　'));
   }
   for(const r of data.reviews.filter(relevant))entry(name(r.code)+' · '+r.data.status,r.data.reason,r.data.advice);
   const mem=data.memory.filter(relevant);
   if(mem.length)raw('采购经验与明确设置的偏好',mem);
  }else if(index===4){
   for(const r of data.exceptions.filter(relevant)){
    const x=r.data;
    entry(r.at.slice(11)+' · '+name(r.code)+' · '+r.event,x.problem||x.reason||x.review||x.title||'查看证据');
    raw('观察与恢复依据',x);
   }
  }else if(index===5){
   const v=data.reconciliation?.data;
   if(v){
    for(const x of v.actual){
     if(choice&&!x.mapped.allocations.some(a=>a.code===choice))continue;
     entry(x.item.name+' · '+x.item.spec+' × '+x.item.count,money(x.net)+' · '+(x.changes.join('、')||'与推荐一致'),x.key);
    }
    raw('付款前建议',v.recommendations);raw('成交记录',data.receipts);raw('归属及排除',v.edits);
   }else if(data.receipts.length)raw('已读取的购买记录',data.receipts);
  }else if(index===6){
   const rec=data.reconciliation;
   if(rec){
    const v=rec.data;
    entry('第 '+rec.version+' 版 · '+(rec.confirmed?'已确认':'待核对'),
      '商品 '+money(v.goods)+' · 运费 '+money(v.freight)+' · 其他费用 '+money(v.fees)+' · 回填 '+money(v.total),
      Object.keys(v.receipt_hashes).join('、'));
    for(const l of v.lines.filter(relevant)){
     entry(l.code+' · '+l.name,'原订 '+l.ordered+l.unit+' · 发货 '+l.qty+l.unit+' · 单价 '+(l.price||'待核实')+' · 合计 '+money(l.amount));
     raw('实际商品和数量换算',l.allocations);
    }
    raw('成交凭据摘要与回填结果',{digest:rec.digest,receipts:v.receipt_hashes,signature:v.signature,issues:v.problems,
     submissions:data.events.filter(e=>['商龙提交意图','发货凭据','人工确认对账'].includes(e.event))});
   }
  }else{
   const stats=(label,v)=>entry(label+' · '+v.count+' 次 · 估算 ¥'+Number(v.cost).toFixed(5),
     '模型耗时 '+v.seconds+' 秒 · 错误 '+v.errors+' 次 · 未提供用量 '+v.unpriced+' 次',
     '输入 '+v.prompt+' · 缓存命中 '+v.cached+' · 输出 '+v.completion+' tokens');
   stats('整单',data.usage.total);
   for(const [code,v] of Object.entries(data.usage.rows))if(relevant({code}))stats(name(code),v);
   if(data.usage.entries.length)raw('每次调用的模型、提示词版本及费用',data.usage.entries.filter(relevant));
  }
  if(body.childElementCount===size)empty('这一阶段还没有记录。');
 };
 buttons=tabs.map((label,i)=>buttonFor('查看'+label,()=>load(i),'quiet'));
 menu.append(...buttons);
 panel.append(menu,body);return panel;
}
