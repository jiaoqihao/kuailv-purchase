# 操作流程

以下 `$cli` 指本技能目录里的 `scripts/runtime/KuailvSkill.exe`。`ORDER`、`ITEM` 代表商龙原单号和品项编码。默认日期按北京时间算。操作特定历史日期时传 `--day YYYY-MM-DD`。

## 读取和采购

```powershell
& $cli list
& $cli stores
& $cli start ORDER --store '快驴已有门店全名'
& $cli quote ORDER ITEM --screenshots
& $cli quote ORDER ITEM --term '准确同义词' --category '商品分类' --screenshots
& $cli add ORDER ITEM --plan 'C:\路径\selection.json'
& $cli cart ORDER
& $cli finish ORDER
```

门店已绑定时可省略 `--store`。`start` 保存原单和原车基线。`quote` 返回前部门店报价和最近买过提示。`--screenshots` 把每屏图片和控件坐标保存到本机 `skill-runs`。商品名已从该屏找到、但解析目标不明确时用 `--title '完整商品名'`。如底栏识别失败，手机直接打开购物车或订单，再继续当前命令；用 `screen --screenshot C:\路径\view.png` 只读当前屏。

方案文件为销售份数组，可按同一个需求购入不同规格或不同供应商的商品。

```json
[
  {"id":"本次报价返回的候选编号","count":2}
]
```

`count` 是快驴销售份数。这里的 `size_per_sale` 是每份换算到原单单位的数量。商品本身标签能证明换算而解析器无法确认时，方案可加 `size` 和 `note`，例如 `"size":"1"` 配 `"note":"商品显示每箱24罐，按原单确认的24罐箱规计1箱"`。报价、库存和加号在点击前会重新核实。换词重新 `quote` 会更新该品项的报价编号。已写入的原方案通过 `add ORDER ITEM` 续跑。

优先在合规规格和时效内，按同店复购、较高销量与满足总量的成交价选择。按同一搜索的前 10 个商品快速判断即可，词义不清时换分类或同义词。只有整包能买时，选能覆盖需求且超量最少的可购组合，记录差异。同规格促销、起送和运费按快驴实际页面理解。已在用户原车里的独立商品不充当本单新增项。

## 按购买记录回填

```powershell
& $cli receipts ORDER
& $cli reconcile ORDER
& $cli reconcile ORDER --ref '快驴成交单号' --edits 'C:\路径\allocations.json'
& $cli ship ORDER --digest '该次对账返回的digest'
& $cli status ORDER --remote
```

采购员付款后执行。`receipts --since 'YYYY-MM-DD HH:mm:ss'` 可限定本次采购开始时间；拆单时覆盖所有相关付款。重新读取用 `--refresh`，会使旧对账确认失效。标有实付、收货门店、完整商品与订单号的明细才用于回填。同店多笔候选用一个或多个 `--ref` 指定属于本次需求的单据。打开已付款订单页便于直接读详情，避开「再次购买」「取消订单」「确认收货」。

对账先使用原单和成交明细自动归属，再补充需要调整的成交行。修改文件只写要调整的成交行，键为 `快驴单号/成交行号`。`count` 填该成交行分给原单的销售份数，`amount` 填该份对应的净实付。整成交行归给一个原单时两者直接使用该成交行份数和净额。拆给多行时两者分别加总回原成交行。

```json
{
  "成交单号/1": {
    "exclude": false,
    "allocations": [{"code":"原单品项编号","count":"2","amount":"11.90"}]
  }
}
```

已核实包与袋或零售盒、以及同款按净重变更规格时，可在对应分配加 `"equivalent":true`。按个回填且成交只列重量时，只有同款销售包装可核实个数才加 `"piecesPerPack":"10"`，保留证据。标注约数时说明依据和折算口径。实际包装示例有 `360枚/件`、`3斤/只`、`100g×5包/件`，以及独立盒装与袋装的对应。按实买规格和数量回填。1 箱的口径要结合商品内装数量，不能把 12 瓶和 24 罐视为同样的销售数量。

`ship` 核验已确认对账摘要，重新读取指定商龙原单，以实际数量和逐行实付回填并提交发货。状态不明时用 `status ORDER --remote`。跨电脑补录人已付款的一单用 `attach-paid ORDER --day ... --store ...` 建档，随后仍从 `receipts` 开始。
