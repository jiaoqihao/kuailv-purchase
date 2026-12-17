"""工作台的单任务队列。调度独立于网页生命周期，登录、数据库和手机归同一线程。"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
import secrets
import re
from threading import Condition, Thread


def beijing_now():
    return datetime.now(timezone(timedelta(hours=8)))


def clock():
    return beijing_now().strftime("%H:%M:%S")


class Scanner:
    def __init__(self, factory, *, payments=False, interactive=False, now=beijing_now):
        self.factory = factory
        self.now = now
        self.last_daily = None
        self.lock = Condition()
        self.stopping = False
        self.pending = False
        self.writebacks = deque()
        self.payments = payments and not interactive
        self.interactive = interactive
        self.decision = None
        self.due = None
        self.state = dict(
            payment="manual" if self.payments or interactive else "cart",
            approval=None,
            scan_time="20:00",
            scheduled=False,
            running=False,
            stage=0,
            count=0,
            trigger="",
            result="idle",
            message="准备就绪",
            updated="",
            events=[],
        )
        self.thread = Thread(target=self._loop, name="purchase-scanner", daemon=True)
        self.thread.start()

    def status(self):
        with self.lock:
            return dict(
                self.state,
                events=self.state["events"][:],
                next=self.due.strftime("%Y-%m-%d %H:%M") if self.due else "",
            )

    def _schedule(self):
        if not self.state["scheduled"]:
            self.due = None
            return
        now = self.now()
        hour, minute = map(int, self.state["scan_time"].split(":"))
        due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if due <= now or self.last_daily == now.date():
            due += timedelta(days=1)
        self.due = due

    def schedule(self, scan_time, enabled):
        if type(enabled) is not bool or not isinstance(scan_time, str) or not re.fullmatch(
            r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", scan_time
        ):
            raise ValueError("请填写有效的每日扫描时间，格式为 HH:MM")
        with self.lock:
            self.state.update(scan_time=scan_time, scheduled=enabled)
            self._schedule()
            self.lock.notify_all()
            return self.status()

    def decide(self, ticket, accept):
        with self.lock:
            prompt = self.state["approval"]
            if (
                not prompt
                or ticket != prompt["ticket"]
                or type(accept) is not bool
                or self.decision is not None
            ):
                raise ValueError("付款核对已过期或已处理")
            self.decision = accept
            self.state["approval"] = None
            self.lock.notify_all()
            return self.status()

    def review(self, details):
        with self.lock:
            if self.stopping or not self.payments:
                raise RuntimeError("未启用付款或服务正在关闭")
            self.decision = None
            self.state["approval"] = dict(details, ticket=secrets.token_urlsafe(24))
            self.report(5, "请核对以下明细，5 分钟内确认付款。超时将暂停")
            self.lock.wait_for(lambda: self.decision is not None or self.stopping, timeout=300)
            self.state["approval"] = None
            if not self.decision or self.stopping:
                raise RuntimeError("已取消或超时，未提交订单，请核对购物车")

    def wait_for_payment(self, released):
        with self.lock:
            while not self.stopping:
                if released():
                    return
                # 也识别另一个本机工作台提交的确认，不轮询手机。
                self.lock.wait(timeout=2)
            raise RuntimeError("服务已关闭，待付款购物车已保留")

    def start(self):
        with self.lock:
            if not self.state["running"]:
                self._queue("手动")
                self.lock.notify()
            return self.status()

    def queue_writeback(self, order):
        with self.lock:
            self.writebacks.append(order)
            self.state["running"] = True
            self.lock.notify_all()

    def _queue(self, trigger, *, scan=True):
        self.pending = scan
        if trigger == "定时":
            self.last_daily = self.due.date()
            self._schedule()
        self.state.update(
            running=True,
            result="running",
            stage=0,
            events=[],
            trigger=trigger,
            message="正在启动采购" if scan else "正在核对已确认付款的订单",
            count=self.state["count"] + 1,
            updated=clock(),
        )

    def report(self, stage, message):
        with self.lock:
            if self.stopping:
                raise RuntimeError("工作台正在关闭")
            if stage is not None:
                self.state["stage"] = stage
            self.state.update(message=message, updated=clock())
            self.state["events"] = [[clock(), message], *self.state["events"][:79]]

    def _loop(self):
        runner = None
        try:
            while True:
                with self.lock:
                    while not self.pending and not self.writebacks and not self.stopping:
                        if self.due is None:
                            self.lock.wait()
                            continue
                        now = self.now()
                        delay = (self.due - now).total_seconds()
                        if delay <= 0:
                            # 电脑休眠错过的时间不补跑，避免在其他时段触发真实发货。
                            if delay <= -60:
                                self._schedule()
                                continue
                            self._queue("定时")
                            break
                        self.lock.wait(min(delay, 30))
                    if self.stopping:
                        return
                    order = None
                    if self.pending:
                        self.pending = False
                    else:
                        order = self.writebacks.popleft()
                        self._queue("付款确认", scan=False)
                try:
                    if runner is None:
                        runner = self.factory()
                    if self.payments:
                        runner.review = self.review
                        runner.payment = self.state["payment"]
                    if self.interactive:
                        runner.advisor_key = self.get_key()
                        runner.wait_for_payment = self.wait_for_payment
                    if order:
                        result, message = runner.run(self.report, confirmed_order=order)
                    else:
                        result, message = runner.run(self.report)
                except (ValueError, RuntimeError) as exc:
                    result, message = "review", str(exc)
                except Exception:
                    result, message = "review", "本次执行异常，请核实浏览器、手机和订单状态"
                with self.lock:
                    self.state.update(running=bool(self.writebacks), result=result, message=message, updated=clock())
                    self._schedule()
                    self.lock.notify_all()
        finally:
            if runner:
                runner.close()

    def close(self):
        with self.lock:
            self.stopping = True
            self.lock.notify()
        self.thread.join(5)
