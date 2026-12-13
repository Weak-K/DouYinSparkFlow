import unittest
from unittest.mock import AsyncMock, call, patch

from core.web_chat import (
    CHAT_EDITOR_SELECTORS,
    CHAT_EDITOR_SELECTOR,
    CONVERSATION_HEADER_SELECTOR,
    CONVERSATION_HYDRATION_MIN_TIMEOUT_MS,
    CONVERSATION_HYDRATION_TIMEOUT_MS,
    CONVERSATION_ITEM_SELECTOR,
    CONVERSATION_LIST_SELECTOR,
    PROFILE_CHAT_HEADER_SELECTOR,
    PROFILE_MESSAGE_BUTTON_SELECTOR,
    PROFILE_URL_PREFIX,
    SEARCH_RESULT_SELECTOR,
    SEARCH_RESULT_TITLE_SELECTOR,
    AmbiguousTargetError,
    LoginExpiredError,
    TargetNotFoundError,
    TargetSearchUnavailableError,
    UserInfoCollector,
    collect_web_chat_conversation_names,
    list_visible_web_chat_targets,
    locate_chat_editor,
    matches_opened_conversation,
    normalize_target_name,
    open_profile_direct_chat,
    opened_conversation_title,
    select_web_chat_target,
    wait_for_opened_conversation,
    _scroll_conversation_list,
    _wait_for_conversation_rows,
)


class WebChatEditorSelectorTests(unittest.IsolatedAsyncioTestCase):
    def test_editor_kit_is_preferred_and_legacy_container_remains_fallback(self):
        self.assertEqual(
            (
                '.messageEditorimChatEditorContainer [contenteditable="true"]',
                '.editor-kit-container[contenteditable="true"]',
                '[data-e2e="msg-input"] .public-DraftEditor-content',
                '.DraftEditor-root [contenteditable="true"]',
                ".messageEditorimChatEditorContainer",
            ),
            CHAT_EDITOR_SELECTORS,
        )
        self.assertEqual(", ".join(CHAT_EDITOR_SELECTORS), CHAT_EDITOR_SELECTOR)

    async def test_locate_chat_editor_prefers_inner_editable_over_outer_container(self):
        class Locator:
            def __init__(self, present):
                self.present = present
                self.first = object()
                self.count_calls = 0

            async def count(self):
                self.count_calls += 1
                return int(self.present)

        locators = {
            selector: Locator(selector in (CHAT_EDITOR_SELECTORS[0], CHAT_EDITOR_SELECTORS[-1]))
            for selector in CHAT_EDITOR_SELECTORS
        }

        class Page:
            def locator(self, selector):
                return locators[selector]

        editor = await locate_chat_editor(Page())

        self.assertIs(locators[CHAT_EDITOR_SELECTORS[0]].first, editor)
        self.assertEqual(1, locators[CHAT_EDITOR_SELECTORS[0]].count_calls)
        self.assertEqual(0, locators[CHAT_EDITOR_SELECTORS[-1]].count_calls)

    async def test_locate_chat_editor_falls_back_to_outer_container(self):
        class Locator:
            def __init__(self, present):
                self.present = present
                self.first = object()

            async def count(self):
                return int(self.present)

        locators = {
            selector: Locator(selector == CHAT_EDITOR_SELECTORS[-1])
            for selector in CHAT_EDITOR_SELECTORS
        }

        class Page:
            def locator(self, selector):
                return locators[selector]

        editor = await locate_chat_editor(Page())

        self.assertIs(locators[CHAT_EDITOR_SELECTORS[-1]].first, editor)

    async def test_locate_chat_editor_supports_minimal_combined_selector_page(self):
        fallback = type("Locator", (), {"first": object()})()

        class Page:
            def locator(self, selector):
                if selector == CHAT_EDITOR_SELECTOR:
                    return fallback
                return object()

        editor = await locate_chat_editor(Page())

        self.assertIs(fallback.first, editor)


class FakeTitle:
    def __init__(self, text):
        self.text = text

    async def inner_text(self):
        return self.text


