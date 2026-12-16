'use strict';
const fs=require('node:fs/promises');
const path=require('node:path');
const {execFile}=require('node:child_process');
const run=require('node:util').promisify(execFile);
const {Notice}=require('./edi.cjs');

// 只从当前 Windows 用户的 DPAPI 文件读取。命令行、日志和工作台接口均不接收密码。
async function localLogin(){
  if(process.platform!=='win32'||!process.env.LOCALAPPDATA)return null;
  const file=path.join(process.env.LOCALAPPDATA,'KuailvHelper','supplier-login.dpapi');
  try{await fs.access(file)}catch(e){if(e.code==='ENOENT')return null;throw new Notice('无法读取本机供货商登录配置')}
  const script=String.raw`
    $ErrorActionPreference='Stop'
    Add-Type -AssemblyName System.Security
    $path=Join-Path (Join-Path $env:LOCALAPPDATA 'KuailvHelper') 'supplier-login.dpapi'
    $b=[Security.Cryptography.ProtectedData]::Unprotect([IO.File]::ReadAllBytes($path),$null,[Security.Cryptography.DataProtectionScope]::CurrentUser)
    [Console]::OpenStandardOutput().Write($b,0,$b.Length)
  `;
  try{
    const exe=path.join(process.env.SystemRoot,'System32','WindowsPowerShell','v1.0','powershell.exe');
    const {stdout}=await run(exe,['-NoProfile','-NonInteractive','-Command',script],{
      encoding:'utf8',windowsHide:true,timeout:10000,maxBuffer:16384
    });
    const data=JSON.parse(stdout.replace(/^\uFEFF/,''));
    if(typeof data.account==='string'&&data.account&&typeof data.password==='string'&&data.password)return data;
  }catch{}
  throw new Notice('当前 Windows 账户无法解密供货商登录配置，请重新配置');
}
module.exports={localLogin};
