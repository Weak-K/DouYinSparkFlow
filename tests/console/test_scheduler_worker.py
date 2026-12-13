import asyncio
import logging
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from spark_console.config import Settings
from spark_console.crypto import CookieCipher
from spark_console.db import create_schema
from spark_console.executor import ExecutionResult, ExecutionStage
from spark_console.models import (
    DouyinAccount,
    DouyinContactIdentity,
    DouyinConversation,
    SparkTask,
    SparkTaskTargetIdentity,
    TaskRun,
    User,
    WorkerLock,
)
from core.web_chat import DouyinUserIdentity
from spark_console.notify import MailSettings
from spark_console.scheduler import claim_next_due_task, compute_next_run
from spark_console.services.accounts import AccountService
from spark_console.services.audits import AuditService
from spark_console.worker import Worker, configure_worker_logging


class SchedulerTests(unittest.TestCase):
    def test_compute_next_run_uses_shanghai_timezone(self):
        now = datetime(2026, 8, 25, 0, 30, tzinfo=timezone.utc)
        self.assertEqual(
            datetime(2026, 8, 25, 1, 0, tzinfo=timezone.utc),
            compute_next_run("09:00", now),
        )

    def test_same_scheduled_run_can_only_be_claimed_once(self):
        engine = create_engine("sqlite:///:memory:")
        create_schema(engine)
        session = Session(engine)
        user = User(username="friend", password_hash="hash")
        session.add(user); session.flush()
        account = DouyinAccount(owner_user_id=user.id, display_name="main", encrypted_cookies=b"x", cookie_nonce=b"n")
        session.add(account); session.flush()
        now = datetime(2026, 8, 25, 1, 0, tzinfo=timezone.utc)
        task = SparkTask(owner_user_id=user.id, douyin_account_id=account.id, target_name="好友", send_time="09:00", message_template="今日火花", enabled=True, next_run_at=now)
        session.add(task); session.commit()
        first = claim_next_due_task(session, now, "one")
        session.commit()
        second = claim_next_due_task(session, now, "two")
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(now + timedelta(days=1), task.next_run_at.replace(tzinfo=timezone.utc))
        session.close(); engine.dispose()


class _RecordingExecutor:
    def __init__(self, discovered_names=(), discovered_identities=()):
        self.credential_version = None
        self.payload_reference = None
        self.target_sec_uid = None
        self.refresh_targets = None
        self.target_aliases = ()
        self._discovered_names = tuple(discovered_names)
        self._discovered_identities = tuple(discovered_identities)

    async def execute(
        self,
        cookie_payload,
        target,
        message,
        credential_version=1,
        target_sec_uid=None,
        refresh_targets=False,
        target_aliases=(),
    ):
        self.credential_version = credential_version
        self.payload_reference = cookie_payload
        self.target_sec_uid = target_sec_uid
        self.refresh_targets = refresh_targets
        self.target_aliases = tuple(target_aliases)
        return ExecutionResult(
            True,
            ExecutionStage.COMPLETE,
            discovered_names=self._discovered_names,
            discovered_identities=self._discovered_identities,
        )


class _RaisingExecutor:
    async def execute(self, *_args, **_kwargs):
        raise RuntimeError("sensitive-worker-exception")


class _RetryableExecutor:
    async def execute(self, *_args, **_kwargs):
        return ExecutionResult(
            False,
            ExecutionStage.AUTHENTICATING,
            "network_unavailable",
            "网络暂时不可用",
            retryable=True,
        )


class _CookieInvalidExecutor:
    def __init__(self, error_code="cookie_invalid"):
        self.error_code = error_code

    async def execute(self, *_args, **_kwargs):
        return ExecutionResult(
            False,
            ExecutionStage.AUTHENTICATING,
            self.error_code,
            "抖音登录已失效",
            retryable=False,
        )


class _BlockingExecutor:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(self, *_args, **_kwargs):
        self.started.set()
        await self.release.wait()
        return ExecutionResult(True, ExecutionStage.COMPLETE)


class _HangingExecutor:
    def __init__(self):
        self.cancelled = False

    async def execute(self, *_args, **_kwargs):
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def _worker_settings(data_dir: Path) -> Settings:
    cookie_key = data_dir / "cookie.key"
    session_key = data_dir / "session.key"
    cookie_key.write_bytes(b"w" * 32)
    session_key.write_bytes(b"s" * 32)
    return Settings(
        data_dir=data_dir,
        database_url=f"sqlite:///{data_dir / 'worker.db'}",
        cookie_key_file=cookie_key,
        session_key_file=session_key,
    )


