// 付款前采购建议与成交对账分开呈现。所有来自页面、模型和用户的文字通过 textContent 展示。
async function detailRequest(action,data){
 const response=await fetch('/'+action,{method:'POST',headers:{'X-Desk':init.token,'Content-Type':'application/json'},body:JSON.stringify(data)});
 if(response.status===403)throw Error('工作台已重启，请刷新网页');
 const result=await response.json();
 if(!response.ok)throw Error(result.error);
 return result;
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
 return api('review-line',{order:c.order,ticket:c.ticket,op,code,...extra});
}
function offerText(q){
 return q.title+(q.purchase_label?' · '+q.purchase_label:'')+' · '+q.package+' × '+q.count+' · '+q.actual+q.unit+' · '+money(q.total);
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
 if(c.reviews.length)ops.append(buttonFor('全部接受',()=>taskChange(c,'accept-all')));
 if(!c.takeover)ops.append(buttonFor('人工接管购物车',()=>{
  if(confirm('接管后本单将停止自动调整购物车，缺漏和换品请在快驴处理。'))return taskChange(c,'takeover');
 },'quiet'));
 else ops.append(tag('b','已人工接管，自动调整已关闭'));
 panel.append(ops);
 for(const v of c.reviews){
  const original=v.original,q=v.selected||{},card=tag('div','','purchaseLine');
  const head=tag('div','','row');
  head.append(tag('b',original.name+' · 订 '+original.qty+original.unit),tag('span',
   (v.manual?'人工处理 · ':v.accepted?'已接受 · ':'')+v.status,(v.manual||v.accepted)?'pass':'attention'));
  card.append(head);
  if(q.title){
   for(const part of q.portions||[])card.append(tag('p',offerText(part)+(typeof part.shortage==='string'?' · '+part.shortage:'')));
   card.append(tag('p',offerText(q)),tag('small','数量差 '+q.delta+q.unit+'（'+q.delta_percent+'%） · 单价 '+money(q.unit_price)+'/'+q.unit+' · 与合适低价差 '+money(q.difference_to_lowest)));
   if(q.reason)card.append(tag('small',q.reason));
   for(const part of q.portions||[q])if(part.visual)card.append(tag('p','图片判断 · '+part.visual));
   if(q.warning)card.append(tag('p',q.warning,'attention'));
  }
  card.append(tag('p',v.reason),tag('small',v.evidence+' · '+v.advice));
  if(v.replacement){
   card.append(tag('b','换品建议 · '+offerText(v.replacement)),tag('small',v.replacement.reason),
    tag('p','请在快驴核实库存和新价格，手工换品。原购物车尚未改变。','attention'));
  }
  if(v.preference)card.append(tag('small','长期偏好 · '+v.preference));
  const options=tag('div',''),lineOps=toolsRow();
  if(!v.accepted&&!v.manual&&!['信息不足','数量或金额冲突','明确选错'].includes(v.status)){
   lineOps.append(buttonFor('接受',()=>taskChange(c,'accept',v.code),'smallButton'));
  }
  lineOps.append(buttonFor('重新挑选',()=>taskChange(c,'reselect',v.code),'quiet'),
   buttonFor('其他候选',()=>showOptions(c,v,options),'quiet'));
  if(!v.manual)lineOps.append(buttonFor('标记人工处理',()=>{
   if(confirm('此品项改为人工核对，本单购物车将由你接管。'))return taskChange(c,'manual',v.code);
  },'quiet'));
  lineOps.append(buttonFor('保存长期偏好',()=>{
   const note=prompt('以后在本店购买 '+original.name+' 时优先考虑什么？',v.preference||'');
   if(note?.trim())return taskChange(c,'remember',v.code,{note:note.trim()});
  },'quiet'));
  if(v.preference)lineOps.append(buttonFor('取消长期偏好',()=>taskChange(c,'forget',v.code),'quiet'));
  card.append(lineOps,options);panel.append(card);
 }
 const others=[...(c.differences.existing||[]),...(c.differences.extras||[])];
 if(others.length){
  panel.append(tag('b','原有或额外商品 · 本单建议金额已排除'));
  for(const r of others)panel.append(tag('p',r.name+' · '+r.spec+' × '+r.count+' · 每份 '+money(r.price)));
  if(!c.checkedExtra)panel.append(buttonFor('已核对额外商品',()=>taskChange(c,'extra'),'quiet'));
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
async function changeDeal(c,action,args={}){
 const n=++serial;
 const result=await detailRequest(action,{order:c.order,ticket:c.ticket,...args});
 if(n>shown){shown=n;render(result)}
 await records();
}
function reviewBeforePayment(c,panel){
 if(c.reviewNote)panel.append(tag('p',c.reviewNote,'subtle'));
 if(c.reviews?.length)reviewPanel(c,panel);
 else packLines(c,panel);
 const ready=c.legacy||c.phase==='等待人工付款';
 const btn=buttonFor(c.legacy?'旧单已处理':'已付款 · 一键回填商龙',async()=>{
  const msg=c.legacy?'已核实旧单付款及发货情况，允许同店下一单继续？':
    '确认已在快驴完成付款？\n系统会自动读取成交明细、用内置模型匹配原单需求，并把结果回填商龙（漏买项按0回填）。';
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
 actions.append(btn);
 const paymentRow=toolsRow(tag('b',c.demandOnly?'原单共 '+c.demand.length+' 个品项':'采购建议合计 '+money(c.total)),actions);
 paymentRow.classList.add('paymentRow');
 panel.append(paymentRow,
  tag('small',c.demandOnly?'请按需求自行在快驴选购并付款。付款后保持手机解锁，点击上方按钮，系统会自动读取成交并回填商龙。':
   c.legacy?'先核对旧单，避免重复付款。':ready?
   '可以在快驴调整商品或分次付款。付款后保持手机解锁，点击上方按钮，系统会自动回填商龙。':
   '请先复核替代、缺项及数量差异。接管后可在快驴手动调整本单。'));
}
function receiptChoices(c,panel,canEdit){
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
   d.append(tag('p',item.name+' · '+item.spec+' × '+item.count+' · '+money(item.net)),
    tag('small',(item.supplier||'供应商未显示')+' · 标价 '+money(item.listed)+' · 商品优惠 '+money(item.discount)));
  }
  for(const [k,v] of Object.entries(r.summary))d.append(tag('small',k+' '+money(v)));
  block.append(d);panel.append(block);
 }
 if(canEdit){
  const submit=buttonFor(c.reconciliation?'重新选择并对账':'按所选订单对账',()=>{
   const references=checks.filter(([mark])=>mark.checked&&!mark.disabled).map(([,ref])=>ref);
   if(!references.length)throw Error('请选择本次购买的已付款订单，可多选');
   if(c.reconciliation&&!confirm('重新选择订单会生成新对账版本，原有分配和确认将失效。继续？'))return;
   return changeDeal(c,'choose-receipts',{references});
  });
  submit.disabled=!checks.some(([mark])=>!mark.disabled);
  panel.append(tag('small','分次付款或多供应商拆单可多选。主单和子单只选一层。'),toolsRow(submit));
 }
}
function allocationEditor(c,actual,original,changed,readOnly){
 const box=tag('div','','purchaseLine'), it=actual.item, fields=[];
 box.append(tag('b',it.name+' · '+it.spec+' × '+it.count),
   tag('small',actual.key+' · '+(it.supplier||'供应商未显示')+' · 订单行金额 '+money(it.net)));
 if(actual.changes.length)box.append(tag('p',actual.changes.join(' · '),'attention'));
 if(readOnly){
  box.append(tag('p','净实付 '+money(actual.net)+(actual.mapped.exclude?' · 已排除':'')));
  for(const p of actual.mapped.allocations)box.append(tag('small','归属 '+p.code+' '+original[p.code].name+' · '+p.count+' 份 · '+money(p.amount)));
  return {box};
 }
 const exclude=field(actual.mapped.exclude,'checkbox'), net=field(actual.net);
 const area=tag('div','');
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
  const part={code,count,amount,equivalent};
  fields.push(part);
  const remove=buttonFor('移除分配',()=>{
   fields.splice(fields.indexOf(part),1);row.remove();changed();
  },'quiet');
  const eq=entry('已核实每内袋或单包装销售份对应原单一袋或一包',equivalent);
  const update=()=>{eq.hidden=!['包','袋'].includes(original[code.value]?.unit);if(eq.hidden)equivalent.checked=false};
  code.onchange=()=>{equivalent.checked=false;update()};update();
  row.append(entry('归属原品项',code),toolsRow(entry('购买份数',count),entry('分配金额（元）',amount),remove),eq);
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
    data.allocations.push({code:p.code.value,count:p.count.value.trim(),amount:p.amount.value.trim(),equivalent:p.equivalent.checked});
   }
  }
  return [actual.key,data];
 };
 return {box,read};
}