class FakeConversation:
    def __init__(self, title, visible=True):
        self.title = title
        self.visible = visible
        self.clicked = False

    def locator(self, selector):
        return FakeTitle(self.title)

    async def click(self):
        self.clicked = True

    async def is_visible(self):
        return self.visible


class FakeConversationList:
    def __init__(self, items):
        self.items = items

    async def all(self):
        return self.items

    async def count(self):
        return len(self.items)

    async def click(self):
        assert len(self.items) == 1
        await self.items[0].click()

    def filter(self, *, has=None, has_text=None):
        if has_text is not None:
            return has_text
        return FakeConversationList([
            item for item in self.items if item.visible and has.fullmatch(item.title)
        ])


class FakeWebChatPage:
    def __init__(self, titles, visible=None):
        visible = visible or [True] * len(titles)
        self.items = [
            FakeConversation(title, is_visible)
            for title, is_visible in zip(titles, visible)
        ]
        self.waited_for = None

    async def wait_for_selector(self, selector, *, timeout):
        self.waited_for = (selector, timeout)

    def locator(self, selector):
        if selector.startswith("input"):
            return FakeSearchUnavailable()
        return FakeConversationList(self.items)


class FakeSearchUnavailable:
    async def count(self):
        return 0


class FakeSearchField:
    def __init__(self):
        self.first = self
        self.fills = []

    async def count(self):
        return 1

    async def fill(self, value):
        self.fills.append(value)


class FakeSearchTitle(FakeTitle):
    async def count(self):
        return 1

    async def is_visible(self):
        return True


class FakeSendButton:
    def __init__(self, present=False):
        self.present = present
        self.clicked = False

    async def count(self):
        return int(self.present)

    async def is_visible(self):
        return self.present

    async def click(self):
        self.clicked = True


class FakeSearchItem(FakeConversation):
    def __init__(self, title, visible=True, send_button=False):
        super().__init__(title, visible)
        self.send_button = FakeSendButton(send_button)

    def locator(self, selector):
        if selector == SEARCH_RESULT_TITLE_SELECTOR:
            return FakeSearchTitle(self.title)
        assert selector.startswith("xpath=.//*")
        return self.send_button


class FakeSearchResults:
    def __init__(self, page, pattern=None):
        self.page = page
        self.pattern = pattern

    def _items(self):
        if not self.page.ready():
            return []
        return [item for item in self.page.search_items if item.visible and (
            self.pattern is None or self.pattern.fullmatch(item.title)
        )]

    async def all(self):
        self.page.checks += 1
        return self._items()

    async def count(self):
        return len(self._items())

    def filter(self, *, has=None, has_text=None):
        if has_text is not None:
            return has_text
        return FakeSearchResults(self.page, has)

    def locator(self, selector):
        items = self._items()
        assert len(items) == 1
        return items[0].locator(selector)

    async def click(self):
        items = self._items()
        assert len(items) == 1
        await items[0].click()


class FakeSearchPage:
    def __init__(self, items):
        self.search = FakeSearchField()
        self.search_items = items
        self.checks = 0
        self.ready = lambda: True
        self.recent_requested = False

    async def wait_for_selector(self, _selector, *, timeout):
        return None

    def locator(self, selector):
        if selector.startswith("input"):
            return self.search
        if selector in (SEARCH_RESULT_SELECTOR + ":visible", SEARCH_RESULT_TITLE_SELECTOR):
            return FakeSearchResults(self)
        self.recent_requested = True
        return FakeConversationList([])

    def get_by_text(self, *_args, **_kwargs):
        raise AssertionError("must never search arbitrary page text")


class WebChatSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_hydration_waits_for_late_container_and_conversation_rows(self):
        class Locator:
            def __init__(self, *counts):
                self.count = AsyncMock(side_effect=counts or (0,))

        class Page:
            def __init__(self):
                self.rows = Locator(0, 0, 0, 1)
                self.container = Locator(0, 0, 1)

            def locator(self, selector):
                if selector == CONVERSATION_ITEM_SELECTOR:
                    return self.rows
                if selector == CONVERSATION_LIST_SELECTOR:
                    return self.container
                return Locator()

        page = Page()
        with patch("core.web_chat.asyncio.sleep", new_callable=AsyncMock) as sleep:
            waited = await _wait_for_conversation_rows(
                page, 1000, wait_for_container=True
            )

        self.assertTrue(waited)
        self.assertEqual(4, page.rows.count.await_count)
        self.assertEqual(3, sleep.await_count)

    async def test_hydration_returns_immediately_on_login_page_without_container(self):
        class Locator:
            def __init__(self, count=0):
                self.count = AsyncMock(return_value=count)

        class Page:
            def __init__(self):
                self.login_prompt = Locator(1)

            def locator(self, selector):
                if selector == "text=扫码登录":
                    return self.login_prompt
                return Locator()

        page = Page()
        with patch("core.web_chat.asyncio.sleep", new_callable=AsyncMock) as sleep:
            waited = await _wait_for_conversation_rows(
                page, 45000, wait_for_container=True
            )

        self.assertFalse(waited)
        page.login_prompt.count.assert_awaited_once()
        sleep.assert_not_awaited()

    async def test_conversation_hydration_respects_threshold_and_45_second_cap(self):
        cases = (
            (1000, None),
            (CONVERSATION_HYDRATION_MIN_TIMEOUT_MS, 15000),
            (30000, 30000),
            (45000, 45000),
            (75000, CONVERSATION_HYDRATION_TIMEOUT_MS),
        )
        for timeout, hydration_timeout in cases:
            with self.subTest(timeout=timeout):
                page = FakeWebChatPage([])
                with (
                    patch(
                        "core.web_chat._conversation_rows",
                        new_callable=AsyncMock,
                        return_value=[],
                    ),
                    patch(
                        "core.web_chat._wait_for_visible_search_field",
                        new_callable=AsyncMock,
                        return_value=None,
                    ),
                    patch(
                        "core.web_chat._wait_for_conversation_rows",
                        new_callable=AsyncMock,
                        return_value=False,
                    ) as wait_rows,
                    patch(
                        "core.web_chat.page_requires_login",
                        new_callable=AsyncMock,
                        return_value=False,
                    ),
                ):
                    with self.assertRaises(TargetSearchUnavailableError):
                        await select_web_chat_target(page, "Target", timeout=timeout)

                expected = [call(page, timeout)]
                if hydration_timeout is not None:
                    expected.insert(
                        0,
                        call(page, hydration_timeout, wait_for_container=True),
                    )
                self.assertEqual(expected, wait_rows.await_args_list)

    async def test_user_info_collector_maps_stable_id_to_current_aliases(self):
        class Response:
            url = "https://www.douyin.com/aweme/v1/web/im/user/info/?aid=6383"
            status = 200

            async def json(self):
                return {
                    "data": [
                        {
                            "sec_uid": "stable-user-id",
                            "short_id": "123456",
                            "unique_id": "old-search-id",
                            "nickname": "新的昵称",
                            "remark_name": "我的备注",
                        }
                    ]
                }

        collector = UserInfoCollector()
        await collector.handle_response(Response())

        identity = collector.get("stable-user-id")
        self.assertEqual("stable-user-id", identity.sec_uid)
        self.assertEqual(
            ("我的备注", "新的昵称", "old-search-id", "123456"),
            identity.aliases,
        )

    async def test_selects_renamed_friend_using_current_identity_alias(self):
        page = FakeWebChatPage(["新的昵称", "another friend"])

        selected = await select_web_chat_target(
            page,
            "旧的昵称",
            aliases=("我的备注", "新的昵称", "old-search-id"),
        )

        self.assertEqual("新的昵称", selected)
        self.assertTrue(page.items[0].clicked)
        self.assertFalse(page.items[1].clicked)

    async def test_lists_visible_unique_conversations_for_task_picker(self):
        page = FakeWebChatPage(
            [" wzlovegsy ", "gsy", "wzlovegsy", "隐藏"],
            visible=[True, True, True, False],
        )

        targets = await list_visible_web_chat_targets(page, timeout=3200)

        self.assertEqual(["wzlovegsy", "gsy"], targets)
        self.assertEqual((".conversationConversationItemwrapper", 3200), page.waited_for)

    async def test_selects_only_the_requested_web_chat_conversation(self):
        page = FakeWebChatPage(["another friend", " ʚ繁花ɞ🌸 "])

        selected = await select_web_chat_target(page, "ʚ繁花ɞ🌸", timeout=3200)

        self.assertEqual("ʚ繁花ɞ🌸", selected)
        self.assertFalse(page.items[0].clicked)
        self.assertTrue(page.items[1].clicked)

    async def test_prefers_complete_search_title(self):
        item = FakeSearchItem("Target")
        page = FakeSearchPage([FakeSearchItem("Target-Other"), item])
        selected = await select_web_chat_target(page, "Target", timeout=1000)
        self.assertEqual("Target", selected)
        self.assertTrue(item.clicked)
        self.assertFalse(page.search_items[0].clicked)
        self.assertTrue(page.recent_requested)

    async def test_search_result_clicks_send_message_button(self):
        item = FakeSearchItem("Target", send_button=True)
        page = FakeSearchPage([item])
        self.assertEqual(
            "Target", await select_web_chat_target(page, "Target", timeout=1000)
        )
        self.assertTrue(item.send_button.clicked)
        self.assertFalse(item.clicked)

    async def test_waits_for_delayed_search_result(self):
        item = FakeSearchItem("Target")
        page = FakeSearchPage([item])
        page.ready = lambda: page.checks >= 3
        selected = await select_web_chat_target(page, "Target", timeout=1000)
        self.assertEqual("Target", selected)
        self.assertGreaterEqual(page.checks, 3)
        self.assertTrue(item.clicked)

    async def test_retries_a_cold_search_panel_that_returns_nothing(self):
        item = FakeSearchItem("Target")
        page = FakeSearchPage([item])
        page.ready = lambda: page.search.fills.count("Target") >= 2
        selected = await select_web_chat_target(page, "Target", timeout=300)
        self.assertEqual("Target", selected)
        self.assertTrue(item.clicked)
        self.assertEqual(["Target", "", "Target"], page.search.fills)

    async def test_search_rejects_duplicate_complete_titles(self):
        page = FakeSearchPage([FakeSearchItem("Target"), FakeSearchItem("Target")])
        with self.assertRaises(AmbiguousTargetError):
            await select_web_chat_target(page, "Target", timeout=1000)
        self.assertFalse(any(item.clicked for item in page.search_items))

    async def test_identifier_search_can_match_a_known_full_nickname(self):
        item = FakeSearchItem("Current name")
        page = FakeSearchPage([item])
        selected = await select_web_chat_target(
            page,
            "Old name",
            aliases=("stable-handle", "Current name"),
            timeout=1000,
        )
        self.assertEqual("Current name", selected)
        self.assertEqual(["stable-handle"], page.search.fills)
        self.assertTrue(item.clicked)

    async def test_ignores_hidden_duplicate_and_clicks_visible_conversation(self):
        page = FakeWebChatPage(
            ["ʚ繁花ɞ🌸", "ʚ繁花ɞ🌸"],
            visible=[False, True],
        )

        selected = await select_web_chat_target(page, "ʚ繁花ɞ🌸")

        self.assertEqual("ʚ繁花ɞ🌸", selected)
        self.assertFalse(page.items[0].clicked)
        self.assertTrue(page.items[1].clicked)

    async def test_search_ignores_hidden_exact_result(self):
        hidden = FakeSearchItem("Target", visible=False)
        visible = FakeSearchItem("Target")
        page = FakeSearchPage([hidden, visible])
        self.assertEqual(
            "Target", await select_web_chat_target(page, "Target", timeout=1000)
        )
        self.assertFalse(hidden.clicked)
        self.assertTrue(visible.clicked)

    async def test_clicks_already_visible_conversation_before_opening_search(self):
        class Page:
            def __init__(self):
                self.item = FakeConversation("wzlovegsy", True)
                self.search_requested = False

            def locator(self, selector):
                if selector.startswith(".conversationConversationItem"):
                    return FakeConversationList([self.item])
                self.search_requested = True
                raise AssertionError("search should not open when the target is already visible")
        page = Page()

        selected = await select_web_chat_target(page, "wzlovegsy")

        self.assertEqual("wzlovegsy", selected)
        self.assertTrue(page.item.clicked)
        self.assertFalse(page.search_requested)

    async def test_ignores_same_name_text_outside_conversation_list(self):
        class Results:
            def __init__(self, item):
                self.items = [item]
                self.first = item

            async def count(self):
                return len(self.items)

            async def all(self):
                return self.items

        class Page(FakeWebChatPage):
            def __init__(self):
                super().__init__(["wzlovegsy"])
                self.decoy = FakeConversation("wzlovegsy")

            def get_by_text(self, _text, exact):
                return Results(self.decoy)

        page = Page()

        selected = await select_web_chat_target(page, "wzlovegsy")

        self.assertEqual("wzlovegsy", selected)
        self.assertTrue(page.items[0].clicked)
        self.assertFalse(page.decoy.clicked)

    async def test_fails_instead_of_sending_to_the_wrong_conversation(self):
        page = FakeWebChatPage(["another friend"])

        from core.web_chat import TargetSearchUnavailableError

        with patch("core.web_chat.SEARCH_CONTROL_APPEAR_TIMEOUT_MS", 1):
            with self.assertRaises(TargetSearchUnavailableError):
                await select_web_chat_target(page, "ʚ繁花ɞ🌸")

        self.assertFalse(page.items[0].clicked)

    async def test_login_page_is_reported_as_expired_login(self):
        class LoginPage(FakeWebChatPage):
            def __init__(self):
                super().__init__([])

            def locator(self, selector):
                if selector.startswith("text="):
                    has_prompt = "扫码登录" in selector
                    return FakeConversationList([FakeTitle("扫码登录")] if has_prompt else [])
                if selector.startswith("input"):
                    return FakeSearchUnavailable()
                return FakeConversationList([])

        page = LoginPage()

        with patch("core.web_chat.SEARCH_CONTROL_APPEAR_TIMEOUT_MS", 1):
            with self.assertRaises(LoginExpiredError):
                await select_web_chat_target(page, "ʚ繁花ɞ🌸")

    async def test_reports_target_missing_only_after_search_control_was_available(self):
        page = FakeSearchPage([])

        with patch("core.web_chat._search_in_panel", return_value=[]):
            with self.assertRaises(TargetNotFoundError):
                await select_web_chat_target(page, "Target", timeout=1000)

        self.assertEqual([""], page.search.fills)


