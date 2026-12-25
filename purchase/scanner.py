"""工作台的单任务队列。调度独立于网页生命周期，登录、数据库和手机归同一线程。"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
import secrets
import time
import re
from threading import Condition, Thread

from .agent.schemas import engine_name
from . import cancellation


def beijing_now():
    return datetime.now(timezone(timedelta(hours=8)))


def clock():
    return beijing_now().strftime("%H:%M:%S")


class Scanner:
    # 同店前单仍受数据库保护，超时只释放扫描线程，绝不替用户付款或继续改车。
    PAYMENT_IDLE_SECONDS = 15 * 60

    def __init__(self, factory, *, payments=False, interactive=False, now=beijing_now,
                 settings=None, get_key=lambda: ""):
        self.factory = factory
        self.now = now
        self.last_daily = None
        self.lock = Condition()
        self.stopping = False
        self.pending = False
        self.control = None
        self.writebacks = deque()
        self.active_writeback = None
        self.last_progress = time.monotonic()
        self.payment_deadline = None
        self.payments = payments and not interactive
        self.interactive = interactive
        self.settings = settings
        self.get_key = get_key
        self.get_config = None
        engine = settings.read("purchase_engine", "program") if settings else "program"
        engine_name(engine)
        automatic = settings.read("auto_purchase", True) if interactive and settings else True
        if type(automatic) is not bool:
            raise ValueError("自动采购设置无效")
        self.decision = None
        self.due = None
        self.state = dict(
            purchase_engine=engine, running_engine=engine, auto_purchase=automatic,
            running_auto_purchase=automatic,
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
            extra = {}
            if self.control:
                with self.control.lock:
                    extra = dict(cancelToken=self.control.token, activeOrder=self.control.order,
                                 cancelling=self.control.requested, takingOver=self.control.takeover)
            busy = ([self.active_writeback] if self.active_writeback else []) + list(self.writebacks)
            return dict(
                self.state,
                writebackOrders=busy,
                waitingForPayment=self.payment_deadline is not None and not self.active_writeback,
                idleSeconds=int(time.monotonic() - self.last_progress) if self.state["running"] else 0,
                **extra,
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

    def set_engine(self, engine):
        engine_name(engine)
        with self.lock:
            if not self.interactive or not self.settings:
                raise ValueError("请在人工付款工作台切换采购模式")
            if self.state["running"]:
                raise ValueError("任务正在执行，暂时不能切换采购模式")
            self.settings.save("purchase_engine", engine)
            self.state["purchase_engine"] = engine
            return self.status()

    def set_auto_purchase(self, enabled):
        with self.lock:
            if type(enabled) is not bool or not self.interactive or not self.settings:
                raise ValueError("请在人工付款工作台设置自动采购开关")
            if self.state["running"]:
                raise ValueError("任务正在执行，请在结束后切换自动采购")
            self.settings.save("auto_purchase", enabled)
            self.state["auto_purchase"] = enabled
            return self.status()

    def _require_model(self):
        if not self.state["auto_purchase"] or self.state["purchase_engine"] != "agent":
            return
        key = self.get_key()
        if not (self.get_config().key(key) if self.get_config else key):
            raise ValueError("智能体采购需要可用的多模态模型，请先配置 API Key 并测试连接")

    def schedule(self, scan_time, enabled):
        if type(enabled) is not bool or not isinstance(scan_time, str) or not re.fullmatch(
            r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", scan_time
        ):
            raise ValueError("请填写有效的每日扫描时间，格式为 HH:MM")
        with self.lock:
            if enabled:
                self._require_model()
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

    def wait_for_payment(self, released, runner=None):
        # 同店下一单等待时，仍能在原扫描锁下受理读单、核对或已单独授权的回填请求。
        while True:
            with self.lock:
                cancellation.check()
                if self.stopping:
                    raise RuntimeError("服务已关闭，待付款购物车已保留")
                if released():
                    self.payment_deadline = None
                    return
                if not runner or not self.writebacks:
                    if self.payment_deadline is None:
                        self.payment_deadline = time.monotonic() + self.PAYMENT_IDLE_SECONDS
                    remaining = self.payment_deadline - time.monotonic()
                    if remaining <= 0:
                        raise ValueError("同店前单仍未完成，本单未操作。请先处理前单，再重新扫描")
                    self.lock.wait(timeout=min(2, remaining))
                    continue
                self.active_writeback = order = self.writebacks.popleft()
                self.last_progress = time.monotonic()
                self.payment_deadline = None
            previous = self.state["running_engine"]
            try:
                with cancellation.Control().scope():
                    _,msg = runner.paid_job(order,self.report)
                self.report(5,msg)
            except (RuntimeError,ValueError) as exc:
                self.report(5,str(exc))
            finally:
                with self.lock:
                    self.active_writeback = None
                    self._show_engine(previous)
                    self.lock.notify_all()

    def stop_purchase(self, token, *, preserve=False, takeover=False):
        with self.lock:
            if not self.interactive or not self.control:
                raise ValueError("当前没有可撤销的采购任务")
            if takeover and not self.state["running_auto_purchase"]:
                raise ValueError("当前正在读取人工采购需求")
            self.control.stop(token, preserve=preserve, takeover=takeover)
            self.state.update(message="正在转人工采购，等待当前操作结束…" if takeover else
                              "正在停止采购，等待当前操作结束…")
            self.lock.notify_all()
            return self.status()

    def start(self, *, expected_auto=None, retry=None, resume_build=None, manual=False):
        with self.lock:
            if expected_auto is not None and expected_auto is not self.state["auto_purchase"]:
                raise ValueError("自动采购设置已改变，请核对当前开关后重试")
            if (retry or resume_build or manual) and self.state["running"]:
                raise ValueError("请等当前任务结束后再重新采购")
            if not self.state["running"]:
                if not manual:
                    self._require_model()
                self._queue("手动", retry=retry, resume_build=resume_build, manual=manual)
                self.lock.notify()
            return self.status()

    def queue_writeback(self, order):
        with self.lock:
            if order == self.active_writeback or order in self.writebacks:
                return
            self.writebacks.append(order)
            self.state["running"] = True
            self.lock.notify_all()

    def _queue(self, trigger, *, scan=True, retry=None, resume_build=None, manual=False):
        self.pending = scan
        self.last_progress = time.monotonic()
        self.payment_deadline = None
        self.control = cancellation.Control(retry, resume_build=resume_build) if scan and self.interactive else None
        if scan:
            self.state["running_auto_purchase"] = self.state["auto_purchase"] and not manual
        if trigger == "定时":
            self.last_daily = self.due.date()
            self._schedule()
        self.state.update(
            running=True,
            running_engine=self.state["purchase_engine"],
            result="running",
            stage=0,
            events=[],
            trigger=trigger,
            message=("正在启动采购" if self.state["running_auto_purchase"] else "正在读取采购需求")
                    if scan else "正在核对已确认付款的订单",
            count=self.state["count"] + 1,
            updated=clock(),
        )

    def report(self, stage, message):
        with self.lock:
            cancellation.check()
            if self.stopping:
                raise RuntimeError("工作台正在关闭")
            if stage is not None:
                self.state["stage"] = stage
            self.last_progress = time.monotonic()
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
                        self.active_writeback = order = self.writebacks.popleft()
                        self._queue("付款确认", scan=False)
                try:
                    if runner is None:
                        runner = self.factory()
                    if self.payments:
                        runner.review = self.review
                        runner.payment = self.state["payment"]
                    if self.interactive:
                        runner.advisor_key = self.get_key()
                        if self.get_config:
                            runner.model_config = self.get_config()
                        runner.wait_for_payment = lambda released: self.wait_for_payment(released,runner)
                        runner.purchase_engine = self.state["purchase_engine"]
                        runner.auto_purchase = self.state["running_auto_purchase"]
                        runner.on_engine = self._show_engine
                        if not order and runner.auto_purchase:
                            self._require_model()
                    if order:
                        result, message = runner.run(self.report, confirmed_order=order)
                    elif self.control:
                        with self.control.scope():
                            cancellation.check()
                            result, message = runner.run(self.report)
                            if result not in {"withdrawn", "paused", "taken_over"}:
                                self.control.focus("")
                    else:
                        result, message = runner.run(self.report)
                except cancellation.Interrupted:
                    result, message = "withdrawn", "已停止本次扫描，未继续采购，保留快驴购物车"
                except (ValueError, RuntimeError) as exc:
                    result, message = "review", str(exc)
                except Exception:
                    result, message = "review", "本次执行异常，请核实浏览器、手机和订单状态"
                if self.interactive and runner is not None:
                    runner.advisor_key = ""
                with self.lock:
                    self.control = None
                    self.active_writeback = None
                    self.payment_deadline = None
                    self.state.update(running=bool(self.writebacks), result=result, message=message, updated=clock())
                    self._schedule()
                    self.lock.notify_all()
        finally:
            if runner:
                runner.close()

    def _show_engine(self, engine):
        with self.lock:
            self.state["running_engine"] = engine

    def close(self):
        with self.lock:
            self.stopping = True
            self.lock.notify()
        self.thread.join(5)
