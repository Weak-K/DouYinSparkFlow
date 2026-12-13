import asyncio
import hashlib
import json
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, patch

from spark_console.credentials import CredentialError, CredentialPayload
from spark_console.executor import DeliveryState, DouyinExecutor


async def _baseline_unavailable(*_args, **_kwargs):
    """执行器用例不依赖真实页面，气泡基线一律读不到。"""

    return None


_PLAYWRIGHT_INVALID_LEGACY_LOCATIONS = {
    "domain_leading_combining_idna": {
        "domain": "\u0301a.com",
        "path": "/",
    },
    "domain_percent": {"domain": "%", "path": "/"},
    "domain_encoded_colon": {"domain": "foo%3Abar", "path": "/"},
    "domain_at": {"domain": "@", "path": "/"},
    "domain_fragment": {"domain": "#", "path": "/"},
    "domain_query": {"domain": "?", "path": "/"},
    "domain_short_numeric": {"domain": "999.999.999", "path": "/"},
    "domain_overflow_ipv4": {"domain": "999.999.999.999", "path": "/"},
    "domain_overflow_ipv4_dot": {"domain": "256.1.1.1.", "path": "/"},
    "url_percent": {"url": "http://%/"},
    "url_encoded_colon": {"url": "http://foo%3Abar/"},
    "url_short_numeric": {"url": "http://999.999.999/"},
    "url_overflow_ipv4": {"url": "http://999.999.999.999/"},
    "url_overflow_ipv4_dot": {"url": "http://256.1.1.1./"},
    "url_leading_combining_idna": {"url": "http://\u0301a.com/"},
}


