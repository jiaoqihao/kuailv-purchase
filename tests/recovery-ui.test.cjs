'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const uiText=fs.readFileSync(require.resolve('../procurement-ui.js'),'utf8');
const home=fs.readFileSync(require.resolve('../home.html'),'utf8');
const script=new vm.Script(uiText);

function tag(type,text=''){
 return {type,text,children:[],dataset:{},classList:{add(){}},
  append(...items){this.children.push(...items)},
  replaceChildren(...items){this.children=items}};
}
function walk(node){return [node,...node.children.flatMap(walk)]}
function buttons(panel){return walk(panel).filter(v=>v.type==='button'&&!v.disabled)}
function setup(extra={}){
 const section=tag('section'),calls=[];
 const ctx={tag,$:()=>section,confirm:()=>true,engineNames:{agent:'智能体采购'},...extra};
 script.runInNewContext(ctx);
 ctx.changeDeal=(c,op,data)=>calls.push([c.order,op,data?.op]);
 return {section,calls,ctx};
}
test('工作台内联脚本拼装后可解析',()=>{
 const inline=home.split('<script>')[1].split('</script>')[0].replace('/*PROCUREMENT*/',()=>uiText);
 new vm.Script(inline);
});
test('带有未核实加购记录的待付款单可直接登记成交',async()=>{
 const {section,calls,ctx}=setup();
 const c={order:'A',phase:'等待人工付款',total:null,differences:{cartUnverified:'未核实'},
  reviews:[{code:'1',original:{name:'菜',qty:'2',unit:'斤'},status:'信息不足',selected:{}}]};
 ctx.reviewBeforePayment(c,section);
 const options=buttons(section).map(b=>b.text);
 assert.ok(!options.includes('全部接受'));
 assert.ok(!options.includes('标记人工处理'));
 assert.ok(!options.includes('人工接管购物车'));
 assert.ok(options.includes('已付款 · 一键回填商龙'));
 assert.doesNotMatch(walk(section).map(v=>v.text).join(' '),/¥0\.00|null 元/);
 await buttons(section).find(b=>b.text==='我已付款，仅核对').onclick();
 assert.deepEqual(calls,[['A','manual-paid',undefined]]);
});
test('保留本单时提供定向恢复和转人工选项，跨日或关闭自动采购则不能恢复加购',async()=>{
 const {section,calls,ctx}=setup();
 const c={order:'A',store:'测试店',engine:'agent',today:true,phase:'执行加购',updated:'09:00'};
 ctx.renderBuilds([c],true);
 assert.deepEqual(buttons(section).map(b=>b.text),['恢复本单加购','转待付款']);
 ctx.confirm=()=>false;
 await buttons(section)[0].onclick();
 assert.deepEqual(calls,[]);
 ctx.confirm=()=>true;
 await buttons(section)[0].onclick();
 assert.deepEqual(calls,[['A','resume-build',undefined]]);
 for(const [today,automatic] of [[false,true],[true,false]]){
  ctx.renderBuilds([{...c,today}],automatic);
  assert.deepEqual(buttons(section).map(b=>b.text),['转待付款']);
 }
 await buttons(section)[0].onclick();
 assert.deepEqual(calls[1],['A','review-build',undefined]);
 ctx.renderBuilds([],true);
 assert.equal(section.hidden,true);
});
test('读取响应体超时可恢复，写请求超时绝不自动重放',async()=>{
 let timer,requests=0;
 const {ctx}=setup({AbortController,init:{token:'test'},
  setTimeout(fn){timer=fn;return 1},clearTimeout(){timer=null},
  async fetch(url,{signal}){
   requests++;
   return {ok:true,json(){return new Promise((resolve,reject)=>{
    signal.addEventListener('abort',()=>reject(new Error('aborted')));
    timer();
   })}};
  }});
 await assert.rejects(ctx.detailRequest('status',{}),/超时/);
 await assert.rejects(ctx.detailRequest('one-click-backfill',{}),/结果待核实.*勿重复提交/);
 assert.equal(requests,2);
 assert.equal(timer,null);
 ctx.fetch=async()=>({ok:true,json:async()=>({running:false})});
 assert.equal((await ctx.detailRequest('status',{})).running,false);
});
for(const takeover of [false,true]) test(takeover?'浏览器在自动加购中直接接管':'浏览器暂停并保留进度，转待付款后无需二次复查',
 {skip:!process.env.EDI_FIXTURE,timeout:35000},async t=>{
 const {spawn}=require('node:child_process');
 const {once}=require('node:events');
 const {openSession}=require('../edi.cjs');
 const boot=[
  "import workbench as w, tempfile, time",
  "from tests.test_direct import DirectTests",
  "from purchase import cancellation",
  "temp=tempfile.TemporaryDirectory();w.DATA=w.Path(temp.name)",
  "w.advisor.environment_key=lambda: ''",
  "def offline(self,report,*,confirmed_order=None):",
  "    assert not confirmed_order",
  "    case=DirectTests('test_cart_mismatch'); case.setUp()",
  "    try:",
  "        case.line.update(qty='15')",
  "        self.phone=case.phone",
  "        self.workflow.batch_enabled=False",
  "        def observe(stage,message):",
  "            report(stage,message)",
  "            if '已加 1/' in message:",
  "                for _ in range(300):",
  "                    if cancellation.current().requested: break",
  "                    time.sleep(.05)",
  "        result=self.process(case.plan,observe)",
  `        assert result[0]=='${takeover?'taken_over':'paused'}' and self.phone.counts=={case.winner.sku:1}`,
  "        return result",
  "    finally: case.doCleanups()",
  "w.Pipeline.run=offline",
  "w.main()"
 ].join('\n');
 const child=spawn('python',['-B','-X','utf8','-c',boot,'--interactive','--port','0','--no-browser'],{
  cwd:require('node:path').resolve(__dirname,'..'),windowsHide:true,stdio:['ignore','pipe','inherit']});
 t.after(()=>child.kill());
 const [line]=await once(child.stdout,'data');
 const base=line.toString().match(/http:\/\/127\.0\.0\.1:\d+\//)[0];
 await openSession(true,async page=>{
  const errors=[],posts=[];
  page.on('pageerror',e=>errors.push(e.message));
  page.on('request',req=>posts.push(new URL(req.url()).pathname));
  await page.goto(base);
  await page.locator('#start').click();
  await page.locator('#message').filter({hasText:'已加 1/'}).waitFor({timeout:12000});
  page.once('dialog',d=>d.accept());
  await page.getByRole('button',{name:takeover?'停止自动采购并接管':'暂停并保留进度'}).click();
  if(takeover){
   await page.getByRole('heading',{name:'已转人工采购 · 等待付款'}).waitFor();
   await page.getByRole('table',{name:'原始采购需求'}).waitFor();
   await page.setViewportSize({width:375,height:812});
  }else{
   await page.getByRole('button',{name:'恢复本单加购'}).waitFor();
   await page.reload();
   await page.setViewportSize({width:375,height:812});
   const review=page.getByRole('button',{name:'转待付款'});
   await review.waitFor();
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
   page.once('dialog',d=>d.accept());
   await review.click();
  }
  const pay=page.getByRole('button',{name:'已付款 · 一键回填商龙'});
  await page.getByRole('button',{name:'我已付款，仅核对'}).waitFor();
  assert.equal(await page.getByRole('button',{name:'人工接管购物车'}).count(),0);
  assert.equal(await pay.isEnabled(),true);
  await page.reload();
  await pay.waitFor();
  assert.equal(await pay.isEnabled(),true);
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
  assert.deepEqual(posts.filter(s=>/backfill|paid|ship-deal/.test(s)),[]);
  assert.deepEqual(errors,[]);
 });
});
test('采购记录挂起时不影响进度刷新，异常后仍安排下一次轮询',async()=>{
 const timers=[];
 const ctx={setTimeout(fn,ms){timers.push([fn,ms])}};
 new vm.Script(home.slice(home.indexOf('async function poll('),home.indexOf('if(!init.dailySchedule)'))).runInNewContext(ctx);
 let release;
 const stalled=ctx.poll(()=>new Promise(resolve=>{release=resolve}));
 await ctx.poll(async()=>{});
 assert.equal(timers.length,1);
 await assert.rejects(ctx.poll(async()=>{throw Error('offline')}),/offline/);
 assert.equal(timers.length,2);
 release();
 await stalled;
 assert.equal(timers.length,3);
});
