# 操作流程

以下 `$cli` 指本技能目录里的 `scripts/runtime/KuailvSkill.exe`。`ORDER`、`ITEM` 代表商龙原单号和品项编码。默认日期按北京时间算。操作特定历史日期时传 `--day YYYY-MM-DD`。

## 读取和采购

```powershell
& $cli list
& $cli stores
& $cli buy ORDER --store '快驴已有门店全名'
& $cli buy ORDER --use-existing
& $cli buy ORDER --item ITEM
& $cli start ORDER --store '快驴已有门店全名'
& $cli quote ORDER ITEM --screenshots
& $cli quote ORDER ITEM --term '准确同义词' --category '商品分类' --screenshots
& $cli add ORDER ITEM --plan 'C:\路径\selection.json'
& $cli cart ORDER
& $cli finish ORDER
```

门店已绑定时可省略 `--store`。`buy` 自行登记原单，在同一会话里按品项顺序加购并读回；只有「已加购」和「原车足量」计入 `covered`。`--item` 可重复，用于只补指定品项。用户明确要求接续自己的购物车时，用 `--use-existing` 核对同款及包装，原车足量的品项不重复加入，原车不足只补短差。跨门店按用户顺序使用各自的订单号。若几个原单合用一个购物车，保持各原单数量与成交归属清晰。

`start`、`quote`、`add` 用于逐项处理待补项。`quote --quick` 优先读前排，`--screenshots` 把图片和控件坐标保存到本机 `skill-runs`。看到商品全名但解析目标不明确时用 `--title '完整商品名'`。如底栏识别失败，用 `screen --screenshot C:\路径\view.png` 核实前景，再进入购物车或订单。需要换品种词时换一个准确同义词或商品分类。品牌、规格、库存未核实时先做针对性补查，交接时明确剩余品项。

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
& $cli receipts ORDER --current
& $cli reconcile ORDER
& $cli reconcile ORDER --ref '快驴成交单号' --map 'C:\路径\mapping.json'
& $cli reconcile ORDER --ref '快驴成交单号' --edits 'C:\路径\allocations.json'
& $cli ship ORDER --digest '该次对账返回的digest'
& $cli status ORDER --remote
```

采购员付款后执行。手机已打开本次成交详情时用 `receipts --current`，直接读这一笔到页面底部。已知拆单时从全部订单按时间读取，或核实每张相关详情再选择。`receipts --since 'YYYY-MM-DD HH:mm:ss'` 可限定购买起点。`--refresh` 重读会使旧对账确认失效。同店多笔候选用 `--ref` 指定属于本单的记录，先核对时间及品项，避免合并别的补货单。在另一台电脑补录已付款的原单，先用 `attach-paid` 指定日期和现有门店。

`--map` 适合商品已有逐行净实付的订单。键是 `快驴单号/成交行号`，值是原单品项编码，或包含 `code` 和包装核对信息的对象。只有已核实的凑单或其他不属于该原单的成交行才可设为 `null`。金额与份数由程序从成交行取值。需拆行或分摊订单优惠时使用下文的 `--edits`。

```json
{
  "成交单号/1": "原单品项编号",
  "成交单号/2": {"code":"原单品项编号","equivalent":true},
  "成交单号/8": null
}
```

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

`ship` 使用已确认的对账摘要，从商龙当天全状态列表核对指定原单，覆盖已转入「待发货」的单据。按实际数量与逐行净实付回填，提交后回读。提交结果不明时只用 `status ORDER --remote`。原单和实际都按袋或箱计量时，核实实际数量及内装差异。实际是两箱、每箱四袋而原单单位为袋时按八袋回填。实购箱规和原单不同且仍以箱计量时在交接中说明内装差异。
