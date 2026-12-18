"""隔离的订单详情与成交确认流程，测试不需要登录或真实交易。"""

from unittest.mock import patch

from purchase.snapshots import ManualCarts
from purchase.agent.checkpoint import order_source,task
from purchase.agent.recordbook import saved_cart
from purchase.agent.reconciliation import edit,approve,latest
from purchase.agent.settlement import request_shipping
from purchase.agent.trace import Trace
from tests.receipt_fixtures import receipt


def pending(host,order):
    return next(x for x in ManualCarts(host.root).pending() if x["order"]==order)


def sample(host,t,items=None,**options):
    source=t["source"]
    saved=saved_cart(host.db,source)
    trace=Trace(host.root,host.db,source)
    if items is None:
        items=[dict(name=p["name"],spec=p["spec"],listed=p["price"],supplier=p["supplier"],
                    count=p["count"],net=p["amount"]) for p in saved["packs"]]
    opts=dict(at=t["declared"],ref="KL_"+t["order_id"],store=t["store"])
    opts.update(options)
    return receipt(items,trace,**opts)


def stage(host,order,items=None,*,declare=True,read=True,**options):
    from purchase.agent.recordbook import archive
    source=order_source(order)
    if declare:
        ManualCarts(host.root).confirm(order,pending(host,order)["ticket"])
    count=host.session.ship.call_count
    r=sample(host,task(host.db,source),items,**options)
    if read:
        with patch("purchase.agent.recordbook.ReceiptReader.read",return_value=([r],[])) as actual:
            assert host.paid_job(order,lambda *_:None)[0]=="awaiting_confirmation"
            actual.assert_called_once()
    else:
        archive(host.db,source,[r])
    edit(host.db,order,pending(host,order)["ticket"],refs=[r["reference"]])
    current=latest(host.db,source)
    assert not current["data"]["problems"],current["data"]["problems"]
    version=current["version"]
    digest=current["digest"]
    approve(host.db,order,pending(host,order)["ticket"],version,digest)
    assert host.session.ship.call_count==count
    request_shipping(host.db,order,pending(host,order)["ticket"],version,digest)
    assert host.session.ship.call_count==count
    return current