class FakeScrollContainer:
    def __init__(self, conversation_list):
        self.conversation_list = conversation_list

    async def count(self):
        return 1

    @property
    def first(self):
        return self

    async def evaluate(self, _script):
        self.conversation_list.reveal_next_batch()


class FakeLazyConversationList(FakeConversationList):
    """模拟抖音左栏：滚到底才渲染下一屏。"""

    def __init__(self, batches):
        self.batches = [list(batch) for batch in batches]
        self.revealed = 1

    def reveal_next_batch(self):
        if self.revealed < len(self.batches):
            self.revealed += 1

    async def all(self):
        return self.items

    @property
    def items(self):
        return [
            FakeConversation(title)
            for batch in self.batches[: self.revealed]
            for title in batch
        ]


class FakeScrollingPage:
    def __init__(self, batches):
        self.conversations = FakeLazyConversationList(batches)

    async def wait_for_selector(self, _selector, *, timeout):
        return None

    async def wait_for_timeout(self, _milliseconds):
        return None

    def locator(self, selector):
        if selector == CONVERSATION_LIST_SELECTOR:
            return FakeScrollContainer(self.conversations)
        return self.conversations


class WebChatNameNormalizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_profile_chat_title_ignores_spark_status_on_second_line(self):
        class Header:
            def __init__(self, text):
                self.text = text

            async def count(self):
                return int(bool(self.text))

            async def inner_text(self, *, timeout):
                return self.text

        class Page:
            def locator(self, selector):
                if selector == CONVERSATION_HEADER_SELECTOR + ":visible":
                    return Header("")
                if selector == PROFILE_CHAT_HEADER_SELECTOR + ":visible":
                    return Header("小花花\n2 天后消失")
                raise AssertionError(selector)

        self.assertEqual("小花花", await opened_conversation_title(Page()))

    async def test_reads_unique_profile_chat_header_when_fullscreen_header_is_absent(self):
        class Header:
            def __init__(self, titles):
                self.titles = titles

            async def count(self):
                return len(self.titles)

            async def inner_text(self, *, timeout):
                self.timeout = timeout
                return self.titles[0]

        class Page:
            def __init__(self):
                self.profile_header = Header([" 目标 "])
                self.requested = []

            def locator(self, selector):
                self.requested.append(selector)
                if selector == CONVERSATION_HEADER_SELECTOR + ":visible":
                    return Header([])
                if selector == PROFILE_CHAT_HEADER_SELECTOR + ":visible":
                    return self.profile_header
                raise AssertionError(selector)

        page = Page()

        self.assertEqual("目标", await opened_conversation_title(page))
        self.assertEqual(
            [
                CONVERSATION_HEADER_SELECTOR + ":visible",
                PROFILE_CHAT_HEADER_SELECTOR + ":visible",
            ],
            page.requested,
        )
        self.assertEqual(500, page.profile_header.timeout)

    async def test_rejects_multiple_visible_profile_chat_headers(self):
        class Header:
            async def count(self):
                return 2

            async def inner_text(self, **_kwargs):
                raise AssertionError("标题不唯一时不能读取并猜测")

        class Page:
            def locator(self, selector):
                if selector == CONVERSATION_HEADER_SELECTOR + ":visible":
                    return type("EmptyHeader", (), {"count": AsyncMock(return_value=0)})()
                if selector == PROFILE_CHAT_HEADER_SELECTOR + ":visible":
                    return Header()
                raise AssertionError(selector)

        self.assertEqual("", await opened_conversation_title(Page()))

    async def test_waits_for_the_opened_title_to_switch(self):
        class Header:
            def __init__(self):
                self.reads = 0
                self.first = self

            async def count(self):
                return 1

            async def inner_text(self, **_kwargs):
                self.reads += 1
                return "旧会话" if self.reads < 2 else "目标"

        class Page:
            def locator(self, _selector):
                return HeaderLocator

        HeaderLocator = Header()
        opened = await wait_for_opened_conversation(Page(), ("目标",), timeout_ms=500)

        self.assertEqual("目标", opened)

    async def test_only_sends_when_the_opened_conversation_is_the_target(self):
        """发送前的标题校验：打开的必须是目标本人或它的别名，否则一律拒绝。"""

        self.assertTrue(matches_opened_conversation("我是妹妹", ("我是妹妹", "kwkooy")))
        self.assertTrue(matches_opened_conversation("kwkooy", ("我是妹妹", "kwkooy")))
        # 归一化：零宽字符 / 空白差异不算换人
        self.assertTrue(matches_opened_conversation("punk\xa0LeeLii", ("punk LeeLii",)))
        # 打开的是别人 → 必须拒绝（这就是「消息发错人」的兜底）
        self.assertFalse(matches_opened_conversation("鸡蛋面", ("我是妹妹", "kwkooy")))
        # 读不到标题、候选为空 → 安全失败
        self.assertFalse(matches_opened_conversation("", ("我是妹妹",)))
        self.assertFalse(matches_opened_conversation("我是妹妹", ()))

    async def test_matches_a_name_that_differs_only_by_invisible_characters(self):
        page = FakeWebChatPage(["punk\xa0LeeLii", "别人"])

        selected = await select_web_chat_target(page, "punk LeeLii")

        self.assertEqual("punk\xa0LeeLii", selected)
        self.assertTrue(page.items[0].clicked)
        self.assertFalse(page.items[1].clicked)

    async def test_never_matches_a_differently_cased_name(self):
        page = FakeSearchPage([FakeSearchItem("alp")])

        with patch("core.web_chat._search_in_panel", return_value=[]):
            with self.assertRaises(TargetNotFoundError):
                await select_web_chat_target(page, "Alp", timeout=1000)

    async def test_normalization_only_folds_invisible_differences(self):
        self.assertEqual("Alp", normalize_target_name("  Alp\u200b "))
        self.assertEqual("punk LeeLii", normalize_target_name("punk\xa0LeeLii"))
        self.assertNotEqual(
            normalize_target_name("Alp"), normalize_target_name("alp")
        )


class WebChatSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_scrolls_virtual_list_by_viewport_steps(self):
        class Container:
            def __init__(self):
                self.first = self
                self.evaluate = AsyncMock()

            async def count(self):
                return 1

        class Page:
            def __init__(self):
                self.container = Container()
                self.wait_for_timeout = AsyncMock()

            def locator(self, selector):
                self.asserted_selector = selector
                return self.container

        page = Page()
        last_row = AsyncMock()

        self.assertTrue(await _scroll_conversation_list(page, last_row))

        self.assertEqual(CONVERSATION_LIST_SELECTOR, page.asserted_selector)
        script = page.container.evaluate.await_args.args[0]
        self.assertIn(
            "Math.max(Math.floor((element.clientHeight || 0) * 0.75), 250)",
            script,
        )
        self.assertIn("element.scrollTop = nextTop", script)
        self.assertNotIn("element.scrollTop = element.scrollHeight", script)
        last_row.scroll_into_view_if_needed.assert_not_awaited()
        page.wait_for_timeout.assert_awaited_once_with(600)

    async def test_scrolling_reveals_the_whole_conversation_list(self):
        page = FakeScrollingPage([["第一位好友", "Alp"], ["更早的好友"], ["最早的好友"]])

        names = await collect_web_chat_conversation_names(page)

        self.assertEqual(("第一位好友", "Alp", "更早的好友", "最早的好友"), names)

    async def test_selection_can_reach_a_friend_from_a_later_screen(self):
        page = FakeScrollingPage([["最近的好友"], ["沉到下面的 Alp"]])

        discovered = []
        selected = await select_web_chat_target(
            page, "沉到下面的 Alp", scroll=True, discovered=discovered
        )

        self.assertEqual("沉到下面的 Alp", selected)
        self.assertIn("最近的好友", discovered)

    async def test_reports_every_name_it_saw_for_the_snapshot(self):
        page = FakeScrollingPage([["甲", "乙"]])

        discovered = []
        await select_web_chat_target(page, "乙", discovered=discovered)

        self.assertEqual(["甲", "乙"], discovered)


class ProfileDirectChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_invalid_sec_uid_before_navigation(self):
        for sec_uid in ("", "   ", "../target", "target/path", "target?query", "target#hash"):
            with self.subTest(sec_uid=sec_uid):
                page = AsyncMock()
                with self.assertRaisesRegex(ValueError, "^invalid sec_uid$"):
                    await open_profile_direct_chat(page, sec_uid)
                page.goto.assert_not_awaited()

    async def test_waits_for_profile_im_then_clicks_message_and_waits_for_editor(self):
        class Conversations:
            def __init__(self):
                self.count = AsyncMock(side_effect=[0, 1])

        class Button:
            def __init__(self):
                self.first = self
                self.wait_for = AsyncMock()
                self.click = AsyncMock()

        class Page:
            def __init__(self):
                self.goto = AsyncMock()
                self.wait_for_selector = AsyncMock()
                self.conversations = Conversations()
                self.button = Button()

            def locator(self, selector):
                if selector == CONVERSATION_ITEM_SELECTOR:
                    return self.conversations
                if selector == PROFILE_MESSAGE_BUTTON_SELECTOR:
                    return self.button
                raise AssertionError(selector)

        page = Page()
        with patch("core.web_chat.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await open_profile_direct_chat(page, "  stable-user_id.1-2  ")

        page.goto.assert_awaited_once_with(
            f"{PROFILE_URL_PREFIX}stable-user_id.1-2",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        self.assertEqual(2, page.conversations.count.await_count)
        sleep.assert_awaited_once_with(0.2)
        page.button.wait_for.assert_awaited_once_with(
            state="visible", timeout=15000
        )
        page.button.click.assert_awaited_once_with(timeout=15000)
        page.wait_for_selector.assert_awaited_once_with(
            CHAT_EDITOR_SELECTOR, timeout=20000
        )


if __name__ == "__main__":
    unittest.main()
