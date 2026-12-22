'use strict';
// 完全离线渲染付款后面板，只捕获操作名，不连接工作台、手机或商龙。
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const script=new vm.Script(fs.readFileSync(require.resolve('../procurement-ui.js'),'utf8'));

function tag(type,text=''){
  return {type,text,children:[],append(...items){this.children.push(...items)}};
}
function all(el){return [el,...el.children.flatMap(all)]}
function version(confirmed=true){
  return {version:7,digest:'demo',confirmed,data:{actual:[],lines:[],problems:[],
    total:'12.3',receipt_hashes:{KL0001:'x'}}};
}
function render(phase,props={}){
  const panel=tag('article'),calls=[],dialogs=[];
  let accept=false;
  const ui={tag,confirm(message){dialogs.push(message);return accept},
    dataTable(){return {...tag('table'),createTBody(){return tag('tbody')}}}};
  script.runInNewContext(ui);
  ui.changeDeal=(_,action,args)=>calls.push({action,...args});
  ui.afterPayment({phase,stage:'cart_ready',declared:'演练',order:'TEST',store:'演练东店',
    processing:false,packs:[],receipts:[],...props},panel);
  assert.deepEqual(calls,[]);
  const buttons=all(panel).filter(el=>el.type==='button'&&!el.disabled);
  return {calls,dialogs,labels:buttons.map(el=>el.text),
    async click(label,approved=false){
      accept=approved;
      const button=buttons.find(el=>el.text===label);
      assert.ok(button,label);
      await button.onclick();
    }};
}

test('读单、对账异常中断后仅提供重新读取，取消不提交',async()=>{
  for(const phase of ['读取购买记录','对账中','异常挂起','等待选择购买订单']){
    const p=render(phase);
    assert.deepEqual(p.labels,['重新读取购买记录']);
    await p.click(p.labels[0]);
    assert.deepEqual(p.calls,[]);
    await p.click(p.labels[0],true);
    assert.deepEqual(p.calls,[{action:'reread'}]);
  }
});

test('本单排队时不重复请求，空闲时旧的自动对账申请不阻挡人工核对',async()=>{
  for(const phase of ['读取购买记录','等待选择购买订单','等待确认差异','成交已核验','商龙回填中','等待核实发货结果']){
    assert.deepEqual(render(phase,{processing:true,reconciliation:version()}).labels,[]);
  }
  const p=render('等待确认差异',{matching:true,reconciliation:version(false)});
  assert.ok(p.labels.includes('保存分配并重新计算'));
  await p.click('仅自动对账（不发货）');
  assert.deepEqual(p.calls,[{action:'auto-reconcile'}]);
});

test('已确认版本使用明确的发货操作，也允许取消原确认后重读',async()=>{
  const p=render('成交已核验',{reconciliation:version()});
  assert.ok(p.labels.includes('重新读取购买记录'));
  assert.ok(!p.labels.includes('继续自动回填'));
  await p.click('按成交明细回填并发货');
  assert.deepEqual(p.calls,[]);
  await p.click('按成交明细回填并发货',true);
  assert.deepEqual(p.calls,[{action:'ship-deal',version:7,digest:'demo'}]);
});

test('回填在提交前中断，须再次明确确认才恢复',async()=>{
  const p=render('商龙回填中',{reconciliation:version()});
  assert.deepEqual(p.labels,['恢复回填并发货']);
  await p.click(p.labels[0]);
  assert.match(p.dialogs[0],/第 7 版.*12\.30.*真实发货/);
  assert.deepEqual(p.calls,[]);
  await p.click(p.labels[0],true);
  assert.deepEqual(p.calls,[{action:'resume-deal'}]);
  assert.deepEqual(render('商龙回填中',{reconciliation:version(false)}).labels,[]);
  assert.deepEqual(render('等待核实发货结果',{reconciliation:version()}).labels,[]);
});

test('可能已经发货的单据始终只能查询',async()=>{
  for(const phase of ['商龙回填中','等待核实发货结果']){
    for(const stage of ['cart_filling','paid']){
      const p=render(phase,{stage,reconciliation:version()});
      assert.deepEqual(p.labels,['只读查询发货结果']);
      await p.click(p.labels[0]);
      assert.deepEqual(p.calls,[{action:'query-shipment'}]);
    }
  }
});

test('个数仅由人工填写，重新显示时保留，切换归属时清空',()=>{
  const ctx={tag,document:{createTextNode:text=>tag('text',text)},
    Option:function(text,value){return {...tag('option',text),value}}};
  script.runInNewContext(ctx);
  ctx.tag=(...args)=>({...tag(...args),addEventListener(){}});
  const original={A:{name:'大馒头',qty:'10',unit:'个'},B:{name:'小馒头',qty:'2',unit:'袋'}};
  const actual={key:'KL/1',item:{name:'老面馒头',spec:'1kg/袋',count:1,net:'4.28'},
    changes:[],net:'4.28',mapped:{exclude:false,allocations:[{code:'A',count:'1',amount:'4.28'}]}};
  const editor=()=>ctx.allocationEditor({},actual,original,()=>{},false);
  const field=e=>all(e.box).find(v=>v.inputMode==='numeric');
  const first=editor();
  assert.equal(field(first).value,'');
  assert.equal(first.read()[1].allocations[0].piecesPerPack,undefined);
  field(first).value='1.5';
  assert.throws(()=>first.read(),/正整数/);
  field(first).value='10';
  actual.mapped=first.read()[1];
  assert.equal(actual.mapped.allocations[0].count,'1');
  const next=editor();
  assert.equal(field(next).value,'10');
  const select=all(next.box).find(v=>v.type==='select');
  select.value='B';select.onchange();
  assert.equal(field(next).value,'');
  assert.equal(next.read()[1].allocations[0].piecesPerPack,undefined);
});

test('已归属但未换算的成交行不标未采购，真正未采购的行保留零回填提示',()=>{
  const rows=[],ctx={tag,dataTable:()=>({...tag('table'),createTBody:()=>({})}),
    dataRow:(_,values)=>rows.push(values)};
  script.runInNewContext(ctx);
  ctx.allocationEditor=()=>({box:tag('div')});
  const v=version(false);
  v.data.actual=[{item:{},mapped:{allocations:[{code:'A'}]}}];
  v.data.lines=['A','B'].map(code=>({code,name:'品项'+code,ordered:'1',qty:'0',
    price:'',amount:'0',unit:'个',allocations:[]}));
  v.data.problems=['包装不明'];
  const panel=tag('article');
  ctx.reconcilePanel({reconciliation:v},panel,true);
  assert.equal(rows[0][2],'待换算');
  assert.match(rows[0][0].children.at(-1).text,/已归属/);
  assert.match(rows[1][0].children.at(-1).text,/未采购/);
  assert.equal(rows[1][4],'¥0.00');
});
