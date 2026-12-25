# 安装与换机

## Windows x64 一次安装

1. 完整解压 `kuailv-direct-purchase-windows-x64.zip`，双击解压目录内的 `安装技能.cmd`。也可以把完整的 `kuailv-direct-purchase` 文件夹放进 `%CODEX_HOME%\skills`。未设置 `CODEX_HOME` 时使用 `%USERPROFILE%\.codex\skills`。重新打开 Codex 会话后调用 `$kuailv-direct-purchase`。
2. 安装包含 Windows x64 程序、Python 运行依赖、Node.js、Playwright、Chromium Headless Shell、ADB、UIAutomator2 安卓辅助组件及流程源码。用于正式采购时电脑要能访问商龙，手机要能访问快驴。安装在 ARM 或 32 位 Windows 前应换用适合该架构的构建。
3. 在手机安装并登录快驴，打开 USB 调试，用数据线连接。首次让手机信任这台电脑，并保持竖屏解锁、快驴在前台。插入多台设备时只保留本次那台；若 Windows 无法识别手机，先检查数据线、USB 模式及手机厂商的驱动。
4. 在新电脑自己的终端运行 `login`，输入商龙账号密码。已有该 Windows 用户的商龙加密配置时直接使用。首次在新电脑选择快驴已有门店，或放入自己的门店映射配置。

```powershell
$skill = Join-Path $(if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }) 'skills\kuailv-direct-purchase'
$cli = Join-Path $skill 'scripts\runtime\KuailvSkill.exe'
& $cli doctor
& $cli login
& $cli self-test
```

`doctor` 查看 ADB、USB 授权、快驴前台及商龙配置状态。`self-test` 在隔离环境中运行模拟导出、虚拟购物车、模拟付款与商龙回填。演练无需接手机。账号密码应在本机终端输入，显示隐藏。更换账号时用 `login --replace`。

更新时完整解压新版，运行新版的 `安装技能.cmd`。安装器先验证新程序可启动，再切换版本，可回退的旧版本保存在 Codex 配置目录的 `skill-backups`。已配置的商龙账号、门店映射和未完订单从本机运行数据继续使用。

## 数据位置和换机

本机运行数据位于 `%LOCALAPPDATA%\KuailvHelper`。商龙凭据由当前 Windows 用户的 DPAPI 加密。门店映射在 `private\stores.json`，完整地址对照可在 `private\addresses.json` 配置，采用原工作台格式。安装包只携带程序、依赖和说明。门店资料、截图、账号和订单状态均由目的电脑本地使用。

门店映射可手动带到授权的新电脑。`stores.json` 格式为 `[{"organization":"示例机构","warehouse":"示例仓库","app":"快驴已有门店全名"}]`。`addresses.json` 格式为 `[{"app":"快驴已有门店全名","address":"实际快驴订单上的完整地址"}]`。没有映射时按原单指定 `--store`，使用 `stores` 核对已有门店。

同一张尚在加购的原单请在本机完成。换机后需要回填已经人工付款的订单时，用 `attach-paid` 重新读取原单，再根据手机里的实际成交记录对账。新电脑不会自动知道另一台电脑的点击进度。遇到部分加购、同款已在车内或商龙提交待核实时，先回读现场状态，避免把同单再加一次。
