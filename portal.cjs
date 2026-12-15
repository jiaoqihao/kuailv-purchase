'use strict';
const {openSession, gotoSite, loginUrl, ordersUrl, assertSite, Notice, check, status} = require('./edi.cjs');
const fs = require('node:fs/promises');
const path = require('node:path');
const {download}=require('./extract.cjs');
async function authenticate(page, user) {
  await gotoSite(page,loginUrl);
  const pass=page.getByPlaceholder('密码',{exact:true});
  await pass.waitFor({timeout:18000});
  if(user){
    assertSite(page.url());
    const account=page.getByPlaceholder('账号',{exact:true});
    check(await pass.getAttribute('type')==='password' && await account.count()===1,
      '网站登录控件有变化，请在浏览器中手动登录');
    await account.fill(user.account);
    assertSite(page.url());
    await pass.fill(user.password);
    assertSite(page.url());
    await page.getByText(/^\s*登\s*录\s*$/).click();
  }
  try {await pass.waitFor({state:'hidden',timeout:user?12000:240000});}
  catch {throw new Notice('本次未完成登录。请检查账号密码或在浏览器中手动完成验证');}
  assertSite(page.url());
  await page.getByText('单据列表',{exact:true}).first().waitFor({timeout:16000});
  await gotoSite(page,ordersUrl);
  await page.getByText('订货数据导出',{exact:true}).first().waitFor({timeout:16000});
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
async function main() {
  const [day, dir] = process.argv.slice(2);
  let stage='启动浏览器';
  try{
    const buf=[];
    if (!process.stdin.isTTY) for await(const c of process.stdin) buf.push(c);
    const data=Buffer.concat(buf).toString('utf8');
    const user=data?.trim()?JSON.parse(data):null;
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
module.exports={authenticate,describe,main};
