'use strict';
const {openSession, launchSession, gotoSite, loginUrl, ordersUrl, assertSite, Notice, check, status} = require('./edi.cjs');
const {createInterface}=require('node:readline');
const fs = require('node:fs/promises');
const path = require('node:path');
const {download}=require('./extract.cjs');
function inApp(url) {
  return new URL(url).hash.startsWith('#/main/');
}
async function login(page, user) {
  if (page.url()!==loginUrl) await gotoSite(page,loginUrl);
  const pass=page.getByPlaceholder('密码',{exact:true});
  await pass.waitFor({timeout:18000});
  assertSite(page.url());
  if(user){
    check(page.url()===loginUrl,'登录地址发生变化，未自动填写');
    const account=page.getByPlaceholder('账号',{exact:true});
    check(await pass.getAttribute('type')==='password' && await account.count()===1,
      '网站登录控件有变化，请在浏览器中手动登录');
    await account.fill(user.account);
    assertSite(page.url());
    check(page.url()===loginUrl,'登录地址发生变化，未自动填写密码');
    await pass.fill(user.password);
    assertSite(page.url());
    check(page.url()===loginUrl,'登录地址发生变化，未提交');
    await page.getByText(/^\s*登\s*录\s*$/).click();
  }
  try {await pass.waitFor({state:'hidden',timeout:user?12000:240000});}
  catch {throw new Notice('本次未完成登录。请检查账号密码或在浏览器中手动完成验证');}
  assertSite(page.url());
  await page.getByText('单据列表',{exact:true}).first().waitFor({timeout:16000});
}
async function authenticate(page, user) {
  if(page.url()!=='about:blank') assertSite(page.url());
  const reuse=inApp(page.url());
  if(!reuse) await login(page,user);
  assertSite(page.url());
  await gotoSite(page,ordersUrl);
  try {
    await page.getByText('订货数据导出',{exact:true}).first().waitFor({timeout:20000});
  } catch {
    assertSite(page.url());
    if(user&&reuse&&page.url()===loginUrl)return authenticate(page,user);
    if(!inApp(page.url())) throw new Notice('登录已失效，请重新查询以登录');
    throw new Notice('未找到订货数据导出，请确认当前账号的订单导出权限');
  }
  assertSite(page.url());
}
async function describe(page) {
  // Only control metadata; exclude account fields, customer data and order rows.
  console.log('订单筛选项',await page.locator('input:visible').evaluateAll(list=>list.slice(0,12).map(el=>({
    type:el.type,placeholder:el.placeholder,cls:el.className,
    display:/^(未处理|订货日期|收货日期|全部|[0-9年月日 /-]+)$/.test(el.value)?el.value:''
  }))));
  console.log('表头',await page.locator('th:visible').allInnerTexts());
  console.log('分页',await page.locator('.el-pagination:visible,.ant-pagination:visible,.ivu-page:visible').allInnerTexts());
  console.log('查询',await page.getByText('查询',{exact:true}).count(),'导出',await page.getByText('导出',{exact:true}).count());
}
// 工作台通过私有管道串行发送下载任务，沿用同一个标签页中的登录状态。
async function serve(input, output, launch=launchSession, allowShipment=false, credentials=async()=>null) {
  const requests=createInterface({input,crlfDelay:Infinity});
  let session,closing;
  const close=()=>{
    if(session){
      closing=session.browser.close().catch(()=>{});
      session=null;
    }
    return closing;
  };
  requests.once('close',close);
  try {
    for await(const line of requests) {
      const {day,dir,shipment,query,state}=JSON.parse(line);
      let stage='启动浏览器';
      try {
        const user=shipment?null:await credentials();
        if(!session || !session.browser.isConnected() || session.page.isClosed()) {
          await close();
          check(!shipment,'原登录窗口已关闭，不能向其他账号发货');
          session=await launch(false,{day,dir,autoLogin:!!user});
        }
        const {page}=session;
        await page.bringToFront();
        stage='登录或定位餐企订单页';
        if(shipment){
          check(allowShipment && shipment.day===day,'当前模式不允许提交发货');
          assertSite(page.url());
          check(inApp(page.url()),'原会话已过期，不能提交发货');
          stage='核对并回填原单';
          if(!page.url().startsWith(ordersUrl))await gotoSite(page,ordersUrl);
          const api=require('./shipment.cjs');
          await api.ship(page,shipment);
        } else {
          if(session.offline) await gotoSite(page,ordersUrl);
          else {
            check(user||!session.background||inApp(page.url()),'已有 Chrome 窗口，本机尚未配置自动登录，未另开浏览器');
            await authenticate(page,user);
          }
          if(query){
            check(allowShipment && query.day===day,'当前模式不允许查询发货状态');
            stage='只读核实商龙发货结果';
            const api=require('./shipment.cjs');
            const state=await (query.inspectState===true?api.readState(page,query):api.status(page,query));
            await fs.writeFile(path.join(dir,'status.json'),JSON.stringify({day,order:query.order,state}),{flag:'wx'});
          }else{
            stage='筛选指定日期未处理订单';
            await download(page,day,dir,s=>{stage=s},state||undefined);
          }
        }
        output.write('ok\n');
      } catch(e) {
        let message=e instanceof Notice?status(e):stage+'失败，请核对登录状态与网站页面';
        if(session?.page.isClosed()) message='下载窗口已关闭，请重新点击下载并登录';
        else if(session){
          try {assertSite(session.page.url());} catch {await close();}
        }
        await fs.writeFile(path.join(dir,'error.txt'),message);
        output.write('error\n');
      }
    }
  } finally {await close();}
}
async function main() {
  const [day, dir] = process.argv.slice(2);
  if(day==='--session') return serve(process.stdin,process.stdout,launchSession,
    dir==='direct'?'direct':dir==='production',require('./supplier-login.cjs').localLogin);
  let stage='启动浏览器';
  try{
    const buf=[];
    if (!process.stdin.isTTY) for await(const c of process.stdin) buf.push(c);
    const data=Buffer.concat(buf).toString('utf8');
    const user=data?.trim()?JSON.parse(data):await require("./supplier-login.cjs").localLogin();
    await openSession(!!user,async page=>{
      stage='登录或定位餐企订单页';
      await authenticate(page,user);
      if(day==='--check'){await describe(page);return;}
      stage='筛选当日未处理订单';
      await download(page,day,dir,s=>{stage=s});
    });
  }catch(e){
    const message=e instanceof Notice?status(e):stage+'失败，请核对网站页面和网络连接';
    if(dir)await fs.writeFile(path.join(dir,'error.txt'),message);
    else console.error(message);
    process.exitCode=1;
  }
}
if(require.main===module) main();
module.exports={authenticate,describe,main,serve};
