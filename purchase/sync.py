"""Interactive check or download. Credentials travel only on an anonymous pipe."""
import argparse
import getpass
import json
from pathlib import Path
import subprocess
import sys
import warnings

from .download import _SCRIPT, fetch_today, load_batch, _run_download, _verify_pages, _manifest
from tempfile import TemporaryDirectory
from collections import Counter
from datetime import date


def prompt_login():
    if not sys.stdin.isatty():
        raise ValueError("请在可隐藏输入的本机终端中运行")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        account = getpass.getpass("网站账号（隐藏输入）: ").strip()
        password = getpass.getpass("网站密码（隐藏输入）: ")
    if not account or not password:
        raise ValueError("账号或密码为空，操作已取消")
    return json.dumps(dict(account=account, password=password)).encode()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--verify-day", type=date.fromisoformat)
    args = parser.parse_args()
    login = prompt_login()
    if args.check:
        raise SystemExit(subprocess.run(["node", str(_SCRIPT), "--check"], input=login, timeout=110).returncode)
    if args.verify_day:
        day=args.verify_day.isoformat()
        with TemporaryDirectory() as folder:
            root=Path(folder)
            _run_download(root,day,login)
            _,pages=_manifest((root/"manifest.json").read_bytes(),day)
            lines=_verify_pages(day,pages,lambda name:(root/name).read_bytes())
            print(day,"分页",len(pages),"订单",len({x.order_id for x in lines}),"明细",len(lines))
            print("收货机构与仓库组合数",len({(x.organization, x.warehouse) for x in lines}))
            for candidate in (Path.home()/"Downloads").glob("餐企订单-*.xlsx"):
                try:
                    other=load_batch(candidate)
                except (ValueError,OSError):
                    continue
                def common(seq):
                    return Counter((x.order_id,x.item_code,x.organization,x.warehouse,x.name,x.quantity,x.unit,x.spec) for x in seq)
                if common(other)==common(lines):
                    print("与已下载清单完全一致",candidate.name)
        return
    path = fetch_today(Path.home() / "Downloads", login)
    lines = load_batch(path)
    print(path.name, "订单", len({x.order_id for x in lines}), "明细", len(lines),
          "收货机构", len({x.organization for x in lines}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, EOFError, getpass.GetPassWarning) as exc:
        sys.exit(str(exc))
