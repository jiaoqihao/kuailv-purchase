'use strict';
// 离线页面测试。所有工作台指令仅记录到内存。
const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const script=new vm.Script(fs.readFileSync(require.resolve('../procurement-ui.js'),'utf8'));
function makeUI(){
 const state={calls:[],rows:[],dialogs:[],allow:false};
 function tag(type,text='',cls=''){
  return {type,text,cls,children:[],append(...parts){this.children.push(...parts)},addEventListener(){},
   focus(){state.focus=this},scrollIntoView(){state.target=this}};
 }
 const ctx={tag,Option:function(text,value){return {...tag('option',text),value}},
  document:{createTextNode:text=>tag('text',text)},
  confirm(msg){state.dialogs.push(msg);return state.allow},
  dataTable:()=>({...tag('table'),createTBody:()=>({})}),dataRow:(_,values)=>state.rows.push(values)};
 script.runInNewContext(ctx);
 ctx.changeDeal=(_,action,data)=>state.calls.push({action,...data});
 const panel=tag('article');
 function all(el){return [el,...el.children.flatMap(all)]}
 const nodes=()=>all(panel);
 const jump=name=>nodes().find(x=>x.cls==='issueLink'&&x.text.includes(name));
 const button=name=>nodes().find(x=>x.type==='button'&&x.text===name);
 return {ctx,panel,state,nodes,jump,button};
}
function review(name,status,props={}){
 return {original:{name,qty:'7',unit:'斤'},code:name,status,
  selected:{title:name,package:'3斤/袋',count:2,actual:'6',unit:'斤',total:'6.4'},...props};
}
test('复查清单优先提示未核实商品，已接受差异仍可定位，无差异项目不出现',async()=>{
 const {ctx,panel,state,nodes,jump,button}=makeUI();
 const reviews=[review('包菜','数量偏差'),review('大馒头','信息不足',{verified:false,selected:{}}),
  review('花菜','品种替代',{accepted:true}),review('香菜','完全符合',{accepted:true,selected:{title:'香菜'}})];
 ctx.reviewPanel({reviews},panel);
 const links=nodes().filter(v=>v.cls==='issueLink');
 assert.equal(links.length,3);
 assert.equal(links[0],jump('大馒头'));
 assert.match(jump('包菜').text,/7斤 → 6斤/);
 assert.match(jump('花菜').text,/已接受.*品种替代/);
 assert.equal(button('全部接受').disabled,true);
 jump('大馒头').onclick();
 assert.equal(state.target,state.focus);
 assert.match(state.focus.children[0].children[0].text,/大馒头/);
 assert.deepEqual(state.calls,[]);
});
test('分批估算显示每份警示，禁止批量接受，取消逐行确认不会提交',async()=>{
 const {ctx,panel,state,nodes,jump,button}=makeUI();
 const v=review('馒头','包装替代');
 v.selected.portions=[{...v.selected,estimated:true,warning:'每袋估算 10 个，请核实'}];
 ctx.reviewPanel({reviews:[v]},panel);
 assert.match(jump('馒头').text,/估算/);
 assert.ok(nodes().some(x=>x.cls==='attention'&&x.text.includes('每袋估算 10 个')));
 await button('全部接受').onclick();
 await button('接受').onclick();
 assert.deepEqual(state.calls,[]);
 assert.equal(state.dialogs.length,1);
 state.allow=true;
 await button('接受').onclick();
 assert.deepEqual(state.calls,[{action:'review-line',op:'accept',code:'馒头'}]);
});
function line(code,ordered,qty,allocations){
 return {code,name:'品项'+code,unit:'个',ordered,qty,allocations,price:'1',amount:qty};
}
function purchase(n,code){
 return {key:'KL1/'+n,item:{name:'实购'+n,spec:'1kg/袋',count:1,net:'4.28'},net:'4.28',changes:[],
  mapped:{exclude:false,allocations:code?[{code,count:'1',amount:'4.28'}]:[]}};
}
function render(ui,actual,lines){
 const original=Object.fromEntries(lines.map(l=>[l.code,{...l,qty:l.ordered}]));
 const data={actual,original,lines,problems:['模拟核对提示']};
 ui.ctx.reconcilePanel({reconciliation:{version:7,data}},ui.panel,false);
}
test('同一原单有多笔成交时，部分换算失败不能展示为最终金额，能定位需补个数的行',()=>{
 for(const legacy of [true,false]){
  const ui=makeUI(),first=purchase(1,'A'),second=purchase(2,'A');
  first.mapped.allocations[0].piecesPerPack='10';
  if(!legacy)second.conversionIssues=[{code:'A',reason:'缺少每袋个数'}];
  render(ui,[first,second],[line('A','20','10',[{item:'KL1/1',qty:'10'}]),line('B','3','0',[])]);
  assert.match(ui.jump('品项A').text,/核实每袋个数.*第 2 行/);
  ui.jump('品项A').onclick();
  assert.equal(ui.state.focus.inputMode,'numeric');
  assert.equal(ui.state.focus.value,'');
  assert.equal(ui.state.rows[0][4],'待换算');
  assert.equal(ui.state.rows[1][4],'¥0.00');
  assert.deepEqual(ui.state.calls,[]);
 }
});
test('销售规格只写 1 袋也能在已归属的行补件数',()=>{
 const ui=makeUI(),row=purchase(1,'A');
 row.item.spec='1袋';
 row.conversionIssues=[{code:'A',reason:'缺少内装数量'}];
 render(ui,[row],[line('A','10','0',[])]);
 ui.jump('品项A').onclick();
 assert.equal(ui.state.focus.inputMode,'numeric');
 assert.equal(ui.state.focus.value,'');
 assert.deepEqual(ui.state.calls,[]);
});
test('区分待归属、缺购和实配偏差，点击定位不改数据',()=>{
 const ui=makeUI(),actual=[purchase(1,'A'),purchase(2)],lines=[line('A','4','2',[{item:'KL1/1',qty:'2'}]),line('B','6','0',[])];
 const before=JSON.stringify([actual,lines]);
 render(ui,actual,lines);
 assert.equal(ui.state.rows[1][2],'待核对');
 assert.match(ui.jump('品项A').text,/4个 → 2个/);
 ui.jump('实购2').onclick();
 assert.equal(ui.state.focus.type,'select');
 assert.deepEqual(ui.state.calls,[]);
 assert.equal(JSON.stringify([actual,lines]),before);
});
test('优惠分摊尚未填写的已归属行不会被误报为包装换算失败',()=>{
 const ui=makeUI(),row=purchase(1,'A');
 row.needsAllocation=true;row.net='';row.mapped.allocations[0].amount='';
 render(ui,[row],[line('A','10','0',[])]);
 assert.equal(ui.state.rows[0][4],'待核对');
 assert.equal(ui.jump('品项A'),undefined);
 ui.jump('实购1').onclick();
 assert.equal(ui.state.focus.inputMode,'decimal');
 assert.deepEqual(ui.state.calls,[]);
});
