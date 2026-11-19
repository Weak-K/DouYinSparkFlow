import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from spark_console.notify import (
    DEFAULT_COOLDOWN_MINUTES,
    DEFAULT_SMTP_HOST,
    DEFAULT_SMTP_PORT,
    MailSettings,
    alert_task_failure,
    notify_cookie_expired,
    parse_recipients,
    send_mail,
    TaskFailureContext,
)


ALERTS = ("ops@example.com",)
CONFIGURED = MailSettings(
    host="smtp.example.com",
    port=465,
    username="sender@example.com",
    password="secret",
    sender="sender@example.com",
    alert_recipients=ALERTS,
)


class MailSettingsTests(unittest.TestCase):
    def test_missing_credentials_are_not_configured(self):
        settings = MailSettings.from_environ({})

        self.assertFalse(settings.configured)
        self.assertEqual(DEFAULT_SMTP_HOST, settings.host)
        self.assertEqual(DEFAULT_SMTP_PORT, settings.port)
        self.assertEqual((), settings.alert_recipients)
        self.assertEqual(DEFAULT_COOLDOWN_MINUTES, settings.cooldown_minutes)

    def test_environ_overrides_host_port_security_and_sender(self):
        settings = MailSettings.from_environ(
            {
                "SPARK_SMTP_HOST": "smtp.example.com",
                "SPARK_SMTP_PORT": "587",
                "SPARK_SMTP_SECURITY": "starttls",
                "SPARK_SMTP_USER": "sender@example.com",
                "SPARK_SMTP_PASSWORD": "secret",
            }
        )

        self.assertTrue(settings.configured)
        self.assertEqual(
            ("smtp.example.com", 587, "starttls"),
            (settings.host, settings.port, settings.security),
        )
        self.assertEqual("sender@example.com", settings.sender)

    def test_explicit_from_address_wins_and_bad_values_fall_back(self):
        settings = MailSettings.from_environ(
            {
                "SPARK_SMTP_PORT": "not-a-port",
                "SPARK_SMTP_SECURITY": "carrier-pigeon",
                "SPARK_SMTP_USER": "sender@example.com",
                "SPARK_SMTP_PASSWORD": "secret",
                "SPARK_SMTP_FROM": "alerts@example.com",
                "SPARK_ALERT_COOLDOWN_MINUTES": "15",
            }
        )

        self.assertEqual(("ssl", DEFAULT_SMTP_PORT), (settings.security, settings.port))
        self.assertEqual("alerts@example.com", settings.sender)
        self.assertEqual(15, settings.cooldown_minutes)

    def test_recipients_split_on_commas_semicolons_and_whitespace(self):
        settings = MailSettings.from_environ(
            {"SPARK_ALERT_EMAIL_TO": " a@example.com, b@example.com;c@example.com "}
        )

        self.assertEqual(
            ("a@example.com", "b@example.com", "c@example.com"),
            settings.alert_recipients,
        )
        self.assertEqual((), parse_recipients("   "))


