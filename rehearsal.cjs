'use strict';
// 独立的演练进程。浏览器离线运行，所有页面和工作簿都由本地构造。
const {launchSession,loginUrl}=require('./edi.cjs');
const {serve}=require('./portal.cjs');
const fs=require('node:fs/promises');
const path=require('node:path');
async function offline(_, {day,dir}){
  const book=await fs.readFile(path.join(dir,'example.xlsx'),'base64');
  const html=(await fs.readFile(path.join(__dirname,'rehearsal.html'),'utf8'))
    .replaceAll('DATE_TOKEN',day).replace('BOOK_TOKEN',book);
  const session=await launchSession(true);
  const context=session.page.context();
  await context.setOffline(true);
  await context.route('**/*',r=>{
    const u=new URL(r.request().url());
    return r.request().isNavigationRequest() && u.origin+u.pathname===loginUrl.split('#')[0]
      ? r.fulfill({contentType:'text/html; charset=utf-8',body:html}) : r.abort();
  });
  return {...session,offline:true};
}
if(require.main===module)serve(process.stdin,process.stdout,offline,true);
module.exports={offline};