def _storage_state() -> dict:
    return {
        "cookies": [
            {
                "name": "sid",
                "value": "worker-secret-marker",
                "domain": ".douyin.com",
                "path": "/",
                "expires": -1,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
        ],
        "origins": [],
    }


class WorkerLoggingTests(unittest.TestCase):
    def test_configure_worker_logging_attaches_handlers_only_once(self):
        names = ("spark.worker", "spark_console.executor")
        previous = {
            name: (
                logging.getLogger(name).handlers[:],
                logging.getLogger(name).level,
                logging.getLogger(name).propagate,
            )
            for name in names
        }
        try:
            for name in names:
                logging.getLogger(name).handlers.clear()

            configure_worker_logging()
            counts = {name: len(logging.getLogger(name).handlers) for name in names}
            for name, count in counts.items():
                self.assertEqual(2, count)
                self.assertTrue(logging.getLogger(name).propagate)

            configure_worker_logging()
            for name, count in counts.items():
                self.assertEqual(count, len(logging.getLogger(name).handlers))
        finally:
            for name, (handlers, level, propagate) in previous.items():
                target = logging.getLogger(name)
                for handler in target.handlers:
                    if handler not in handlers:
                        handler.close()
                target.handlers[:] = handlers
                target.setLevel(level)
                target.propagate = propagate


class WorkerCredentialTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().slow_callback_duration = 1.0

    async def test_worker_refreshes_health_lease_even_when_no_task_is_due(self):
        now = datetime(2026, 8, 25, 1, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            (data_dir / "cookie.key").write_bytes(b"w" * 32)
            (data_dir / "session.key").write_bytes(b"s" * 32)
            settings = Settings(
                data_dir=data_dir,
                database_url=f"sqlite:///{data_dir / 'heartbeat.db'}",
                cookie_key_file=data_dir / "cookie.key",
                session_key_file=data_dir / "session.key",
                worker_poll_seconds=10,
            )
            engine = create_engine(settings.database_url)
            create_schema(engine)
            worker = Worker(settings, engine, executor=_RecordingExecutor(), started_at=now)

            result = await worker.run_once(now)

            self.assertIsNone(result)
            with Session(engine) as session:
                lock = session.get(WorkerLock, 1)
                self.assertEqual(worker.worker_id, lock.worker_id)
                self.assertEqual(now + timedelta(seconds=30), lock.lease_until.replace(tzinfo=timezone.utc))
            engine.dispose()

    async def test_worker_marks_account_invalid_after_authentication_rejection(self):
        now = datetime(2026, 8, 25, 1, 0, tzinfo=timezone.utc)
        for error_code in ("cookie_invalid", "cookie_expired"):
            with self.subTest(error_code=error_code), tempfile.TemporaryDirectory() as directory:
                data_dir = Path(directory)
                (data_dir / "cookie.key").write_bytes(b"w" * 32)
                (data_dir / "session.key").write_bytes(b"s" * 32)
                settings = Settings(data_dir=data_dir, database_url=f"sqlite:///{data_dir / 'invalid.db'}", cookie_key_file=data_dir / "cookie.key", session_key_file=data_dir / "session.key")
                engine = create_engine(settings.database_url)
                create_schema(engine)
                try:
                    with Session(engine) as session:
                        user = User(username="invalid-owner", password_hash="hash")
                        session.add(user)
                        session.flush()
                        account = AccountService(session, CookieCipher(b"w" * 32), AuditService(session)).create(user.id, "登录账号", '[{"name":"sid","value":"x"}]')
                        account.validation_state = "valid"
                        task = SparkTask(owner_user_id=user.id, douyin_account_id=account.id, target_name="好友", send_time="09:00", message_template="消息", enabled=True, next_run_at=now)
                        session.add(task)
                        session.commit()
                        account_id = account.id

                    result = await Worker(settings, engine, executor=_CookieInvalidExecutor(error_code), started_at=now).run_once(now)

                    self.assertEqual(error_code, result.error_code)
                    with Session(engine) as session:
                        self.assertEqual("invalid", session.get(DouyinAccount, account_id).validation_state)
                finally:
                    engine.dispose()

    async def _build_owner_with_expiring_cookie(self, engine, now, *, email):
        with Session(engine) as session:
            user = User(username="alert-owner", password_hash="hash", email=email)
            session.add(user)
            session.flush()
            account = AccountService(
                session, CookieCipher(b"w" * 32), AuditService(session)
            ).create(user.id, "提醒账号", '[{"name":"sid","value":"x"}]')
            account.validation_state = "valid"
            task = SparkTask(
                owner_user_id=user.id,
                douyin_account_id=account.id,
                target_name="好友",
                send_time="09:00",
                message_template="消息",
                enabled=True,
                next_run_at=now,
            )
            session.add(task)
            session.commit()
            return account.id, task.id

    async def test_worker_emails_the_owner_once_when_the_cookie_expires(self):
        now = datetime(2026, 8, 25, 1, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            (data_dir / "cookie.key").write_bytes(b"w" * 32)
            (data_dir / "session.key").write_bytes(b"s" * 32)
            settings = Settings(data_dir=data_dir, database_url=f"sqlite:///{data_dir / 'alert.db'}", cookie_key_file=data_dir / "cookie.key", session_key_file=data_dir / "session.key")
            engine = create_engine(settings.database_url)
            create_schema(engine)
            try:
                account_id, task_id = await self._build_owner_with_expiring_cookie(
                    engine, now, email="owner@example.com"
                )
                mail_settings = MailSettings(
                    host="smtp.example.com",
                    username="sender@example.com",
                    password="secret",
                    sender="sender@example.com",
                )
                with patch(
                    "spark_console.worker.notify_cookie_expired", return_value=True
                ) as sender:
                    worker = Worker(
                        settings,
                        engine,
                        executor=_CookieInvalidExecutor("cookie_expired"),
                        started_at=now,
                        mail_settings=mail_settings,
                    )
                    await worker.run_once(now)

                    # 次日该任务再次到期：账号仍是失效状态，不能再重复打扰用户。
                    with Session(engine) as session:
                        session.get(SparkTask, task_id).next_run_at = now - timedelta(minutes=1)
                        session.commit()
                    await worker.run_once(now)

                self.assertEqual(1, sender.call_count)
                self.assertEqual("owner@example.com", sender.call_args.args[1])
                self.assertEqual("alert-owner", sender.call_args.kwargs["owner_username"])
                self.assertEqual("提醒账号", sender.call_args.kwargs["account_name"])
                with Session(engine) as session:
                    self.assertEqual(
                        "invalid", session.get(DouyinAccount, account_id).validation_state
                    )
            finally:
                engine.dispose()

    async def test_worker_skips_cookie_alert_when_the_owner_has_no_email(self):
        now = datetime(2026, 8, 25, 1, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            (data_dir / "cookie.key").write_bytes(b"w" * 32)
            (data_dir / "session.key").write_bytes(b"s" * 32)
            settings = Settings(data_dir=data_dir, database_url=f"sqlite:///{data_dir / 'no-email.db'}", cookie_key_file=data_dir / "cookie.key", session_key_file=data_dir / "session.key")
            engine = create_engine(settings.database_url)
            create_schema(engine)
            try:
                account_id, _task_id = await self._build_owner_with_expiring_cookie(
                    engine, now, email=None
                )
                with patch(
                    "spark_console.worker.notify_cookie_expired", return_value=True
                ) as sender:
                    await Worker(
                        settings,
                        engine,
                        executor=_CookieInvalidExecutor(),
                        started_at=now,
                        mail_settings=MailSettings(
                            host="smtp.example.com",
                            username="sender@example.com",
                            password="secret",
                            sender="sender@example.com",
                            alert_recipients=("ops@example.com",),
                        ),
                    ).run_once(now)

                # 没有主人邮箱时不转发给其他账号，避免跨账号泄露。
                self.assertEqual(1, sender.call_count)
                self.assertIsNone(sender.call_args.args[1])
                with Session(engine) as session:
                    self.assertEqual(
                        "invalid", session.get(DouyinAccount, account_id).validation_state
                    )
            finally:
                engine.dispose()

    async def test_worker_passes_account_version_and_clears_decrypted_payload(self):
        now = datetime(2026, 8, 25, 1, 0, tzinfo=timezone.utc)
        scheduled = now - timedelta(seconds=5)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            cookie_key = data_dir / "cookie.key"
            session_key = data_dir / "session.key"
            cookie_key.write_bytes(b"w" * 32)
            session_key.write_bytes(b"s" * 32)
            settings = Settings(
                data_dir=data_dir,
                database_url=f"sqlite:///{data_dir / 'worker.db'}",
                cookie_key_file=cookie_key,
                session_key_file=session_key,
            )
            engine = create_engine(settings.database_url)
            create_schema(engine)
            with Session(engine) as session:
                user = User(username="worker-owner", password_hash="hash")
                session.add(user)
                session.flush()
                account = AccountService(
                    session, CookieCipher(b"w" * 32), AuditService(session)
                ).create_from_storage_state(
                    user.id,
                    "扫码账号",
                    {
                        "cookies": [
                            {
                                "name": "sid",
                                "value": "worker-secret-marker",
                                "domain": ".douyin.com",
                                "path": "/",
                                "expires": -1,
                                "httpOnly": True,
                                "secure": True,
                                "sameSite": "Lax",
                            }
                        ],
                        "origins": [],
                    },
                )
                task = SparkTask(
                    owner_user_id=user.id,
                    douyin_account_id=account.id,
                    target_name="好友",
                    send_time="09:00",
                    message_template="今日火花",
                    enabled=True,
                    next_run_at=scheduled,
                )
                session.add(task)
                session.flush()
                session.add(
                    SparkTaskTargetIdentity(
                        task_id=task.id,
                        sec_uid="stable-user-id",
                    )
                )
                session.commit()

            executor = _RecordingExecutor()
            payload = bytearray(b"worker-secret-marker")
            decrypted = False
            original_get = Session.get

            def decrypt_for_worker(_service, _account_id):
                nonlocal decrypted
                decrypted = True
                return payload

            def reject_post_decrypt_lookup(db, entity, ident, **kwargs):
                if entity is DouyinAccount and decrypted:
                    raise RuntimeError("database lookup after credential decryption")
                return original_get(db, entity, ident, **kwargs)

            try:
                with patch.object(
                    AccountService, "decrypt_for_worker", decrypt_for_worker
                ), patch.object(Session, "get", reject_post_decrypt_lookup):
                    result = await Worker(
                        settings, engine, executor=executor, started_at=now
                    ).run_once(now)
            finally:
                engine.dispose()
            self.assertEqual("success", result.status)
            self.assertEqual(2, executor.credential_version)
            self.assertEqual("stable-user-id", executor.target_sec_uid)
            self.assertEqual(0, len(payload))

    async def test_worker_passes_stored_identity_aliases_to_the_executor(self):
        """页面抓不到别名时（目标不在会话列表里），必须用库里存的历史身份兜底。"""

        now = datetime(2026, 9, 24, 1, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            (data_dir / "cookie.key").write_bytes(b"w" * 32)
            (data_dir / "session.key").write_bytes(b"s" * 32)
            settings = Settings(
                data_dir=data_dir,
                database_url=f"sqlite:///{data_dir / 'worker.db'}",
                cookie_key_file=data_dir / "cookie.key",
                session_key_file=data_dir / "session.key",
            )
            engine = create_engine(settings.database_url)
            create_schema(engine)
            with Session(engine) as session:
                user = User(username="alias-owner", password_hash="hash")
                session.add(user)
                session.flush()
                account = DouyinAccount(
                    owner_user_id=user.id,
                    display_name="alias-account",
                    encrypted_cookies=b"x",
                    cookie_nonce=b"n",
                )
                session.add(account)
                session.flush()
                session.add(
                    DouyinContactIdentity(
                        account_id=account.id,
                        sec_uid="stable-user-id",
                        nickname="旧昵称",
                        unique_id="wxid123",
                        remark_name="备注",
                    )
                )
                task = SparkTask(
                    owner_user_id=user.id,
                    douyin_account_id=account.id,
                    target_name="好友",
                    send_time="09:00",
                    message_template="今日火花",
                    enabled=True,
                    next_run_at=now,
                )
                session.add(task)
                session.flush()
                session.add(
                    SparkTaskTargetIdentity(task_id=task.id, sec_uid="stable-user-id")
                )
                session.commit()

            executor = _RecordingExecutor()
            try:
                with patch.object(
                    AccountService,
                    "decrypt_for_worker",
                    lambda *_args: bytearray(b"x"),
                ):
                    await Worker(
                        settings, engine, executor=executor, started_at=now
                    ).run_once(now)
            finally:
                engine.dispose()

            # 顺序 = 备注 → 昵称 → 抖音号 → 短号；空值被过滤掉
            self.assertEqual(("备注", "旧昵称", "wxid123"), executor.target_aliases)

    async def test_browser_execution_does_not_hold_sqlite_write_lock(self):
        now = datetime(2026, 8, 30, 1, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            cookie_key = data_dir / "cookie.key"
            session_key = data_dir / "session.key"
            cookie_key.write_bytes(b"w" * 32)
            session_key.write_bytes(b"s" * 32)
            settings = Settings(
                data_dir=data_dir,
                database_url=f"sqlite:///{data_dir / 'worker.db'}",
                cookie_key_file=cookie_key,
                session_key_file=session_key,
            )
            engine = create_engine(
                settings.database_url,
                connect_args={"timeout": 0.05},
            )
            create_schema(engine)
            try:
                with Session(engine) as session:
                    owner = User(username="lock-owner", password_hash="hash")
                    session.add(owner)
                    session.flush()
                    account = AccountService(
                        session, CookieCipher(b"w" * 32), AuditService(session)
                    ).create_from_storage_state(
                        owner.id,
                        "扫码账号",
                        {
                            "cookies": [
                                {
                                    "name": "sid",
                                    "value": "lock-test-marker",
                                    "domain": ".douyin.com",
                                    "path": "/",
                                    "expires": -1,
                                    "httpOnly": True,
                                    "secure": True,
                                    "sameSite": "Lax",
                                }
                            ],
                            "origins": [],
                        },
                    )
                    session.add(
                        SparkTask(
                            owner_user_id=owner.id,
                            douyin_account_id=account.id,
                            target_name="好友",
                            send_time="09:00",
                            message_template="今日火花",
                            enabled=True,
                            next_run_at=now,
                        )
                    )
                    session.commit()

                executor = _BlockingExecutor()
                task = asyncio.create_task(
                    Worker(
                        settings,
                        engine,
                        executor=executor,
                        started_at=now,
                    ).run_once(now)
                )
                await asyncio.wait_for(executor.started.wait(), timeout=0.2)
                try:
                    with Session(engine) as session:
                        lease = session.get(WorkerLock, 1).lease_until.replace(
                            tzinfo=timezone.utc
                        )
                        self.assertGreaterEqual(
                            lease, now + timedelta(seconds=180)
                        )
                        session.add(
                            User(username="concurrent-login", password_hash="hash")
                        )
                        session.commit()
                finally:
                    executor.release.set()
                    result = await asyncio.wait_for(task, timeout=0.2)
                self.assertEqual("success", result.status)
            finally:
                engine.dispose()

    async def test_browser_execution_timeout_is_persisted_and_cancelled(self):
        now = datetime(2026, 8, 30, 2, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            cookie_key = data_dir / "cookie.key"
            session_key = data_dir / "session.key"
            cookie_key.write_bytes(b"w" * 32)
            session_key.write_bytes(b"s" * 32)
            settings = Settings(
                data_dir=data_dir,
                database_url=f"sqlite:///{data_dir / 'worker.db'}",
                cookie_key_file=cookie_key,
                session_key_file=session_key,
            )
            engine = create_engine(settings.database_url)
            create_schema(engine)
            try:
                with Session(engine) as session:
                    owner = User(username="timeout-owner", password_hash="hash")
                    session.add(owner)
                    session.flush()
                    account = AccountService(
                        session, CookieCipher(b"w" * 32), AuditService(session)
                    ).create_from_storage_state(
                        owner.id,
                        "扫码账号",
                        {
                            "cookies": [
                                {
                                    "name": "sid",
                                    "value": "timeout-test-marker",
                                    "domain": ".douyin.com",
                                    "path": "/",
                                    "expires": -1,
                                    "httpOnly": True,
                                    "secure": True,
                                    "sameSite": "Lax",
                                }
                            ],
                            "origins": [],
                        },
                    )
                    session.add(
                        SparkTask(
                            owner_user_id=owner.id,
                            douyin_account_id=account.id,
                            target_name="好友",
                            send_time="10:00",
                            message_template="今日火花",
                            enabled=True,
                            next_run_at=now,
                        )
                    )
                    session.commit()

                executor = _HangingExecutor()
                result = await Worker(
                    settings,
                    engine,
                    executor=executor,
                    started_at=now,
                    execution_timeout_seconds=0.02,
                ).run_once(now)

                self.assertTrue(executor.cancelled)
                self.assertEqual("failed", result.status)
                self.assertEqual("execution_timeout", result.error_code)
                with Session(engine) as session:
                    persisted = session.scalar(select(TaskRun))
                    self.assertEqual("failed", persisted.status)
                    self.assertEqual("execution_timeout", persisted.error_code)
            finally:
                engine.dispose()

    async def test_worker_startup_recovers_interrupted_committed_run(self):
        now = datetime(2026, 8, 30, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            cookie_key = data_dir / "cookie.key"
            session_key = data_dir / "session.key"
            cookie_key.write_bytes(b"w" * 32)
            session_key.write_bytes(b"s" * 32)
            settings = Settings(
                data_dir=data_dir,
                database_url=f"sqlite:///{data_dir / 'worker.db'}",
                cookie_key_file=cookie_key,
                session_key_file=session_key,
            )
            engine = create_engine(settings.database_url)
            create_schema(engine)
            try:
                with Session(engine) as session:
                    owner = User(username="restart-owner", password_hash="hash")
                    session.add(owner)
                    session.flush()
                    account = DouyinAccount(
                        owner_user_id=owner.id,
                        display_name="main",
                        encrypted_cookies=b"not-needed",
                        cookie_nonce=b"not-needed",
                    )
                    session.add(account)
                    session.flush()
                    task = SparkTask(
                        owner_user_id=owner.id,
                        douyin_account_id=account.id,
                        target_name="好友",
                        send_time="11:00",
                        message_template="今日火花",
                        enabled=True,
                        next_run_at=now + timedelta(days=1),
                    )
                    session.add(task)
                    session.flush()
                    run = TaskRun(
                        task_id=task.id,
                        scheduled_for=now - timedelta(minutes=2),
                        status="running",
                        stage="claimed",
                        started_at=now - timedelta(minutes=2),
                    )
                    session.add(run)
                    session.commit()
                    task_id = task.id
                    run_id = run.id

                Worker(settings, engine, executor=_RecordingExecutor(), started_at=now)

                with Session(engine) as session:
                    recovered_run = session.get(TaskRun, run_id)
                    recovered_task = session.get(SparkTask, task_id)
                    self.assertEqual("failed", recovered_run.status)
                    self.assertEqual("worker_interrupted", recovered_run.error_code)
                    self.assertEqual(
                        now + timedelta(minutes=1),
                        recovered_task.next_run_at.replace(tzinfo=timezone.utc),
                    )
            finally:
                engine.dispose()

    async def test_retryable_failure_retries_after_one_then_five_minutes(self):
        now = datetime(2026, 8, 25, 1, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            cookie_key = data_dir / "cookie.key"
            session_key = data_dir / "session.key"
            cookie_key.write_bytes(b"w" * 32)
            session_key.write_bytes(b"s" * 32)
            settings = Settings(
                data_dir=data_dir,
                database_url=f"sqlite:///{data_dir / 'worker.db'}",
                cookie_key_file=cookie_key,
                session_key_file=session_key,
            )
            engine = create_engine(settings.database_url)
            create_schema(engine)
            try:
                with Session(engine) as session:
                    user = User(username="retry-owner", password_hash="hash")
                    session.add(user)
                    session.flush()
                    account = AccountService(
                        session, CookieCipher(b"w" * 32), AuditService(session)
                    ).create_from_storage_state(
                        user.id,
                        "扫码账号",
                        {
                            "cookies": [
                                {
                                    "name": "sid",
                                    "value": "retry-secret-marker",
                                    "domain": ".douyin.com",
                                    "path": "/",
                                    "expires": -1,
                                    "httpOnly": True,
                                    "secure": True,
                                    "sameSite": "Lax",
                                }
                            ],
                            "origins": [],
                        },
                    )
                    task = SparkTask(
                        owner_user_id=user.id,
                        douyin_account_id=account.id,
                        target_name="好友",
                        send_time="09:00",
                        message_template="今日火花",
                        enabled=True,
                        next_run_at=now,
                    )
                    session.add(task)
                    session.commit()
                    task_id = task.id

                worker = Worker(
                    settings,
                    engine,
                    executor=_RetryableExecutor(),
                    started_at=now,
                )
                first = await worker.run_once(now)
                self.assertEqual("retry_scheduled_1m", first.error_code)
                # 收尾时间必须取「真实此刻」而不是 claim 时间：否则
                # started_at == finished_at，本次实际卡了多久就查不出来了。
                self.assertGreater(
                    first.finished_at.replace(tzinfo=timezone.utc),
                    first.started_at.replace(tzinfo=timezone.utc),
                )
                with Session(engine) as session:
                    self.assertEqual(
                        now + timedelta(minutes=1),
                        session.get(SparkTask, task_id).next_run_at.replace(tzinfo=timezone.utc),
                    )

                second_time = now + timedelta(minutes=1)
                second = await worker.run_once(second_time)
                self.assertEqual("retry_scheduled_5m", second.error_code)
                with Session(engine) as session:
                    self.assertEqual(
                        second_time + timedelta(minutes=5),
                        session.get(SparkTask, task_id).next_run_at.replace(tzinfo=timezone.utc),
                    )

                third_time = second_time + timedelta(minutes=5)
                third = await worker.run_once(third_time)
                self.assertEqual("network_unavailable", third.error_code)
                with Session(engine) as session:
                    task = session.get(SparkTask, task_id)
                    self.assertGreater(
                        task.next_run_at.replace(tzinfo=timezone.utc),
                        third_time + timedelta(hours=20),
                    )
                    self.assertEqual(3, len(session.scalars(select(TaskRun)).all()))
            finally:
                engine.dispose()

    async def test_worker_startup_records_but_never_sends_tasks_missed_while_offline(self):
        scheduled = datetime(2026, 8, 26, 8, 36, tzinfo=timezone.utc)
        started = scheduled + timedelta(minutes=20)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            cookie_key = data_dir / "cookie.key"
            session_key = data_dir / "session.key"
            cookie_key.write_bytes(b"w" * 32)
            session_key.write_bytes(b"s" * 32)
            settings = Settings(
                data_dir=data_dir,
                database_url=f"sqlite:///{data_dir / 'worker.db'}",
                cookie_key_file=cookie_key,
                session_key_file=session_key,
            )
            engine = create_engine(settings.database_url)
            create_schema(engine)
            with Session(engine) as session:
                user = User(username="offline-owner", password_hash="hash")
                session.add(user)
                session.flush()
                account = DouyinAccount(
                    owner_user_id=user.id,
                    display_name="main",
                    encrypted_cookies=b"not-needed",
                    cookie_nonce=b"not-needed",
                )
                session.add(account)
                session.flush()
                task = SparkTask(
                    owner_user_id=user.id,
                    douyin_account_id=account.id,
                    target_name="好友",
                    send_time="16:36",
                    message_template="今日火花",
                    enabled=True,
                    next_run_at=scheduled,
                )
                session.add(task)
                session.commit()

            executor = _RecordingExecutor()
            result = await Worker(
                settings,
                engine,
                executor=executor,
                started_at=started,
            ).run_once(started)

            self.assertEqual("skipped", result.status)
            self.assertEqual("missed_startup", result.stage)
            self.assertEqual("worker_was_offline", result.error_code)
            self.assertIsNone(executor.payload_reference)
            with Session(engine) as session:
                persisted = session.scalar(select(TaskRun))
                self.assertEqual("skipped", persisted.status)
            engine.dispose()

    async def test_unexpected_executor_error_is_recorded_without_crashing_worker(self):
        now = datetime(2026, 8, 26, 9, 0, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            cookie_key = data_dir / "cookie.key"
            session_key = data_dir / "session.key"
            cookie_key.write_bytes(b"w" * 32)
            session_key.write_bytes(b"s" * 32)
            settings = Settings(
                data_dir=data_dir,
                database_url=f"sqlite:///{data_dir / 'worker.db'}",
                cookie_key_file=cookie_key,
                session_key_file=session_key,
            )
            engine = create_engine(settings.database_url)
            create_schema(engine)
            try:
                with Session(engine) as session:
                    user = User(username="error-owner", password_hash="hash")
                    session.add(user)
                    session.flush()
                    account = AccountService(
                        session, CookieCipher(b"w" * 32), AuditService(session)
                    ).create_from_storage_state(
                        user.id,
                        "扫码账号",
                        {
                            "cookies": [
                                {
                                    "name": "sid",
                                    "value": "worker-secret-marker",
                                    "domain": ".douyin.com",
                                    "path": "/",
                                    "expires": -1,
                                    "httpOnly": True,
                                    "secure": True,
                                    "sameSite": "Lax",
                                }
                            ],
                            "origins": [],
                        },
                    )
                    session.add(
                        SparkTask(
                            owner_user_id=user.id,
                            douyin_account_id=account.id,
                            target_name="好友",
                            send_time="17:00",
                            message_template="今日火花",
                            enabled=True,
                            next_run_at=now - timedelta(seconds=5),
                        )
                    )
                    session.commit()

                result = await Worker(
                    settings,
                    engine,
                    executor=_RaisingExecutor(),
                    started_at=now - timedelta(minutes=1),
                ).run_once(now)

                self.assertEqual("failed", result.status)
                self.assertEqual("worker_error", result.stage)
                self.assertEqual("unexpected_error", result.error_code)
                self.assertNotIn("sensitive-worker-exception", result.error_summary)
                with Session(engine) as session:
                    persisted = session.scalar(select(TaskRun))
                    self.assertEqual("failed", persisted.status)
            finally:
                engine.dispose()

    async def test_worker_refreshes_the_friend_snapshot_only_when_it_is_stale(self):
        now = datetime(2026, 9, 22, 1, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            settings = _worker_settings(data_dir)
            engine = create_engine(settings.database_url)
            create_schema(engine)
            try:
                with Session(engine) as session:
                    user = User(username="snapshot-owner", password_hash="hash")
                    session.add(user)
                    session.flush()
                    service = AccountService(
                        session, CookieCipher(b"w" * 32), AuditService(session)
                    )
                    stale_account = service.create_from_storage_state(
                        user.id, "没有快照的账号", _storage_state()
                    )
                    fresh_account = service.create_from_storage_state(
                        user.id,
                        "刚刷新过的账号",
                        _storage_state(),
                        conversation_names=("最近聊过的好友",),
                    )
                    for conversation in session.scalars(
                        select(DouyinConversation)
                    ).all():
                        conversation.discovered_at = now
                    session.add(
                        SparkTask(
                            owner_user_id=user.id,
                            douyin_account_id=stale_account.id,
                            target_name="好友",
                            send_time="09:00",
                            message_template="今日火花",
                            enabled=True,
                            next_run_at=now - timedelta(minutes=2),
                        )
                    )
                    session.add(
                        SparkTask(
                            owner_user_id=user.id,
                            douyin_account_id=fresh_account.id,
                            target_name="好友",
                            send_time="09:00",
                            message_template="今日火花",
                            enabled=True,
                            next_run_at=now - timedelta(minutes=1),
                        )
                    )
                    session.commit()

                executor = _RecordingExecutor()
                worker = Worker(
                    settings,
                    engine,
                    executor=executor,
                    started_at=now - timedelta(minutes=5),
                )
                first = await worker.run_once(now)
                self.assertEqual("success", first.status)
                self.assertTrue(executor.refresh_targets)

                executor.refresh_targets = None
                second = await worker.run_once(now)
                self.assertEqual("success", second.status)
                self.assertFalse(executor.refresh_targets)
            finally:
                engine.dispose()

    async def test_worker_persists_discovered_friends_from_a_run(self):
        now = datetime(2026, 9, 22, 1, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            settings = _worker_settings(data_dir)
            engine = create_engine(settings.database_url)
            create_schema(engine)
            try:
                with Session(engine) as session:
                    user = User(username="discovery-owner", password_hash="hash")
                    session.add(user)
                    session.flush()
                    account = AccountService(
                        session, CookieCipher(b"w" * 32), AuditService(session)
                    ).create_from_storage_state(
                        user.id, "扫码账号", _storage_state()
                    )
                    session.add(
                        SparkTask(
                            owner_user_id=user.id,
                            douyin_account_id=account.id,
                            target_name="好友",
                            send_time="09:00",
                            message_template="今日火花",
                            enabled=True,
                            next_run_at=now - timedelta(seconds=5),
                        )
                    )
                    session.commit()
                    account_id = account.id

                executor = _RecordingExecutor(
                    discovered_names=("Alp", "新加的好友"),
                    discovered_identities=(
                        DouyinUserIdentity(
                            sec_uid="sec-alp", nickname="Alp", unique_id="alp001"
                        ),
                    ),
                )
                result = await Worker(
                    settings,
                    engine,
                    executor=executor,
                    started_at=now - timedelta(minutes=1),
                ).run_once(now)

                self.assertEqual("success", result.status)
                with Session(engine) as session:
                    names = set(
                        session.scalars(select(DouyinConversation.display_name)).all()
                    )
                    self.assertEqual({"Alp", "新加的好友"}, names)
                    identity = session.get(
                        DouyinContactIdentity, (account_id, "sec-alp")
                    )
                    self.assertIsNotNone(identity)
                    self.assertEqual("alp001", identity.unique_id)
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
