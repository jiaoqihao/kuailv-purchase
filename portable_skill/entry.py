"""CLI shipped with the Codex skill. Business writes require one explicit original order."""

import argparse
from contextlib import closing
from getpass import getpass
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

from purchase.agent import reconciliation as rec
from purchase.agent.checkpoint import order_source, task
from purchase.agent.observation import safe_frame
from purchase.agent.schemas import Phase, encode
from purchase.agent.settlement import run_paid
from purchase.autocart import device_lock
from purchase.checkout import require
from purchase.device import UsbDevice
from purchase.mobile import active_layer, MobileShop
from purchase.orders import load_orders
from purchase.pipeline import Pipeline, today
from purchase.plan import private_dir

from portable_skill import buy, cart, settle


PROJECT = Path(__file__).resolve().parents[1]
RUNTIME = Path(getattr(sys,"_MEIPASS",PROJECT))


class DirectPipeline(Pipeline):
    def export_day(self,day):
        # An approved order may already be in the supplier's Pending Shipment list.
        return cart.import_day(self,day,state="全部")


def setup():
    if sys.stdout:
        sys.stdout.reconfigure(encoding="utf-8",errors="replace")
    if sys.stderr:
        sys.stderr.reconfigure(encoding="utf-8",errors="replace")
    if getattr(sys,"frozen",False):
        adb=RUNTIME/"adbutils"/"binaries"/"adb.exe"
        os.environ["KUAILV_ADB"]=os.environ["ADBUTILS_ADB_PATH"]=str(adb)
        os.environ["PLAYWRIGHT_BROWSERS_PATH"]=str(RUNTIME/"browsers")
        os.environ["KUAILV_BUNDLED_CHROMIUM"]="1"
        os.environ.pop("NODE_OPTIONS",None)
        os.environ.pop("NODE_PATH",None)
    root=Path(os.environ["LOCALAPPDATA"])/"KuailvHelper"
    return root,os.environ.get("KUAILV_ADB")


def login(root,replace):
    require(os.name=="nt" and sys.stdin.isatty(),"请在本机终端交互配置商龙账号，密码不进入聊天")
    destination=root/"supplier-login.dpapi"
    require(replace or not destination.exists(),"已有本机配置，只有明确指定 --replace 才更新")
    account=getpass("商龙账号（不回显）：").strip()
    secret=getpass("商龙密码（不回显）：")
    require(account and secret,"账号与密码均须填写")
    program=r"""$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Security
$src=[Console]::OpenStandardInput(); $memory=New-Object IO.MemoryStream; $src.CopyTo($memory)
$encrypted=[Security.Cryptography.ProtectedData]::Protect($memory.ToArray(),$null,[Security.Cryptography.DataProtectionScope]::CurrentUser)
[Console]::OpenStandardOutput().Write($encrypted,0,$encrypted.Length)"""
    exe=Path(os.environ["SystemRoot"])/"System32"/"WindowsPowerShell"/"v1.0"/"powershell.exe"
    answer=subprocess.run([exe,"-NoProfile","-NonInteractive","-Command",program],
                          input=encode({"account":account,"password":secret}).encode("utf-8"),
                          capture_output=True,timeout=15)
    require(answer.returncode==0 and 16<len(answer.stdout)<16384,"Windows 加密登录资料失败")
    root.mkdir(parents=True,exist_ok=True)
    with NamedTemporaryFile(dir=root,delete=False) as tmp:
        tmp.write(answer.stdout)
    try:
        require(replace or not destination.exists(),"登录配置已在另一窗口更新")
        os.replace(tmp.name,destination)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return {"login":"已加密写入当前 Windows 用户"}


def rehearsal():
    """Run the existing isolated export, virtual cart, payment and merchant shipment."""
    from purchase.rehearsal import workbook
    with TemporaryDirectory(prefix="KuailvSkill-selftest-") as tmp:
        sample=Path(tmp)/"example.xlsx"
        workbook(sample.parent,today())
        try:
            require(len(load_orders(BytesIO(sample.read_bytes())))==2,"隔离样例工作簿行数异常")
        except Exception as exc:
            raise ValueError(f"隔离样例读表失败（{type(exc).__name__}）：{exc}") from exc
        with closing(Pipeline(Path(tmp),Path(tmp),None,mode="rehearsal")) as host:
            host.payment="auto"
            host.review=lambda fixture: None
            status,message=host.run(report)
            shipped=host.db.execute("SELECT COUNT(*) FROM purchase_runs WHERE stage='shipped'").fetchone()[0]
            require(status=="done" and shipped==1,message)
    return {"rehearsal":"通过","fixture_rows":2,"fixture_shipments":shipped}


def doctor(root,adb):
    from purchase.android import _executable
    executable=_executable(adb)
    args=dict(capture_output=True,timeout=12,check=True)
    if os.name=="nt":
        args["creationflags"]=subprocess.CREATE_NO_WINDOW
    lines=subprocess.run([executable,"devices"],**args).stdout.decode("utf-8","replace").splitlines()
    states=[x.split()[1] for x in lines if len(x.split())>=2 and x.split()[1] in {"device","offline","unauthorized"}]
    ready={"adb":True,"connected":states,"supplier_login_configured":(root/"supplier-login.dpapi").is_file(),
           "bundled_browser":(RUNTIME/"browsers").is_dir()}
    if states==["device"]:
        try:
            dev=UsbDevice(adb)
            f=safe_frame(dev.capture(),receipt=True)
            ready.update(phone_ready=True,screen=[f.width,f.height])
        except RuntimeError as exc:
            ready.update(phone_ready=False,phone_state=str(exc))
    else:
        ready["phone_ready"]=False
    return ready