function reconcilePanel(c,panel,readOnly){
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
 const changed=()=>{dirty.hidden=false;approval.disabled=send.disabled=true};
 const editors=data.actual.map(a=>allocationEditor(c,a,data.original,changed,readOnly));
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
 for(const row of data.lines){
  const details=productCell(row.name,row.code);
  for(const p of row.allocations)details.append(tag('small',p.item+' · '+p.name+' '+p.spec+' × '+p.count+' · '+p.qty+row.unit+' · '+money(p.amount)+(p.note?' · '+p.note:'')));
  if(!row.allocations.length)details.append(tag('span','未采购 · 本单按0回填','attention'));
  const ordered=row.ordered+row.unit;
  dataRow(body,[details,ordered,actualQty(ordered,row.qty+row.unit),row.price?'¥'+row.price:'未采购',money(row.amount)]);
 }
 panel.append(lines);
 if(data.lines.some(row=>!row.allocations.length)) panel.append(tag('p','有未采购品项：确认本版对账后，商龙将按发货数量 0、含税单价 0、价税合计 0 回填；不套用原订货量或估价。','attention'));
 const totals=tag('div','','sumGrid');
 for(const [label,key] of [['商品实付','goods'],['运费','freight'],['其他费用','fees'],['快驴实付','paid'],['已排除','excluded'],['商龙回填','total']]){
  const el=tag('div','');el.append(tag('small',label),tag('strong',money(data[key])));totals.append(el);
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
 const done=c.phase==='已完成';
 const saved=disclosure(c.demandOnly?'查看原始采购需求':'查看付款前建议 · '+money(c.total));packLines(c,saved);
 panel.append(saved,tag('small','付款声明 '+c.declared+' · 本店订单保护中'));
 if(c.message)panel.append(tag('p',c.message,c.phase==='异常挂起'?'attention':''));
 if(done){
  const d=c.reconciliation?.data;
  panel.append(tag('p','已自动回填商龙并核实发货。','pass'));
  if(d)panel.append(tag('small','商龙回填合计 '+money(d.total)+' 元 · 已排除 '+money(d.excluded)+' 元 · '+d.lines.filter(x=>!x.allocations.length).length+' 项未采购按 0 回填'));
 }else if(locked){
  panel.append(tag('p','系统正在自动回填商龙，无需操作；稍候会自动显示结果。','subtle'));
  panel.append(toolsRow(buttonFor('只读查询发货结果',()=>changeDeal(c,'query-shipment'))));
 }else{
  panel.append(tag('p','系统会自动读取成交、用内置模型匹配原单需求并回填商龙，不需要人工分配。','subtle'));
  if(['等待选择购买订单','对账中','等待确认差异','成交已核验'].includes(c.phase)){
   panel.append(toolsRow(buttonFor('继续自动回填',()=>changeDeal(c,'auto-fill'))));
  }
  if(c.phase==='异常挂起'||c.phase==='等待确认差异'){
   panel.append(toolsRow(buttonFor('重新读取购买记录',()=>{
    if(confirm('将重新打开快驴订单详情，已有对账确认将失效。继续？'))return changeDeal(c,'reread');
   },'quiet')));
  }
 }
 const details=disclosure('查看回填明细（只读）');
 if(c.receipts?.length)receiptChoices(c,details,false);
 if(c.reconciliation)reconcilePanel(c,details,true);
 panel.append(details);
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
  const title=c.legacy?'旧版订单 · 请核对付款状态':c.declared?c.phase:
    c.demandOnly?'采购需求已读取，等待人工采购及付款':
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