class CredentialPayloadTests(unittest.TestCase):
    def test_version_one_cookie_array_is_added_after_context_creation(self):
        raw = b'[{"name":"sid","value":"legacy-secret","domain":".douyin.com","path":"/"}]'

        payload = CredentialPayload.parse(raw, 1)

        self.assertEqual(0, len(payload.context_options()))
        serialized = json.dumps(
            payload.cookies_to_add(), ensure_ascii=False, separators=(",", ":")
        ).encode()
        self.assertEqual(
            "ae0bc243fe74434d60a4232494f4b386939fb856e26dddb60938fb3b6475fc5c",
            hashlib.sha256(serialized).hexdigest(),
        )

    def test_version_two_storage_state_becomes_context_option(self):
        raw = b'{"version":2,"storage_state":{"cookies":[{"name":"sid","value":"secret","domain":".douyin.com","path":"/","expires":-1,"httpOnly":true,"secure":true,"sameSite":"Lax"}],"origins":[]}}'

        payload = CredentialPayload.parse(raw, 2)

        serialized = json.dumps(
            payload.context_options()["storage_state"],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        self.assertEqual(
            "c1ebe021888e7fac25261d8b5a6932d2889d41251145a2ebbdec75b37f953de9",
            hashlib.sha256(serialized).hexdigest(),
        )
        self.assertEqual(0, len(payload.cookies_to_add()))

    def test_empty_cookie_arrays_are_rejected_for_both_versions(self):
        fixtures = (
            (b"[]", 1),
            (b'{"version":2,"storage_state":{"cookies":[],"origins":[]}}', 2),
        )
        for raw, version in fixtures:
            with self.subTest(version=version):
                with self.assertRaises(CredentialError):
                    CredentialPayload.parse(raw, version)

    def test_unknown_versions_and_malformed_shapes_are_rejected_without_secret_leak(self):
        fixtures = (
            (b'[{"name":"sid","value":"marker-secret"}]', 3),
            (b'{"version":2,"storage_state":[]}', 2),
            (b'{"version":1,"storage_state":{"cookies":[{"name":"sid","value":"marker-secret"}],"origins":[]}}', 2),
            (b'{"version":2,"storage_state":{"cookies":["marker-secret"],"origins":[]}}', 2),
        )
        secret_marker = "marker-secret"

        for raw, version in fixtures:
            with self.subTest(version=version):
                with self.assertRaises(CredentialError) as caught:
                    CredentialPayload.parse(raw, version)
                self.assertFalse(secret_marker in str(caught.exception))

    def test_version_one_rejects_cookie_shapes_playwright_rejects(self):
        valid = {
            "name": "sid",
            "value": "credential-marker",
            "domain": ".douyin.com",
            "path": "/",
        }
        invalid_cookies = {
            "missing_location": {"name": "sid", "value": "credential-marker"},
            "invalid_domain_percent": {
                "name": "sid",
                "value": "credential-marker",
                "domain": "%",
                "path": "/",
            },
            "invalid_domain_ipv4": {
                "name": "sid",
                "value": "credential-marker",
                "domain": "999.999.999.999",
                "path": "/",
            },
            "invalid_url_percent": {
                "name": "sid",
                "value": "credential-marker",
                "url": "http://%/",
            },
            "invalid_url_ipv4": {
                "name": "sid",
                "value": "credential-marker",
                "url": "http://999.999.999.999/",
            },
            "malformed_url": {
                "name": "sid",
                "value": "credential-marker",
                "url": "http://[",
            },
            "malformed_port": {
                "name": "sid",
                "value": "credential-marker",
                "url": "https://www.douyin.com:not-a-port/",
            },
            "mixed_location": {**valid, "url": "https://www.douyin.com/"},
            "bad_expires_type": {**valid, "expires": "never"},
            "bad_expires_value": {**valid, "expires": -2},
            "bad_http_only": {**valid, "httpOnly": 1},
            "bad_secure": {**valid, "secure": "yes"},
            "bad_same_site": {**valid, "sameSite": "Invalid"},
            "bad_same_site_type": {**valid, "sameSite": ["Lax"]},
            "unknown_field": {**valid, "credential": "unexpected"},
        }

        for case, cookie in invalid_cookies.items():
            with self.subTest(case=case):
                raw = json.dumps([cookie], separators=(",", ":")).encode()
                with self.assertRaises(CredentialError):
                    CredentialPayload.parse(raw, 1)

    def test_version_one_rejects_complete_malformed_host_boundary(self):
        invalid_locations = {
            **_PLAYWRIGHT_INVALID_LEGACY_LOCATIONS,
            "domain_incomplete_escape": {"domain": "bad%host", "path": "/"},
            "domain_encoded_slash": {"domain": "foo%2Fbar", "path": "/"},
            "domain_encoded_control": {"domain": "foo%00bar", "path": "/"},
            "domain_encoded_format_control": {
                "domain": "foo%E2%80%8Dbar",
                "path": "/",
            },
            "domain_raw_whitespace": {"domain": "foo bar", "path": "/"},
            "domain_encoded_whitespace": {"domain": "foo%20bar", "path": "/"},
            "domain_empty_label": {"domain": "foo..bar", "path": "/"},
            "domain_numeric_tld": {"domain": "example.999", "path": "/"},
            "domain_oversize_label": {"domain": f"{'a' * 64}.com", "path": "/"},
            "url_encoded_slash": {"url": "http://foo%2Fbar/"},
            "url_encoded_control": {"url": "http://foo%00bar/"},
            "url_encoded_format_control": {"url": "http://foo%E2%80%8Dbar/"},
            "url_encoded_whitespace": {"url": "http://foo%20bar/"},
            "url_numeric_tld": {"url": "http://example.999/"},
        }

        for case, location in invalid_locations.items():
            with self.subTest(case=case):
                cookie = {"name": "probe", "value": "x", **location}
                raw = json.dumps([cookie], separators=(",", ":")).encode()
                with self.assertRaises(CredentialError):
                    CredentialPayload.parse(raw, 1)

    def test_both_versions_reject_leading_combining_idna_with_fixed_error(self):
        invalid_hosts = {
            "first_label": "\u0301a.com",
            "later_label": "a.\u0301b",
        }
        expected_error_digest = (
            "76ad6d4bd91704539d13dd7575172491eb024803cd6861f7f68f2b52a3fd4441"
        )

        for host_case, host in invalid_hosts.items():
            storage_cookie = {
                "name": "probe",
                "value": "x",
                "domain": host,
                "path": "/",
                "expires": -1,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
            fixtures = {
                "legacy_domain": (
                    json.dumps(
                        [
                            {
                                "name": "probe",
                                "value": "x",
                                "domain": host,
                                "path": "/",
                            }
                        ]
                    ).encode(),
                    1,
                ),
                "legacy_url": (
                    json.dumps(
                        [
                            {
                                "name": "probe",
                                "value": "x",
                                "url": f"http://{host}/",
                            }
                        ]
                    ).encode(),
                    1,
                ),
                "storage_state": (
                    json.dumps(
                        {
                            "version": 2,
                            "storage_state": {
                                "cookies": [storage_cookie],
                                "origins": [],
                            },
                        },
                        separators=(",", ":"),
                    ).encode(),
                    2,
                ),
            }

            for path_case, (raw, version) in fixtures.items():
                with self.subTest(
                    host_case=host_case,
                    path_case=path_case,
                    payload_size=len(raw),
                ):
                    with self.assertRaises(CredentialError) as caught:
                        CredentialPayload.parse(raw, version)
                    error_digest = hashlib.sha256(
                        str(caught.exception).encode()
                    ).hexdigest()
                    self.assertEqual(expected_error_digest, error_digest)

    def test_both_versions_normalize_lone_surrogate_hosts_to_credential_error(self):
        invalid_payloads = (
            (
                json.dumps(
                    [
                        {
                            "name": "probe",
                            "value": "x",
                            "domain": "\ud800",
                            "path": "/",
                        }
                    ]
                ).encode(),
                1,
            ),
            (
                json.dumps(
                    [{"name": "probe", "value": "x", "url": "http://\ud800/"}]
                ).encode(),
                1,
            ),
            (
                json.dumps(
                    {
                        "version": 2,
                        "storage_state": {
                            "cookies": [
                                {
                                    "name": "probe",
                                    "value": "x",
                                    "domain": "\ud800",
                                    "path": "/",
                                    "expires": -1,
                                    "httpOnly": True,
                                    "secure": True,
                                    "sameSite": "Lax",
                                }
                            ],
                            "origins": [],
                        },
                    },
                    separators=(",", ":"),
                ).encode(),
                2,
            ),
        )

        for raw, version in invalid_payloads:
            with self.subTest(version=version, payload_size=len(raw)):
                with self.assertRaises(CredentialError) as caught:
                    CredentialPayload.parse(raw, version)
                error_digest = hashlib.sha256(str(caught.exception).encode()).hexdigest()
                self.assertEqual(
                    "76ad6d4bd91704539d13dd7575172491eb024803cd6861f7f68f2b52a3fd4441",
                    error_digest,
                )

    def test_version_one_preserves_supported_dns_idna_ip_and_localhost_hosts(self):
        valid_locations = {
            "domain_dns": {"domain": ".douyin.com", "path": "/"},
            "domain_localhost": {"domain": "localhost", "path": "/"},
            "domain_ipv4": {"domain": "127.0.0.1", "path": "/"},
            "domain_unicode": {"domain": "例子.测试", "path": "/"},
            "domain_idna": {"domain": "xn--fsqu00a.xn--0zwm56d", "path": "/"},
            "url_dns": {"url": "https://www.douyin.com/path"},
            "url_localhost": {"url": "http://localhost/"},
            "url_ipv4": {"url": "http://127.0.0.1/"},
            "url_unicode": {"url": "https://例子.测试/"},
            "url_ipv6": {"url": "http://[::1]/"},
        }

        for case, location in valid_locations.items():
            with self.subTest(case=case):
                cookie = {"name": "probe", "value": "x", **location}
                raw = json.dumps(
                    [cookie], ensure_ascii=False, separators=(",", ":")
                ).encode()
                payload = CredentialPayload.parse(raw, 1)
                self.assertEqual(1, len(payload.cookies_to_add()))

    def test_version_two_requires_exact_storage_state_shape(self):
        cookie = {
            "name": "sid",
            "value": "credential-marker",
            "domain": ".douyin.com",
            "path": "/",
            "expires": -1,
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        }
        valid_state = {"cookies": [cookie], "origins": []}
        invalid_envelopes = {
            "extra_envelope_key": {
                "version": 2,
                "storage_state": valid_state,
                "credential": "unexpected",
            },
            "extra_state_key": {
                "version": 2,
                "storage_state": {**valid_state, "credential": "unexpected"},
            },
            "indexed_db_is_out_of_scope": {
                "version": 2,
                "storage_state": {**valid_state, "indexedDB": []},
            },
            "invalid_storage_cookie_domain": {
                "version": 2,
                "storage_state": {
                    "cookies": [{**cookie, "domain": "%"}],
                    "origins": [],
                },
            },
            "incomplete_cookie": {
                "version": 2,
                "storage_state": {
                    "cookies": [
                        {key: value for key, value in cookie.items() if key != "expires"}
                    ],
                    "origins": [],
                },
            },
            "extra_cookie_key": {
                "version": 2,
                "storage_state": {
                    "cookies": [{**cookie, "credential": "unexpected"}],
                    "origins": [],
                },
            },
            "extra_origin_key": {
                "version": 2,
                "storage_state": {
                    "cookies": [cookie],
                    "origins": [
                        {
                            "origin": "https://www.douyin.com",
                            "localStorage": [],
                            "credential": "unexpected",
                        }
                    ],
                },
            },
            "extra_local_storage_key": {
                "version": 2,
                "storage_state": {
                    "cookies": [cookie],
                    "origins": [
                        {
                            "origin": "https://www.douyin.com",
                            "localStorage": [
                                {
                                    "name": "token",
                                    "value": "credential-marker",
                                    "credential": "unexpected",
                                }
                            ],
                        }
                    ],
                },
            },
        }

        for case, envelope in invalid_envelopes.items():
            with self.subTest(case=case):
                raw = json.dumps(envelope, separators=(",", ":")).encode()
                with self.assertRaises(CredentialError):
                    CredentialPayload.parse(raw, 2)


class _FakePage:
    async def goto(self, *_args, **_kwargs):
        return None


class _FakeEditor:
    def __init__(self):
        self.pressed = []
        self.typed = []
        self.actions = []

    @property
    def first(self):
        return self

    async def type(self, value):
        self.actions.append(f"type:{value}")
        self.typed.append(value)

    async def click(self):
        self.actions.append("click")

    async def inner_text(self):
        # 默认模拟「输入真的进了编辑器」，与真实 Draft.js 行为一致。
        return "\n".join(self.typed)

    async def press(self, key):
        self.pressed.append(key)


class _FakeHeader:
    """聊天区顶部的会话标题，供发送前校验读取。"""

    def __init__(self, title):
        self.title = title

    @property
    def first(self):
        return self

    async def count(self):
        return 1

    async def inner_text(self, **_kwargs):
        return self.title


class _FakeSendingPage(_FakePage):
    def __init__(self, opened_title="目标"):
        self.editor = _FakeEditor()
        self.header = _FakeHeader(opened_title)

    async def wait_for_selector(self, *_args, **_kwargs):
        return None

    def locator(self, selector):
        if "RightPanelHeadertitle" in selector:
            return self.header
        return self.editor


class _FakeConversationNotOpenedPage(_FakePage):
    async def wait_for_selector(self, *_args, **_kwargs):
        raise TimeoutError("chat editor never appeared")


class _FakeIdentityPage(_FakeSendingPage):
    def __init__(self):
        super().__init__(opened_title="我的备注")
        self.response_callback = None

    def on(self, event, callback):
        if event == "response":
            self.response_callback = callback

    async def goto(self, *_args, **_kwargs):
        class Response:
            url = "https://www.douyin.com/aweme/v1/web/im/user/info/"
            status = 200

            async def json(self):
                return {
                    "data": [
                        {
                            "sec_uid": "stable-user-id",
                            "nickname": "新的昵称",
                            "remark_name": "我的备注",
                        }
                    ]
                }

        self.response_callback(Response())
        await asyncio.sleep(0)


class _FakeContext:
    def __init__(self):
        self.cookies_added = []

    async def add_cookies(self, cookies):
        self.cookies_added.extend(cookies)

    async def new_page(self):
        return _FakePage()

    async def close(self):
        return None


class _FakeBrowser:
    def __init__(self, fail_new_context=False):
        self.context_options = None
        self.context = _FakeContext()
        self.fail_new_context = fail_new_context
        self.close_count = 0

    async def new_context(self, **options):
        self.context_options = options
        if self.fail_new_context:
            raise RuntimeError("context construction failed")
        return self.context

    async def close(self):
        self.close_count += 1


class _FakeChromium:
    def __init__(self, browser):
        self.browser = browser

    async def launch(self, **_options):
        return self.browser


class _FakePlaywrightManager:
    def __init__(self, browser):
        self.playwright = type(
            "FakePlaywright", (), {"chromium": _FakeChromium(browser)}
        )()

    async def __aenter__(self):
        return self.playwright

    async def __aexit__(self, *_args):
        return None


class ExecutorCredentialTests(unittest.IsolatedAsyncioTestCase):
    async def _execute_profile_fallback(
        self, *, target_sec_uid="stable-user-id", fallback_error=None
    ):
        from core.web_chat import TargetNotFoundError

        page = _FakeSendingPage()
        page.on = lambda *_args: None
        browser = _FakeBrowser()
        browser.context.new_page = AsyncMock(return_value=page)
        collector = type("Collector", (), {})()
        collector.capture = lambda *_args: None
        collector.wait_for = AsyncMock(return_value=None)
        async_api = ModuleType("playwright.async_api")
        async_api.async_playwright = lambda: _FakePlaywrightManager(browser)
        playwright = ModuleType("playwright")
        playwright.async_api = async_api
        core_tasks = ModuleType("core.tasks")
        core_tasks.read_message_baseline = _baseline_unavailable
        core_tasks.confirm_message_sent = AsyncMock()
        select_target = AsyncMock(side_effect=TargetNotFoundError("missing"))
        fallback = AsyncMock(side_effect=fallback_error)
        wait_opened = AsyncMock(return_value="目标")
        raw = b'[{"name":"sid","value":"profile-fallback-marker","domain":".douyin.com","path":"/"}]'

        with (
            patch.dict(
                "sys.modules",
                {
                    "playwright": playwright,
                    "playwright.async_api": async_api,
                    "core.tasks": core_tasks,
                },
            ),
            patch("spark_console.executor.UserInfoCollector", return_value=collector),
            patch("spark_console.executor.select_web_chat_target", select_target),
            patch("spark_console.executor.open_profile_direct_chat", fallback),
            patch("spark_console.executor.wait_for_opened_conversation", wait_opened),
        ):
            result = await DouyinExecutor().execute(
                raw, "目标", "消息", target_sec_uid=target_sec_uid
            )
        return result, page, fallback, wait_opened, core_tasks.confirm_message_sent

    async def test_executor_profile_fallback_sends_after_title_check_and_confirmation(self):
        result, page, fallback, wait_opened, confirm = (
            await self._execute_profile_fallback()
        )

        fallback.assert_awaited_once_with(page, "stable-user-id", timeout=60000)
        wait_opened.assert_awaited_once_with(page, ("目标",))
        confirm.assert_awaited_once()
        self.assertEqual(["Enter"], page.editor.pressed)
        self.assertEqual(["click", "type:消息"], page.editor.actions)
        self.assertTrue(result.success)
        self.assertEqual("complete", result.stage)
        self.assertEqual(DeliveryState.CONFIRMED, result.delivery_state)

    async def test_executor_profile_fallback_failure_preserves_target_not_found(self):
        result, page, fallback, wait_opened, confirm = (
            await self._execute_profile_fallback(
                fallback_error=TimeoutError("profile im not ready")
            )
        )

        fallback.assert_awaited_once()
        wait_opened.assert_not_awaited()
        confirm.assert_not_awaited()
        self.assertEqual([], page.editor.pressed)
        self.assertFalse(result.success)
        self.assertEqual("target_not_found", result.error_code)
        self.assertTrue(result.retryable)
        self.assertEqual(DeliveryState.NOT_SENT, result.delivery_state)

    async def test_executor_without_sec_uid_skips_profile_fallback(self):
        result, page, fallback, wait_opened, confirm = (
            await self._execute_profile_fallback(target_sec_uid=None)
        )

        fallback.assert_not_awaited()
        wait_opened.assert_not_awaited()
        confirm.assert_not_awaited()
        self.assertEqual([], page.editor.pressed)
        self.assertFalse(result.success)
        self.assertEqual("target_not_found", result.error_code)
        self.assertTrue(result.retryable)
        self.assertEqual(DeliveryState.NOT_SENT, result.delivery_state)

    async def _execute_until_target_selection(
        self, raw, version, browser=None, selection_error=None
    ):
        from core.web_chat import TargetNotFoundError

        browser = browser or _FakeBrowser()
        selection_error = selection_error or TargetNotFoundError("fixed public mapping")
        async_api = ModuleType("playwright.async_api")
        async_api.async_playwright = lambda: _FakePlaywrightManager(browser)
        playwright = ModuleType("playwright")
        playwright.async_api = async_api
        core_tasks = ModuleType("core.tasks")
        core_tasks.read_message_baseline = _baseline_unavailable

        async def confirm_message_sent(*_args, **_kwargs):
            return None

        core_tasks.confirm_message_sent = confirm_message_sent

        async def target_not_found(*_args, **_kwargs):
            raise selection_error

        with patch.dict(
            "sys.modules",
            {
                "playwright": playwright,
                "playwright.async_api": async_api,
                "core.tasks": core_tasks,
            },
        ), patch("spark_console.executor.select_web_chat_target", target_not_found):
            result = await DouyinExecutor().execute(
                raw, "目标", "消息", credential_version=version
            )
        return browser, result

    async def test_executor_adds_version_one_cookies_after_empty_context(self):
        raw = b'[{"name":"sid","value":"legacy-executor-marker","domain":".douyin.com","path":"/"}]'

        browser, result = await self._execute_until_target_selection(raw, 1)

        self.assertEqual(0, len(browser.context_options))
        self.assertEqual(1, len(browser.context.cookies_added))
        self.assertEqual("target_not_found", result.error_code)
        self.assertIn("昵称/抖音号", result.error_summary)
        self.assertTrue(result.retryable)

    async def test_executor_maps_unavailable_search_control_to_its_own_retryable_error(self):
        from core.web_chat import TargetSearchUnavailableError

        raw = b'[{"name":"sid","value":"search-unavailable-marker","domain":".douyin.com","path":"/"}]'
        _, result = await self._execute_until_target_selection(
            raw, 1, selection_error=TargetSearchUnavailableError("no search control")
        )

        self.assertEqual("target_search_unavailable", result.error_code)
        self.assertIn("搜索控件不可用", result.error_summary)
        self.assertTrue(result.retryable)

    async def test_executor_maps_expired_login_to_cookie_expired_without_retry(self):
        from core.web_chat import LoginExpiredError

        raw = b'[{"name":"sid","value":"login-expired-marker","domain":".douyin.com","path":"/"}]'
        _, result = await self._execute_until_target_selection(
            raw, 1, selection_error=LoginExpiredError("login_required")
        )

        self.assertEqual("cookie_expired", result.error_code)
        self.assertIn("重新扫码", result.error_summary)
        self.assertFalse(result.retryable)

    async def test_executor_creates_version_two_context_without_adding_cookies(self):
        raw = b'{"version":2,"storage_state":{"cookies":[{"name":"sid","value":"storage-executor-marker","domain":".douyin.com","path":"/","expires":-1,"httpOnly":true,"secure":true,"sameSite":"Lax"}],"origins":[]}}'

        browser, result = await self._execute_until_target_selection(raw, 2)

        self.assertTrue("storage_state" in browser.context_options)
        self.assertEqual(0, len(browser.context.cookies_added))
        self.assertEqual("target_not_found", result.error_code)

    async def test_executor_maps_malformed_versioned_payload_to_existing_public_error(self):
        _, result = await self._execute_until_target_selection(
            b'{"version":2,"storage_state":{"cookies":[],"origins":[]}}',
            2,
        )

        self.assertEqual("cookie_invalid", result.error_code)

    async def test_executor_maps_playwright_invalid_location_to_cookie_invalid(self):
        for case, location in _PLAYWRIGHT_INVALID_LEGACY_LOCATIONS.items():
            with self.subTest(case=case):
                cookie = {"name": "probe", "value": "x", **location}
                raw = json.dumps([cookie], separators=(",", ":")).encode()
                browser, result = await self._execute_until_target_selection(raw, 1)
                self.assertEqual("cookie_invalid", result.error_code)
                self.assertIsNone(browser.context_options)

    async def test_executor_closes_browser_when_context_construction_fails(self):
        browser = _FakeBrowser(fail_new_context=True)
        raw = b'[{"name":"sid","value":"cleanup-marker","domain":".douyin.com","path":"/"}]'

        _, result = await self._execute_until_target_selection(raw, 1, browser)

        self.assertEqual("automation_failed", result.error_code)
        self.assertEqual(1, browser.close_count)

    async def test_executor_records_submitted_when_delivery_confirmation_times_out(self):
        page = _FakeSendingPage()
        browser = _FakeBrowser()
        browser.context.new_page = lambda: None

        async def new_page():
            return page

        browser.context.new_page = new_page
        async_api = ModuleType("playwright.async_api")
        async_api.async_playwright = lambda: _FakePlaywrightManager(browser)
        playwright = ModuleType("playwright")
        playwright.async_api = async_api
        core_tasks = ModuleType("core.tasks")
        core_tasks.read_message_baseline = _baseline_unavailable

        async def confirmation_timeout(*_args, **_kwargs):
            raise TimeoutError("message bubble was not observable")

        core_tasks.confirm_message_sent = confirmation_timeout

        async def select_target(*_args, **_kwargs):
            return "目标"

        raw = b'[{"name":"sid","value":"submitted-marker","domain":".douyin.com","path":"/"}]'
        with patch.dict(
            "sys.modules",
            {
                "playwright": playwright,
                "playwright.async_api": async_api,
                "core.tasks": core_tasks,
            },
        ), patch("spark_console.executor.select_web_chat_target", select_target):
            result = await DouyinExecutor().execute(raw, "目标", "消息")

        self.assertEqual(["Enter"], page.editor.pressed)
        self.assertTrue(result.success)
        self.assertEqual("submitted", result.stage)
        self.assertEqual("delivery_confirmation_unavailable", result.error_code)
        self.assertFalse(result.retryable)
        # 已按过 Enter 但没拿到回执：不许当成「没发出去」重来一遍。
        self.assertEqual(DeliveryState.UNCERTAIN, result.delivery_state)
        self.assertFalse(result.safe_to_retry)

    async def test_executor_aborts_before_enter_when_editor_has_no_visible_text(self):
        """空输入或只剩零宽字符时都绝不能按 Enter。"""

        for editor_text in ("", "\u200b", "\u200b\u200c\u200d\u200e\u200f\u2060\ufeff \n"):
            with self.subTest(editor_text=repr(editor_text)):
                class _SilentEditor(_FakeEditor):
                    async def inner_text(self):
                        return editor_text

                page = _FakeSendingPage()
                page.editor = _SilentEditor()
                browser = _FakeBrowser()

                async def new_page():
                    return page

                browser.context.new_page = new_page
                async_api = ModuleType("playwright.async_api")
                async_api.async_playwright = lambda: _FakePlaywrightManager(browser)
                playwright = ModuleType("playwright")
                playwright.async_api = async_api
                core_tasks = ModuleType("core.tasks")
                core_tasks.read_message_baseline = _baseline_unavailable
                core_tasks.confirm_message_sent = lambda *_args, **_kwargs: None

                async def select_target(*_args, **_kwargs):
                    return "目标"

                raw = b'[{"name":"sid","value":"swallowed-marker","domain":".douyin.com","path":"/"}]'
                with patch.dict(
                    "sys.modules",
                    {
                        "playwright": playwright,
                        "playwright.async_api": async_api,
                        "core.tasks": core_tasks,
                    },
                ), patch("spark_console.executor.select_web_chat_target", select_target):
                    result = await DouyinExecutor().execute(raw, "目标", "消息")

                # 没有可见文字进入编辑器，Enter 就绝不能按下。
                self.assertEqual([], page.editor.pressed)
                self.assertFalse(result.success)
                self.assertEqual("message_not_entered", result.error_code)
                self.assertEqual("sending", result.stage)
                self.assertEqual(DeliveryState.NOT_SENT, result.delivery_state)
                self.assertTrue(result.safe_to_retry)
                self.assertTrue(result.retryable)

    async def test_executor_shortens_identity_wait_when_historical_aliases_exist(self):
        for target_aliases, expected_timeout in (((), 15.0), (("历史昵称",), 3.0)):
            with self.subTest(target_aliases=target_aliases):
                page = _FakeSendingPage()
                page.on = lambda *_args: None
                browser = _FakeBrowser()
                browser.context.new_page = AsyncMock(return_value=page)
                collector = type("Collector", (), {})()
                collector.capture = lambda *_args: None
                collector.wait_for = AsyncMock(return_value=None)
                async_api = ModuleType("playwright.async_api")
                async_api.async_playwright = lambda: _FakePlaywrightManager(browser)
                playwright = ModuleType("playwright")
                playwright.async_api = async_api
                core_tasks = ModuleType("core.tasks")
                core_tasks.read_message_baseline = _baseline_unavailable
                core_tasks.confirm_message_sent = AsyncMock()

                with (
                    patch.dict(
                        "sys.modules",
                        {
                            "playwright": playwright,
                            "playwright.async_api": async_api,
                            "core.tasks": core_tasks,
                        },
                    ),
                    patch("spark_console.executor.UserInfoCollector", return_value=collector),
                    patch(
                        "spark_console.executor.select_web_chat_target",
                        new_callable=AsyncMock,
                        return_value="目标",
                    ) as select_target,
                ):
                    result = await DouyinExecutor().execute(
                        b'[{"name":"sid","value":"identity-wait-marker","domain":".douyin.com","path":"/"}]',
                        "目标",
                        "消息",
                        target_sec_uid="stable-user-id",
                        target_aliases=target_aliases,
                    )

                self.assertTrue(result.success)
                collector.wait_for.assert_awaited_once_with(
                    "stable-user-id", timeout=expected_timeout
                )
                self.assertEqual(75000, select_target.await_args.kwargs["timeout"])
                self.assertEqual(target_aliases, select_target.await_args.kwargs["aliases"])

    async def test_executor_treats_error_raised_by_enter_as_uncertain(self):
        """Enter 按下后才报错时，不能当成「没发出去」——重试会造成重复消息。"""

        class _FailingEditor(_FakeEditor):
            async def press(self, key):
                self.pressed.append(key)
                if key == "Enter":
                    raise RuntimeError("page died while pressing enter")

        page = _FakeSendingPage()
        page.editor = _FailingEditor()
        browser = _FakeBrowser()

        async def new_page():
            return page

        browser.context.new_page = new_page
        async_api = ModuleType("playwright.async_api")
        async_api.async_playwright = lambda: _FakePlaywrightManager(browser)
        playwright = ModuleType("playwright")
        playwright.async_api = async_api
        core_tasks = ModuleType("core.tasks")
        core_tasks.read_message_baseline = _baseline_unavailable
        core_tasks.confirm_message_sent = lambda *_args, **_kwargs: None

        async def select_target(*_args, **_kwargs):
            return "目标"

        raw = b'[{"name":"sid","value":"enter-crash-marker","domain":".douyin.com","path":"/"}]'
        with patch.dict(
            "sys.modules",
            {
                "playwright": playwright,
                "playwright.async_api": async_api,
                "core.tasks": core_tasks,
            },
        ), patch("spark_console.executor.select_web_chat_target", select_target):
            result = await DouyinExecutor().execute(raw, "目标", "消息")

        self.assertEqual(["Enter"], page.editor.pressed)
        self.assertFalse(result.success)
        self.assertEqual("automation_failed", result.error_code)
        self.assertFalse(result.retryable)
        self.assertEqual(DeliveryState.UNCERTAIN, result.delivery_state)
        self.assertFalse(result.safe_to_retry)

    async def test_executor_reports_conversation_that_did_not_open(self):
        page = _FakeConversationNotOpenedPage()
        browser = _FakeBrowser()

        async def new_page():
            return page

        browser.context.new_page = new_page
        async_api = ModuleType("playwright.async_api")
        async_api.async_playwright = lambda: _FakePlaywrightManager(browser)
        playwright = ModuleType("playwright")
        playwright.async_api = async_api
        core_tasks = ModuleType("core.tasks")
        core_tasks.read_message_baseline = _baseline_unavailable
        core_tasks.confirm_message_sent = lambda *_args, **_kwargs: None

        async def select_target(*_args, **_kwargs):
            return "目标"

        raw = b'[{"name":"sid","value":"editor-marker","domain":".douyin.com","path":"/"}]'
        with patch.dict(
            "sys.modules",
            {
                "playwright": playwright,
                "playwright.async_api": async_api,
                "core.tasks": core_tasks,
            },
        ), patch("spark_console.executor.select_web_chat_target", select_target):
            result = await DouyinExecutor().execute(raw, "目标", "消息")

        self.assertFalse(result.success)
        self.assertEqual("selecting_target", result.stage)
        self.assertEqual("conversation_not_opened", result.error_code)
        self.assertEqual("选人或打开聊天窗口失败，尚未发送消息", result.error_summary)
        self.assertTrue(result.retryable)

    async def test_executor_refuses_when_a_different_conversation_is_open(self):
        """发送前校验：打开的会话不是目标本人 → 一票否决，一个字都不输入。"""

        page = _FakeSendingPage(opened_title="别人")
        browser = _FakeBrowser()

        async def new_page():
            return page

        browser.context.new_page = new_page
        async_api = ModuleType("playwright.async_api")
        async_api.async_playwright = lambda: _FakePlaywrightManager(browser)
        playwright = ModuleType("playwright")
        playwright.async_api = async_api
        core_tasks = ModuleType("core.tasks")
        core_tasks.read_message_baseline = _baseline_unavailable
        core_tasks.confirm_message_sent = lambda *_args, **_kwargs: None

        async def select_target(*_args, **_kwargs):
            return "目标"

        raw = b'[{"name":"sid","value":"wrong-conversation-marker","domain":".douyin.com","path":"/"}]'
        with patch.dict(
            "sys.modules",
            {
                "playwright": playwright,
                "playwright.async_api": async_api,
                "core.tasks": core_tasks,
            },
        ), patch("spark_console.executor.select_web_chat_target", select_target):
            result = await DouyinExecutor().execute(raw, "目标", "消息")

        self.assertEqual([], page.editor.pressed)
        self.assertEqual([], page.editor.typed)
        self.assertFalse(result.success)
        self.assertEqual("selecting_target", result.stage)
        self.assertEqual("wrong_conversation_opened", result.error_code)
        # 不会发送到错误会话；刷新浏览器后允许重新选人重试。
        self.assertTrue(result.retryable)

    async def test_executor_reports_missing_title_separately_without_typing(self):
        result, page = await self._execute_guard_failure("")
        self.assertEqual("conversation_title_unavailable", result.error_code)
        self.assertEqual("未能读取唯一的会话标题，已中止发送", result.error_summary)
        self.assertTrue(result.retryable)
        self.assertEqual([], page.editor.typed)
        self.assertEqual([], page.editor.pressed)

    async def test_executor_rejects_ambiguous_selection_without_retry_or_typing(self):
        from core.web_chat import AmbiguousTargetError

        result, page = await self._execute_guard_failure(
            "Target", AmbiguousTargetError("ambiguous_search_results")
        )
        self.assertEqual("target_ambiguous", result.error_code)
        self.assertFalse(result.retryable)
        # 技术上确定没发，所以 safe_to_retry 为真；但业务上重试仍是歧义，
        # 所以 retryable 为假。两个字段语义不同，不能互相推导。
        self.assertEqual(DeliveryState.NOT_SENT, result.delivery_state)
        self.assertTrue(result.safe_to_retry)
        self.assertEqual([], page.editor.typed)
        self.assertEqual([], page.editor.pressed)

    async def _execute_guard_failure(self, title, selection_error=None):
        page = _FakeSendingPage(opened_title=title)
        browser = _FakeBrowser()
        browser.context.new_page = AsyncMock(return_value=page)
        api = ModuleType("playwright.async_api")
        api.async_playwright = lambda: _FakePlaywrightManager(browser)
        playwright = ModuleType("playwright")
        playwright.async_api = api
        core_tasks = ModuleType("core.tasks")
        core_tasks.read_message_baseline = _baseline_unavailable
        core_tasks.confirm_message_sent = AsyncMock()
        raw = b'[{"name":"sid","value":"guard-test","domain":".douyin.com","path":"/"}]'
        with patch.dict("sys.modules", {
            "playwright": playwright,
            "playwright.async_api": api,
            "core.tasks": core_tasks,
        }), patch("spark_console.executor.select_web_chat_target", AsyncMock(
            return_value="Target", side_effect=selection_error
        )), patch("spark_console.executor.wait_for_opened_conversation", AsyncMock(return_value=title)):
            result = await DouyinExecutor().execute(raw, "Target", "Message")
        core_tasks.confirm_message_sent.assert_not_awaited()
        self.assertFalse(result.success)
        self.assertEqual(1, browser.close_count)
        return result, page

    async def test_executor_resolves_current_alias_from_stable_identity(self):
        page = _FakeIdentityPage()
        browser = _FakeBrowser()

        async def new_page():
            return page

        browser.context.new_page = new_page
        async_api = ModuleType("playwright.async_api")
        async_api.async_playwright = lambda: _FakePlaywrightManager(browser)
        playwright = ModuleType("playwright")
        playwright.async_api = async_api
        core_tasks = ModuleType("core.tasks")
        core_tasks.read_message_baseline = _baseline_unavailable

        async def confirm_message_sent(*_args, **_kwargs):
            return None

        core_tasks.confirm_message_sent = confirm_message_sent
        observed = {}

        async def select_target(_page, target, **kwargs):
            observed["target"] = target
            observed["aliases"] = kwargs.get("aliases")
            return "我的备注"

        raw = b'[{"name":"sid","value":"identity-marker","domain":".douyin.com","path":"/"}]'
        with patch.dict(
            "sys.modules",
            {
                "playwright": playwright,
                "playwright.async_api": async_api,
                "core.tasks": core_tasks,
            },
        ), patch("spark_console.executor.select_web_chat_target", select_target):
            result = await DouyinExecutor().execute(
                raw,
                "旧的昵称",
                "消息",
                target_sec_uid="stable-user-id",
            )

        self.assertTrue(result.success)
        self.assertEqual("旧的昵称", observed["target"])
        self.assertEqual(("我的备注", "新的昵称"), observed["aliases"])


class PlaywrightLocationCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().slow_callback_duration = 1.0

    async def test_parser_rejects_locations_rejected_by_playwright(self):
        from playwright.async_api import Error, async_playwright

        async with async_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).exists():
                self.skipTest("Playwright Chromium binary is not installed")
            browser = await playwright.chromium.launch(headless=True)
            context = await browser.new_context()
            try:
                for case, location in _PLAYWRIGHT_INVALID_LEGACY_LOCATIONS.items():
                    with self.subTest(case=case):
                        cookie = {"name": "probe", "value": "x", **location}
                        playwright_rejected = False
                        try:
                            await context.add_cookies([cookie])
                        except Error:
                            playwright_rejected = True
                        self.assertTrue(playwright_rejected)
                        raw = json.dumps([cookie], separators=(",", ":")).encode()
                        with self.assertRaises(CredentialError):
                            CredentialPayload.parse(raw, 1)

                invalid_domains = {
                    case: location["domain"]
                    for case, location in _PLAYWRIGHT_INVALID_LEGACY_LOCATIONS.items()
                    if "domain" in location
                }
                for case, domain in invalid_domains.items():
                    with self.subTest(case=f"storage_{case}"):
                        storage_cookie = {
                            "name": "probe",
                            "value": "x",
                            "domain": domain,
                            "path": "/",
                            "expires": -1,
                            "httpOnly": True,
                            "secure": True,
                            "sameSite": "Lax",
                        }
                        playwright_rejected = False
                        created_context = None
                        try:
                            created_context = await browser.new_context(
                                storage_state={
                                    "cookies": [storage_cookie],
                                    "origins": [],
                                }
                            )
                        except Error:
                            playwright_rejected = True
                        finally:
                            if created_context is not None:
                                await created_context.close()
                        self.assertTrue(playwright_rejected)
                        envelope = {
                            "version": 2,
                            "storage_state": {
                                "cookies": [storage_cookie],
                                "origins": [],
                            },
                        }
                        raw = json.dumps(envelope, separators=(",", ":")).encode()
                        with self.assertRaises(CredentialError):
                            CredentialPayload.parse(raw, 2)
            finally:
                await context.close()
                await browser.close()


if __name__ == "__main__":
    unittest.main()