def file_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig")) if path else None


def report(stage,message):
    print(f"[{stage}] {message}",file=sys.stderr,flush=True)


def arguments():
    cli=argparse.ArgumentParser(prog="KuailvSkill",description="商龙快驴真机采购和成交回填（指定原单）")
    subs=cli.add_subparsers(dest="operation",required=True)
    subs.add_parser("doctor")
    subs.add_parser("self-test")
    subs.add_parser("stores")
    view=subs.add_parser("screen");view.add_argument("--screenshot",type=Path)
    auth=subs.add_parser("login");auth.add_argument("--replace",action="store_true")
    l=subs.add_parser("list");l.add_argument("--day",default=today());l.add_argument("--all",action="store_true")
    def order_cmd(name):
        item=subs.add_parser(name);item.add_argument("order");return item
    for name in ("start","attach-paid"):
        p=order_cmd(name);p.add_argument("--day",default=today());p.add_argument("--store",default="")
    batch=order_cmd("buy");batch.add_argument("--day",default=today());batch.add_argument("--store",default="")
    batch.add_argument("--item",action="append",default=[])
    batch.add_argument("--use-existing",action="store_true")
    quote=order_cmd("quote");quote.add_argument("item");quote.add_argument("--term",default="")
    quote.add_argument("--category",default="");quote.add_argument("--title",default="")
    quote.add_argument("--screenshots",action="store_true")
    quote.add_argument("--quick",action="store_true")
    add=order_cmd("add");add.add_argument("item");add.add_argument("--plan",type=Path)
    recover=order_cmd("cart");recover.add_argument("--resolve-noop",action="store_true")
    order_cmd("finish")
    receipts=order_cmd("receipts");receipts.add_argument("--since",default="")
    receipts.add_argument("--refresh",action="store_true")
    receipts.add_argument("--current",action="store_true")
    compare=order_cmd("reconcile");compare.add_argument("--ref",action="append",default=[])
    compare.add_argument("--edits",type=Path)
    compare.add_argument("--map",type=Path)
    dispatch=order_cmd("ship");dispatch.add_argument("--digest",required=True)
    restore=order_cmd("resume-draft");restore.add_argument("--digest",required=True)
    status=order_cmd("status");status.add_argument("--remote",action="store_true")
    return cli.parse_args()


def execute(a,root,adb):
    name=a.operation
    if name=="self-test":
        return rehearsal()
    if name=="login":
        return login(root,a.replace)
    if name=="doctor":
        return doctor(root,adb)
    rec.mapped_size=settle.receipt_size
    folder=root/"skill-runs"
    folder.mkdir(parents=True,exist_ok=True)
    with closing(DirectPipeline(root,folder,adb,mode="direct",order_only=getattr(a,"order",None))) as host, \
            device_lock(root/"scan-lock.sqlite3"):
        cart.initialize(host.db)
        if name=="list":
            plan=cart.import_day(host,a.day,"全部" if a.all else "未处理")
            return {"stores":[dict(organization=s["org"],warehouse=s["warehouse"],app=s["app"],
                                   orders=sorted({x["order_id"] for x in s["lines"]})) for s in plan["stores"]]}
        if name=="status":
            source=order_source(a.order);t=task(host.db,source)
            if a.remote:
                require(t and t["phase"] in {Phase.UNKNOWN,Phase.WRITING,Phase.DONE},"远程状态核查适用于已开始发货的原单")
                return {"result":run_paid(host,a.order,report)}
            require(t,"尚未登记本单")
            return cart.result(t)
        if name=="attach-paid":
            return cart.result(settle.attach(host,a.order,a.day,a.store))
        if name=="reconcile":
            return settle.finish_reconciliation(host,a.order,a.ref,file_json(a.edits),mapping=file_json(a.map))
        if name=="ship":
            return {"result":settle.ship(host,a.order,a.digest,report)}
        if name=="resume-draft":
            return {"result":settle.resume_draft(host,a.order,a.digest,report)}
        with device_lock(root/"device-lock.sqlite3"):
            if name=="stores":
                return {"existing_stores":MobileShop(host.device(),"当前快驴门店").store_names()}
            if name=="screen":
                raw,img=host.device().observe()
                frame=active_layer(safe_frame(raw,receipt=True))
                if a.screenshot:
                    img.save(a.screenshot)
                return {"screen":[frame.width,frame.height],
                        "nodes":[(n.text,n.bounds) for n in frame.nodes if n.text],"screenshot":str(a.screenshot or "")}
            if name=="start":
                return cart.start(host,a.order,a.day,a.store)
            if name=="buy":
                return buy.buy(host,a.order,a.day,a.store,items=a.item,use_existing=a.use_existing,report=report)
            if name=="receipts":
                return settle.receipt_data(host,a.order,since=a.since,refresh=a.refresh,current=a.current)
            session=cart.OrderSession(host,a.order)
            if name=="quote":
                return session.quote(a.item,a.term,a.category,a.title,folder if a.screenshots else None,quick=a.quick)
            if name=="add":
                return session.add(a.item,file_json(a.plan))
            if name=="cart":
                view=session.resolve_noop() if a.resolve_noop else session.recover()
                return {"cart":cart.rows_data(view)}
            return session.finish()


def main():
    root,adb=setup()
    try:
        print(encode(execute(arguments(),root,adb)),flush=True)
    except (RuntimeError,ValueError,OSError,KeyError,subprocess.SubprocessError) as exc:
        print(encode({"error":str(exc)[:500]}),file=sys.stderr,flush=True)
        raise SystemExit(1) from None


if __name__=="__main__":
    main()
