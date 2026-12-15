# 快驴采购助手

Windows 本地采购工作台，可下载当天未处理的餐企订单、按收货机构和入库仓库分组，并读取安卓手机上快驴当前页面的候选商品。

## 启动

准备 Python 3.12、Node.js 22 或更高版本、Google Chrome。在项目目录运行以下命令。

```powershell
python -m pip install -r requirements.txt
npm install
python workbench.py
```

也可以双击 `启动采购助手.cmd`，或将订单文件拖到该脚本上。工作台仅监听本机地址，关闭终端即可退出。

## 使用

1. 点击“下载今日未处理订单”，在弹出的 Chrome 窗口登录供货商平台。程序按北京时间筛选当天的订货日期，包含零金额订单，通过日期和订单号校验后保存到下载目录。
2. 也可以选择本地导出的 Excel 文件或程序生成的多页 ZIP。五列简表需要入库仓库、品项名称、单位、订货数量和收货机构。完整导出表还提供订单单号、品项编码等字段，支持提醒重复导入的订单。
3. 按门店绑定快驴中的完整店名。通过 USB 连接已授权调试的安卓手机，保持快驴在前台，搜索商品并展开规格。电脑需要能找到 Android SDK 的 `adb`，也可用环境变量 `KUAILV_ADB` 指定路径。
4. 在“选品比价”中读取候选，核对门店、商品、规格和整份价格。对可整包满足需求的商品，买过的款式比最低价贵 5% 以内时优先推荐，超过时提示人工选择。

当前手机功能限于读取页面和辅助选品。自动切店、加购与购物车回读仍在开发中。

## 本地数据

门店绑定和导入记录保存在 `%LOCALAPPDATA%\KuailvHelper`。可选的 `private/stores.json` 用来预设本机门店映射。原始订单、预览和本机配置均已列入 Git 忽略规则。

## 验证

```powershell
python -B -m unittest discover
node --test tests/edi.test.cjs
```

需要运行离线浏览器分页导出测试时，先在 PowerShell 设置 `$env:EDI_FIXTURE='1'` 再执行 Node 测试。
