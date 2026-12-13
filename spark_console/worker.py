from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select, update

from spark_console.config import Settings
from spark_console.crypto import CookieCipher
from spark_console.db import create_engine_for, create_schema, session_scope
from spark_console.executor import DouyinExecutor
from spark_console.models import (
    DouyinAccount,
    DouyinConversation,
    SparkTask,
    SparkTaskTargetIdentity,
    TaskRun,
    User,
    WorkerLock,
)
from spark_console.notify import (
    MailSettings,
    TaskFailureContext,
    notify_cookie_expired,
)
from spark_console.scheduler import claim_next_due_task, finish_run
from spark_console.services.accounts import AccountService
from spark_console.services.audits import AuditService
from utils.logger import setup_logger


logger = logging.getLogger("spark.worker")


def configure_worker_logging() -> None:
    """为 Worker 与执行器挂载统一的终端和文件日志处理器。

    只在 Worker 启动时调用，避免模块导入产生副作用；setup_logger 自身会防止
    重复挂载。这里不关闭 propagate，确保 assertLogs 等日志捕获机制继续工作。
    """

    for name in ("spark.worker", "spark_console.executor"):
        setup_logger(name=name, level=logging.DEBUG)


class Worker:
    STARTUP_GRACE = timedelta(minutes=5)
    ADMISSION_GRACE = timedelta(minutes=10)
    MAX_QUEUE_AGE = timedelta(hours=1)
    RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5))
    EXECUTION_TIMEOUT_SECONDS = 180
    # 好友快照超过这个时长就借下一次执行顺手刷新一次（每个账号每天最多一次）。
    SNAPSHOT_MAX_AGE = timedelta(hours=20)

    def __init__(
        self,
        settings: Settings,
        engine,
        executor=None,
        clock_offset_seconds=0.0,
        started_at: datetime | None = None,
        execution_timeout_seconds: float | None = None,
        mail_settings: MailSettings | None = None,
        snapshot_max_age: timedelta | None = None,
    ):
        self.settings = settings
        self.engine = engine
        self.executor = executor or DouyinExecutor()
        self.worker_id = f"{socket.gethostname()}-{os.getpid()}"
        self.clock_offset_seconds = clock_offset_seconds
        self.started_at = started_at or datetime.now(timezone.utc)
        self.execution_timeout_seconds = (
            execution_timeout_seconds or self.EXECUTION_TIMEOUT_SECONDS
        )
        self.mail_settings = mail_settings or MailSettings.from_environ(os.environ)
        self.snapshot_max_age = snapshot_max_age or timedelta(
            hours=float(
                os.environ.get(
                    "SPARK_SNAPSHOT_MAX_AGE_HOURS",
                    str(self.SNAPSHOT_MAX_AGE.total_seconds() / 3600),
                )
            )
        )
        self.cipher = CookieCipher(settings.cookie_key_file.read_bytes())
        self._admitted_runs: set[tuple[str, datetime]] = set()
        self._recover_interrupted_runs()

    def _admit_due_tasks(self, db, now: datetime) -> None:
        due = db.execute(
            select(SparkTask.id, SparkTask.next_run_at).where(
                SparkTask.enabled.is_(True),
                SparkTask.douyin_account_id.is_not(None),
                SparkTask.next_run_at <= now,
            )
        ).all()
        admitted = set()
        for task_id, scheduled in due:
            scheduled = scheduled if scheduled.tzinfo else scheduled.replace(tzinfo=timezone.utc)
            key = (task_id, scheduled)
            age = now - scheduled
            grace = self.STARTUP_GRACE if scheduled < self.started_at else self.ADMISSION_GRACE
            # 按时被在线 Worker 看见的任务允许排队；进程重启不会继承旧队列。
            if age <= grace or (key in self._admitted_runs and age <= self.MAX_QUEUE_AGE):
                admitted.add(key)
        self._admitted_runs = admitted

    def _recover_interrupted_runs(self) -> None:
        retry_at = self.started_at + self.RETRY_DELAYS[0]
        with session_scope(self.engine) as db:
            interrupted = db.scalars(
                select(TaskRun).where(
                    TaskRun.status == "running",
                    TaskRun.finished_at.is_(None),
                )
            ).all()
            for run in interrupted:
                task = db.get(SparkTask, run.task_id)
                notification = self._failure_context(db, task) if task else None
                finish_run(
                    run,
                    "failed",
                    "worker_restart",
                    self.started_at,
                    "worker_interrupted",
                    "执行器重启中断了任务，已安排 1 分钟后重试",
                    notification,
                )
                if task is not None and task.enabled:
                    task.next_run_at = retry_at

    async def run_once(self, now: datetime | None = None):
        current_time = now or datetime.now(timezone.utc)
        with session_scope(self.engine) as db:
            lock = db.get(WorkerLock, 1)
            if lock is None:
                lock = WorkerLock(id=1)
                db.add(lock)
            lock.worker_id = self.worker_id
            lock.lease_until = current_time + timedelta(
                seconds=max(30, self.settings.worker_poll_seconds * 3)
            )
            self._admit_due_tasks(db, current_time)
            run = claim_next_due_task(db, current_time, self.worker_id)
            if run is None:
                return None
            lock.lease_until = current_time + timedelta(
                seconds=max(
                    30,
                    int(self.execution_timeout_seconds)
                    + self.settings.worker_poll_seconds * 3,
                )
            )
            task = db.get(SparkTask, run.task_id)
            notification = self._failure_context(db, task)
            if abs(self.clock_offset_seconds) > self.settings.clock_offset_limit_seconds:
                return finish_run(
                    run,
                    "failed",
                    "clock_check",
                    current_time,
                    "system_time_unhealthy",
                    "服务器时间未同步",
                    notification,
                )
            scheduled = run.scheduled_for if run.scheduled_for.tzinfo else run.scheduled_for.replace(tzinfo=timezone.utc)
            admitted = (run.task_id, scheduled) in self._admitted_runs
            self._admitted_runs.discard((run.task_id, scheduled))
            if not admitted and scheduled < self.started_at and current_time - scheduled > self.STARTUP_GRACE:
                return finish_run(
                    run,
                    "skipped",
                    "missed_startup",
                    current_time,
                    "worker_was_offline",
                    "执行器离线期间任务已错过，未补发",
                    notification,
                )
            if not admitted and current_time - scheduled > self.ADMISSION_GRACE:
                return finish_run(
                    run,
                    "skipped",
                    "late",
                    current_time,
                    "missed_window",
                    "任务未及时进入队列，或排队已超过 1 小时",
                    notification,
                )
            account_service = AccountService(db, self.cipher, AuditService(db))
            account = db.get(DouyinAccount, task.douyin_account_id)
            credential_version = account.cookie_version
            target_identity = db.get(SparkTaskTargetIdentity, task.id)
            target_sec_uid = target_identity.sec_uid if target_identity else None
            # 目标不在会话列表里时页面不会返回它的身份，别名只能从库里取历史记录兜底。
            target_aliases = (
                account_service.identity_aliases(account.id, target_sec_uid)
                if target_sec_uid
                else ()
            )
            cookies = account_service.decrypt_for_worker(task.douyin_account_id)
            # 快照过期时借这次执行顺带把好友名单刷新一遍（不额外开浏览器）。
            refresh_targets = self._snapshot_is_stale(db, account.id, current_time)
            run_id = run.id
            task_id = task.id
            account_id = account.id
            target_name = task.target_name
            message_template = task.message_template

        try:
            timed_out = False
            try:
                result = await asyncio.wait_for(
                    self.executor.execute(
                        cookies,
                        target_name,
                        message_template,
                        credential_version=credential_version,
                        target_sec_uid=target_sec_uid,
                        refresh_targets=refresh_targets,
                        target_aliases=target_aliases,
                    ),
                    timeout=self.execution_timeout_seconds,
                )
            except TimeoutError:
                timed_out = True
                result = None
            except Exception:
                result = None
        finally:
            cookies[:] = b"\0" * len(cookies)
            cookies.clear()

        alert: tuple[str, str, str] | None = None
        with session_scope(self.engine) as db:
            run = db.get(TaskRun, run_id)
            task = db.get(SparkTask, task_id)
            if timed_out:
                outcome = finish_run(
                    run,
                    "failed",
                    "worker_timeout",
                    datetime.now(timezone.utc),
                    "execution_timeout",
                    "页面操作超过 3 分钟，已终止本次执行",
                    notification,
                )
            elif result is None:
                outcome = finish_run(
                    run,
                    "failed",
                    "worker_error",
                    datetime.now(timezone.utc),
                    "unexpected_error",
                    "任务执行发生意外异常，Worker 已继续运行",
                    notification,
                )
            else:
                # success 表达业务口径，delivery_state 表达「消息有没有可能已经发出去」。
                # 两者必须分开看：UNCERTAIN 即使记成功也不代表确认送达。
                if result.delivery_state is not None:
                    logger.info(
                        "task_run delivery_state=%s stage=%s success=%s",
                        result.delivery_state,
                        result.stage,
                        result.success,
                    )
                if result.success:
                    db.execute(
                        update(DouyinAccount)
                        .where(DouyinAccount.id == account_id)
                        .values(
                            validation_state="valid",
                            last_verified_at=datetime.now(timezone.utc),
                        )
                    )
                elif result.error_code in {"cookie_invalid", "cookie_expired"}:
                    alert = self._mark_cookie_invalid(db, account_id)
                retry = None
                if not result.success and result.retryable:
                    retry = self._schedule_retry(
                        db, task, run, current_time, result.stage
                    )
                outcome = (
                    retry
                    if retry is not None
                    else finish_run(
                        run,
                        "success" if result.success else "failed",
                        result.stage,
                        datetime.now(timezone.utc),
                        result.error_code,
                        result.error_summary,
                        notification,
                    )
                )
            if result is not None and (
                result.discovered_names or result.discovered_identities
            ):
                try:
                    AccountService(db, self.cipher, AuditService(db)).record_discovery(
                        account_id,
                        result.discovered_names,
                        result.discovered_identities,
                        # 没滚完整左栏的顺带快照不能改写最近会话顺序。
                        conversation_order_is_complete=refresh_targets,
                    )
                except Exception:
                    logger.warning("好友快照写回失败，已忽略以免影响本次执行结果")
        if alert is not None:
            await self._notify_cookie_expired(alert)
        return outcome

    def _snapshot_is_stale(self, db, account_id: str, now: datetime) -> bool:
        """好友快照是否该刷新了（没有任何快照也算过期）。"""

        newest = db.scalar(
            select(func.max(DouyinConversation.discovered_at)).where(
                DouyinConversation.account_id == account_id
            )
        )
        if newest is None:
            return True
        if newest.tzinfo is None:
            newest = newest.replace(tzinfo=timezone.utc)
        return now - newest > self.snapshot_max_age

    @staticmethod
    def _failure_context(db, task: SparkTask | None) -> TaskFailureContext | None:
        if task is None:
            return None
        owner = db.get(User, task.owner_user_id)
        account = db.get(DouyinAccount, task.douyin_account_id) if task.douyin_account_id else None
        if owner is None:
            return None
        return TaskFailureContext(
            owner_user_id=owner.id,
            recipient=owner.email,
            owner_username=owner.username,
            account_name=account.display_name if account else "",
            target_name=task.target_name,
        )

    def _mark_cookie_invalid(
        self, db, account_id: str
    ) -> tuple[str | None, str, str] | None:
        """把抖音号标记为登录失效（Cookie 无效或登录态过期），并返回本次需要通知的收件人信息。

        只有在该号由「非失效」变为「失效」时才返回，避免每天定时任务把同一封
        失效邮件反复发出去。所属用户没填邮箱时收件人为 None，
        由 notify 层跳过发送，避免发给其他控制台账号。
        """

        row = db.execute(
            select(DouyinAccount, User.email, User.username)
            .join(User, DouyinAccount.owner_user_id == User.id)
            .where(DouyinAccount.id == account_id)
        ).first()
        if row is None:
            return None
        account, owner_email, owner_username = row
        already_invalid = account.validation_state == "invalid"
        account_name = account.display_name
        db.execute(
            update(DouyinAccount)
            .where(DouyinAccount.id == account_id)
            .values(validation_state="invalid")
        )
        if already_invalid:
            return None
        return (owner_email, owner_username, account_name)

    async def _notify_cookie_expired(
        self, alert: tuple[str | None, str, str]
    ) -> bool:
        recipient, owner_username, account_name = alert
        try:
            occurred_at = datetime.now(timezone.utc).astimezone(
                ZoneInfo(self.settings.timezone)
            ).strftime("%Y-%m-%d %H:%M:%S %Z")
        except (ZoneInfoNotFoundError, ValueError):
            occurred_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        try:
            sent = await asyncio.to_thread(
                notify_cookie_expired,
                self.mail_settings,
                recipient,
                owner_username=owner_username,
                account_name=account_name,
                occurred_at=occurred_at,
            )
        except Exception:
            logger.exception("Cookie 失效通知发送异常，已忽略以免影响 Worker")
            return False
        if sent:
            logger.info("Cookie 失效通知已发送")
        return sent

    def _schedule_retry(self, db, task, run, now, stage):
        retry_codes = tuple(
            f"retry_scheduled_{int(delay.total_seconds() // 60)}m"
            for delay in self.RETRY_DELAYS
        )
        previous_codes = db.scalars(
            select(TaskRun.error_code).where(
                TaskRun.task_id == task.id,
                TaskRun.id != run.id,
            )
            .order_by(TaskRun.started_at.desc(), TaskRun.id.desc())
            .limit(len(retry_codes))
        ).all()
        # 按连续重试链计数，排队超过 15 分钟也不能重新获得一轮重试额度。
        used_codes = set()
        for code in previous_codes:
            if code not in retry_codes:
                break
            used_codes.add(code)
        for delay, code in zip(self.RETRY_DELAYS, retry_codes):
            if code in used_codes:
                continue
            minutes = int(delay.total_seconds() // 60)
            task.next_run_at = now + delay
            # 收尾时间必须取「此刻」而不是本轮 claim 的时间：否则 run 的
            # started_at == finished_at，把本次实际卡了多久抹成 0，事后无法定位。
            return finish_run(
                run,
                "failed",
                stage,
                    datetime.now(timezone.utc),
                    code,
                    f"发送前遇到临时故障，已安排 {minutes} 分钟后重试",
                    self._failure_context(db, task),
                )
        return None


async def run_loop() -> None:
    configure_worker_logging()
    settings = Settings.from_env(os.environ)
    engine = create_engine_for(settings)
    create_schema(engine)
    worker = Worker(settings, engine, clock_offset_seconds=float(os.environ.get("SPARK_CLOCK_OFFSET_SECONDS", "0")))
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signum, stopping.set)
        except NotImplementedError:
            pass
    await _poll_tasks(worker, stopping)


async def _poll_tasks(worker, stopping):
    while not stopping.is_set():
        result = await worker.run_once()
        if result is not None:
            # 有积压时立即领取下一条，只有空队列才等待轮询间隔。
            continue
        try:
            await asyncio.wait_for(stopping.wait(), timeout=worker.settings.worker_poll_seconds)
        except TimeoutError:
            continue


if __name__ == "__main__":
    asyncio.run(run_loop())