class SendMailTests(unittest.TestCase):
    def test_unconfigured_smtp_skips_sending_without_touching_the_network(self):
        with self.assertLogs("spark.notify", level="WARNING"), patch(
            "spark_console.notify.smtplib.SMTP_SSL"
        ) as smtp:
            sent = send_mail(MailSettings(), "owner@example.com", "主题", "正文")

        self.assertFalse(sent)
        smtp.assert_not_called()

    def test_empty_recipient_is_skipped(self):
        with self.assertLogs("spark.notify", level="WARNING"), patch(
            "spark_console.notify.smtplib.SMTP_SSL"
        ) as smtp:
            sent = send_mail(CONFIGURED, [], "主题", "正文")

        self.assertFalse(sent)
        smtp.assert_not_called()

    def test_send_mail_reaches_only_the_owner_address(self):
        with patch("spark_console.notify.smtplib.SMTP_SSL") as smtp:
            sent = send_mail(CONFIGURED, "owner@example.com", "【火花控制台】测试", "正文")

        self.assertTrue(sent)
        server = smtp.return_value.__enter__.return_value
        server.login.assert_called_once_with("sender@example.com", "secret")
        sender, recipients, _payload = server.sendmail.call_args.args
        self.assertEqual("sender@example.com", sender)
        self.assertEqual(["owner@example.com"], recipients)

    def test_send_mail_supports_multiple_recipients(self):
        with patch("spark_console.notify.smtplib.SMTP_SSL") as smtp:
            send_mail(CONFIGURED, ["a@example.com", "b@example.com"], "主题", "正文")

        server = smtp.return_value.__enter__.return_value
        self.assertEqual(
            ["a@example.com", "b@example.com"], server.sendmail.call_args.args[1]
        )

    def test_starttls_uses_plain_smtp_with_starttls_upgrade(self):
        settings = MailSettings(
            host="smtp.example.com",
            port=587,
            username="sender@example.com",
            password="secret",
            sender="sender@example.com",
            security="starttls",
        )
        with patch("spark_console.notify.smtplib.SMTP") as smtp:
            sent = send_mail(settings, "owner@example.com", "主题", "正文")

        self.assertTrue(sent)
        server = smtp.return_value.__enter__.return_value
        server.starttls.assert_called_once()
        server.login.assert_called_once()

    def test_smtp_failures_are_swallowed(self):
        with self.assertLogs("spark.notify", level="WARNING"), patch(
            "spark_console.notify.smtplib.SMTP_SSL", side_effect=OSError("boom")
        ):
            sent = send_mail(CONFIGURED, "owner@example.com", "主题", "正文")

        self.assertFalse(sent)


class CookieAlertTests(unittest.TestCase):
    def test_cookie_alert_targets_the_account_owner_only(self):
        with patch("spark_console.notify.send_mail", return_value=True) as sender:
            sent = notify_cookie_expired(
                CONFIGURED,
                "owner@example.com",
                owner_username="friend",
                account_name="我的小号",
                occurred_at="2026-09-20 09:00:00 CST",
            )

        self.assertTrue(sent)
        recipients, subject, body = sender.call_args.args[1:]
        self.assertEqual(["owner@example.com"], recipients)
        self.assertNotIn(ALERTS[0], recipients)
        self.assertIn("我的小号", subject)
        self.assertIn("friend", body)
        self.assertIn("重新扫码绑定", body)

    def test_cookie_alert_without_owner_email_never_falls_back_to_ops(self):
        with self.assertLogs("spark.notify", level="WARNING"), patch(
            "spark_console.notify.send_mail"
        ) as sender:
            sent = notify_cookie_expired(
                CONFIGURED,
                None,
                owner_username="legacy-owner",
                account_name="旧账号",
                occurred_at="2026-09-20 09:00:00 CST",
            )

        self.assertFalse(sent)
        sender.assert_not_called()

    def test_cookie_alert_is_skipped_when_no_address_is_available_at_all(self):
        with self.assertLogs("spark.notify", level="WARNING"), patch(
            "spark_console.notify.send_mail"
        ) as sender:
            sent = notify_cookie_expired(
                MailSettings(),
                None,
                owner_username="legacy-owner",
                account_name="旧账号",
                occurred_at="2026-09-20 09:00:00 CST",
            )

        self.assertFalse(sent)
        sender.assert_not_called()

    def test_cookie_alert_includes_optional_detail(self):
        with patch("spark_console.notify.send_mail", return_value=True) as sender:
            notify_cookie_expired(
                CONFIGURED,
                "owner@example.com",
                owner_username="friend",
                account_name="小号",
                occurred_at="2026-09-20 09:00:00 CST",
                detail="redirected_to_login",
            )

        self.assertIn("redirected_to_login", sender.call_args.args[3])


class TaskFailureAlertTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = MailSettings(
            host="smtp.example.com",
            username="sender@example.com",
            password="secret",
            sender="sender@example.com",
            alert_recipients=ALERTS,
            data_dir=self.temp.name,
        )

    def alert(self, **kwargs):
        options = dict(
            recipient="owner@example.com",
            owner_user_id="owner-1",
            owner_username="owner",
            account_name="My account",
            target_name="Target",
            settings=self.settings,
        )
        options.update(kwargs)
        context = TaskFailureContext(
            owner_user_id=options.pop("owner_user_id"),
            recipient=options.pop("recipient"),
            owner_username=options.pop("owner_username"),
            account_name=options.pop("account_name"),
            target_name=options.pop("target_name"),
        )
        options["context"] = context
        return alert_task_failure(**options)

    def tearDown(self):
        self.temp.cleanup()

    def test_cookie_failures_are_left_to_the_per_user_notification(self):
        for error_code in ("cookie_invalid", "cookie_expired"):
            with self.subTest(error_code=error_code), patch(
                "spark_console.notify._send_async"
            ) as dispatcher:
                sent = self.alert(
                    stage="selecting_target",
                    error_code=error_code,
                    settings=self.settings,
                )

                self.assertFalse(sent)
                dispatcher.assert_not_called()

    def test_scheduled_retries_are_not_alerted(self):
        """「已安排自动重试」只是中间态，不该发全局告警，也不该占用冷却窗口。"""

        with patch("spark_console.notify._send_async") as dispatcher:
            one_minute = self.alert(
                stage="selecting_target",
                error_code="retry_scheduled_1m",
                error_summary="发送前遇到临时故障，已安排 1 分钟后重试",
                task_id="task-1",
                settings=self.settings,
            )
            five_minutes = self.alert(
                stage="selecting_target",
                error_code="retry_scheduled_5m",
                settings=self.settings,
            )

        self.assertFalse(one_minute)
        self.assertFalse(five_minutes)
        dispatcher.assert_not_called()
        # 没有任何状态写入 → 重试不会把冷却窗口烧掉，真正失败时仍能立刻告警
        self.assertFalse((Path(self.temp.name) / "alert-state.json").exists())

    def test_final_failure_after_retries_still_alerts(self):
        """重试机会用尽后的最终失败必须照发，别被上面的过滤误伤。"""

        with patch("spark_console.notify._send_async") as dispatcher:
            sent = self.alert(
                stage="selecting_target",
                error_code="conversation_not_opened",
                error_summary="已找到好友，但聊天窗口没有打开",
                task_id="6fb1ff75-be90-4000-a054-5745a1204b03",
                settings=self.settings,
            )

        self.assertTrue(sent)
        body = dispatcher.call_args.args[3]
        self.assertIn("conversation_not_opened", body)
        self.assertIn("6fb1ff75-be90-4000-a054-5745a1204b03", body)

    def test_target_not_found_suggests_search_and_privacy_checks_not_cookie_reset(self):
        with patch("spark_console.notify._send_async") as dispatcher:
            sent = self.alert(
                stage="selecting_target",
                error_code="target_not_found",
                error_summary="会话列表和精确搜索均未找到目标",
                task_id="run-target-lookup",
                settings=self.settings,
            )

        self.assertTrue(sent)
        body = dispatcher.call_args.args[3]
        self.assertIn("昵称或抖音号", body)
        self.assertIn("搜索与私信权限", body)
        self.assertIn("run-target-lookup", body)
        self.assertNotIn("重新扫码", body)
        self.assertNotIn("Cookie 已失效", body)

    def test_unavailable_search_control_is_reported_as_page_issue(self):
        with patch("spark_console.notify._send_async") as dispatcher:
            sent = self.alert(
                stage="selecting_target",
                error_code="target_search_unavailable",
                error_summary="抖音聊天搜索控件不可用",
                task_id="run-search-control",
                settings=self.settings,
            )

        self.assertTrue(sent)
        body = dispatcher.call_args.args[3]
        self.assertIn("没有完成目标搜索", body)
        self.assertIn("run-search-control", body)
        self.assertNotIn("重新扫码", body)

    def test_other_failures_notify_only_the_task_owner(self):
        with patch("spark_console.notify._send_async") as dispatcher:
            sent = self.alert(
                stage="navigation", error_code="network_unavailable", settings=self.settings
            )

        self.assertTrue(sent)
        _settings, recipients, subject, body = dispatcher.call_args.args
        self.assertEqual(("owner@example.com",), tuple(recipients))
        self.assertIn("network_unavailable", subject)
        self.assertIn("navigation", body)
        self.assertIn("owner", body)
        self.assertIn("My account", body)
        self.assertIn("Target", body)

    def test_repeated_failures_inside_the_cooldown_are_suppressed(self):
        with patch("spark_console.notify._send_async") as dispatcher:
            first = self.alert(error_code="network_unavailable")
            second = self.alert(error_code="network_unavailable")

        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(1, dispatcher.call_count)
        state = json.loads((Path(self.temp.name) / "alert-state.json").read_text("utf-8"))
        self.assertEqual(1, state["owners"]["owner-1"]["suppressed"])

        with patch("spark_console.notify._send_async") as dispatcher:
            third = self.alert(error_code="network_unavailable")
        self.assertFalse(third)
        self.assertEqual(0, dispatcher.call_count)

    def test_unconfigured_settings_never_dispatch(self):
        with patch("spark_console.notify._send_async") as dispatcher:
            sent = self.alert(
                error_code="network_unavailable", settings=MailSettings()
            )

        self.assertFalse(sent)
        dispatcher.assert_not_called()

    def test_owner_without_email_is_not_redirected_to_global_recipients(self):
        for recipient in (None, "", "   "):
            with self.subTest(recipient=recipient), patch("spark_console.notify._send_async") as dispatcher:
                self.assertFalse(self.alert(recipient=recipient, error_code="wrong_conversation_opened"))
                dispatcher.assert_not_called()
        self.assertFalse((Path(self.temp.name) / "alert-state.json").exists())

    def test_missing_owner_context_does_not_send_a_global_alert(self):
        with patch("spark_console.notify._send_async") as dispatcher:
            self.assertFalse(alert_task_failure(error_code="unexpected_error", settings=self.settings))
            self.assertFalse(self.alert(owner_user_id="", error_code="unexpected_error"))
            dispatcher.assert_not_called()

    def test_task_alert_works_without_global_recipients(self):
        with patch("spark_console.notify._send_async") as dispatcher:
            self.assertTrue(self.alert(settings=self.settings))
        self.assertEqual(["owner@example.com"], dispatcher.call_args.args[1])

    def test_cooldown_and_suppressed_counts_are_isolated_by_owner(self):
        with patch("spark_console.notify._send_async") as dispatcher:
            self.assertTrue(self.alert())
            self.assertFalse(self.alert())
            self.assertTrue(self.alert(owner_user_id="owner-2", recipient="other@example.com"))
        self.assertEqual(2, dispatcher.call_count)
        self.assertEqual(["other@example.com"], dispatcher.call_args.args[1])
        self.assertNotIn("已被抑制", dispatcher.call_args.args[3])
        state = json.loads((Path(self.temp.name) / "alert-state.json").read_text("utf-8"))
        self.assertEqual(1, state["owners"]["owner-1"]["suppressed"])
        self.assertEqual(0, state["owners"]["owner-2"]["suppressed"])

    def test_legacy_global_cooldown_does_not_suppress_an_owner(self):
        state_path = Path(self.temp.name) / "alert-state.json"
        state_path.write_text(json.dumps({"last_sent_at": "2099-01-01T00:00:00+00:00", "suppressed": 9}))
        with patch("spark_console.notify._send_async") as dispatcher:
            self.assertTrue(self.alert())
        self.assertNotIn("9 条", dispatcher.call_args.args[3])


if __name__ == "__main__":
    unittest.main()
