'use strict';
// Only used during compilation and installation of the internal Windows distribution.
// A transferable installer grants account access. The split key is NOT access control.
const {randomBytes,createCipheriv,createDecipheriv}=require('node:crypto');
const fs=require('node:fs');
const path=require('node:path');
const {execFileSync}=require('node:child_process');
const [mode,folder]=process.argv.slice(2);
function check(value){if(!value)throw Error('Invalid installer data');}
async function main(){
  const secret=path.join(folder,'login.key'), payload=path.join(folder,'login.bin');
  if(mode==='pack'){
    const data=await require('../supplier-login.cjs').localLogin();
    check(data?.account && data?.password);
    const key=randomBytes(32), iv=randomBytes(12);
    const cipher=createCipheriv('aes-256-gcm',key,iv);
    const body=Buffer.concat([cipher.update(JSON.stringify(data),'utf8'),cipher.final()]);
    fs.writeFileSync(secret,key,{flag:'wx'});
    fs.writeFileSync(payload,Buffer.concat([iv,cipher.getAuthTag(),body]),{flag:'wx'});
    return;
  }
  check(mode==='install');
  const raw=fs.readFileSync(payload);
  const cipher=createDecipheriv('aes-256-gcm',fs.readFileSync(secret),raw.subarray(0,12));
  cipher.setAuthTag(raw.subarray(12,28));
  const input=Buffer.concat([cipher.update(raw.subarray(28)),cipher.final()]);
  const data=JSON.parse(input);
  check(data.account && data.password);
  const dir=path.join(process.env.LOCALAPPDATA,'KuailvHelper');
  const target=path.join(dir,'supplier-login.dpapi');
  const program=path.join(process.env.SystemRoot,'System32','WindowsPowerShell','v1.0','powershell.exe');
  const script=String.raw`
    $ErrorActionPreference='Stop'
    Add-Type -AssemblyName System.Security
    $m=[IO.MemoryStream]::new()
    [Console]::OpenStandardInput().CopyTo($m)
    $bytes=[Security.Cryptography.ProtectedData]::Protect($m.ToArray(),$null,[Security.Cryptography.DataProtectionScope]::CurrentUser)
    [Console]::OpenStandardOutput().Write($bytes,0,$bytes.Length)
  `;
  const protectedBytes=execFileSync(program,['-NoProfile','-NonInteractive','-Command',script],
    {input,windowsHide:true,timeout:20000,stdio:['pipe','pipe','ignore']});
  check(protectedBytes.length>32);
  fs.mkdirSync(dir,{recursive:true});
  const localLogin=require(path.join(process.cwd(),'supplier-login.cjs')).localLogin;
  if(fs.existsSync(target)){
    const old=await localLogin();
    if(old.account!==data.account)throw Error('Another account already exists');
    if(old.password===data.password)return;
  }
  const temp=target+'.'+randomBytes(10).toString('hex');
  fs.writeFileSync(temp,protectedBytes,{flag:'wx'});
  fs.renameSync(temp,target);
  const readback=await localLogin();
  check(readback.account===data.account && readback.password===data.password);
}
main().catch(()=>{console.error('Login configuration failed');process.exitCode=1;});
