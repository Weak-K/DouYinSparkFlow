from __future__ import annotations

import json
import re
import unicodedata

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from spark_console.credentials import CredentialError, CredentialPayload
from spark_console.crypto import CookieCipher, EncryptedPayload
from spark_console.models import (
    DouyinAccount,
    DouyinAccountIdentity,
    DouyinContactIdentity,
    DouyinConversation,
    SparkTask,
    utc_now,
)
from spark_console.services import NotFound, ValidationError
from spark_console.services.audits import AuditService


# 抖音把「折叠的群聊 / 互动消息 / 陌生人消息」折成一个聚合入口，点进去是列表而不是
# 一个人；它们既不是好友，也不能用来发火花。标题常带未读数（"互动消息 12"）或括号数字。
_IGNORED_CONVERSATION_PREFIXES = ("折叠的群聊", "互动消息", "陌生人消息")
_AGGREGATE_BADGE = re.compile(r"[\s\u00a0]*[（(]?\d+[)）]?\s*$")
_ZERO_WIDTH = dict.fromkeys(
    map(ord, "\u200b\u200c\u200d\u200e\u200f\u2060\ufeff"), None
)


def is_ignored_conversation_name(name) -> bool:
    """判断左栏标题是否是不能当好友选的聚合入口。"""

    text = _AGGREGATE_BADGE.sub("", str(name or "").strip())
    # 精确匹配，别把昵称恰好以「互动消息」开头的好友一起过滤掉。
    return text in _IGNORED_CONVERSATION_PREFIXES


def normalized_conversation_name(value) -> str:
    """与 core.web_chat.normalize_target_name 同一套折叠规则（NFKC + 去零宽 + 空白折叠）。

    独立实现是为了让 web 端读名单时不必 import 浏览器链路的模块；会话标题里
    `\xa0` 与普通空格并存很常见（例如 `punk\xa0LeeLii`），不折叠就会排错/重复。
    """

    text = unicodedata.normalize("NFKC", str(value or "")).translate(_ZERO_WIDTH)
    return " ".join(text.split())


class AccountService:
    def __init__(self, session: Session, cipher: CookieCipher, audit: AuditService):
        self.session = session
        self.cipher = cipher
        self.audit = audit

    def create(self, owner_id: str, display_name: str, cookies: bytes | str) -> DouyinAccount:
        name = self._validated_display_name(display_name)
        raw = cookies.encode("utf-8") if isinstance(cookies, str) else cookies
        try:
            parsed = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as error:
            raise ValidationError("Cookie 必须是有效的 JSON") from error
        if not isinstance(parsed, list) or not parsed:
            raise ValidationError("Cookie JSON 必须是非空数组")
        sealed = self.cipher.encrypt(raw)
        account = DouyinAccount(
            owner_user_id=owner_id,
            display_name=name,
            encrypted_cookies=sealed.ciphertext,
            cookie_nonce=sealed.nonce,
        )
        self.session.add(account)
        self.session.flush()
        self.audit.write(owner_id, "account.created", "douyin_account", account.id)
        return account

    def create_from_storage_state(
        self,
        owner_id: str,
        display_name: str,
        storage_state: dict,
        douyin_unique_id: str | None = None,
        conversation_names=(),
        contact_identities=(),
    ) -> DouyinAccount:
        name = self._validated_display_name(display_name)
        normalized_unique_id = (
            douyin_unique_id.strip() if douyin_unique_id is not None else None
        )
        if normalized_unique_id == "":
            normalized_unique_id = None
        if normalized_unique_id is not None and len(normalized_unique_id) > 64:
            raise ValidationError("抖音号不能超过 64 个字符")

        envelope = {"version": 2, "storage_state": storage_state}
        try:
            raw = json.dumps(
                envelope, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            CredentialPayload.parse(raw, 2)
        except (CredentialError, TypeError, ValueError, UnicodeEncodeError):
            raise ValidationError("浏览器凭据格式无效") from None
        sealed = self.cipher.encrypt(raw)
        # 同一个抖音号重新扫码时复用已有账号：抖音会踢掉该号此前的登录态，
        # 如果每次都新建账号，用户刚绑好的旧账号和挂在它上面的任务会立刻失效，
        # 还会在列表里留下多个同名账号。按抖音号匹配到旧账号后只换凭据和快照。
        existing = self._owned_by_unique_id(owner_id, normalized_unique_id)
        if existing is not None:
            self._replace_storage_state(existing, sealed)
            self.record_discovery(
                existing.id,
                conversation_names,
                contact_identities,
                conversation_order_is_complete=True,
            )
            self.audit.write(
                owner_id, "account.relogged", "douyin_account", existing.id
            )
            return existing
        account = DouyinAccount(
            owner_user_id=owner_id,
            display_name=name,
            encrypted_cookies=sealed.ciphertext,
            cookie_nonce=sealed.nonce,
            cookie_version=2,
            validation_state="valid",
            last_verified_at=utc_now(),
        )
        self.session.add(account)
        self.session.flush()
        self.session.add(
            DouyinAccountIdentity(
                account_id=account.id, douyin_unique_id=normalized_unique_id
            )
        )
        seen = set()
        # conversation_names 的顺序就是抖音左栏的顺序（按最近消息排），直接当位置存下来。
        # 被忽略的聚合入口不写库，但位置仍按原始序号算，别让后面的好友整体前移。
        for position, display_name in enumerate(conversation_names):
            normalized_name = str(display_name).strip()
            if (
                not normalized_name
                or normalized_name in seen
                or is_ignored_conversation_name(normalized_name)
            ):
                continue
            seen.add(normalized_name)
            self.session.add(
                DouyinConversation(
                    account_id=account.id,
                    display_name=normalized_name[:256],
                    list_position=position,
                )
            )
        for identity in contact_identities:
            sec_uid = str(identity.sec_uid).strip()
            if not sec_uid:
                continue
            self.session.add(
                DouyinContactIdentity(
                    account_id=account.id,
                    sec_uid=sec_uid[:256],
                    short_id=_limited(identity.short_id, 64),
                    unique_id=_limited(identity.unique_id, 128),
                    nickname=_limited(identity.nickname, 256),
                    remark_name=_limited(identity.remark_name, 256),
                )
            )
        self.audit.write(owner_id, "account.created", "douyin_account", account.id)
        return account

    def _owned_by_unique_id(
        self, owner_id: str, unique_id: str | None
    ) -> DouyinAccount | None:
        """按抖音号找该用户名下最早的账号，重新扫码时复用它而不是再建一条。"""

        if unique_id is None:
            return None
        return self.session.scalar(
            select(DouyinAccount)
            .join(
                DouyinAccountIdentity,
                DouyinAccountIdentity.account_id == DouyinAccount.id,
            )
            .where(
                DouyinAccount.owner_user_id == owner_id,
                DouyinAccountIdentity.douyin_unique_id == unique_id,
            )
            .order_by(DouyinAccount.created_at)
            .limit(1)
        )

    def _replace_storage_state(
        self, account: DouyinAccount, sealed: EncryptedPayload
    ) -> None:
        """换上新扫码拿到的凭据，并把登录失效标记恢复为有效。"""

        account.encrypted_cookies = sealed.ciphertext
        account.cookie_nonce = sealed.nonce
        account.cookie_version = 2
        account.validation_state = "valid"
        account.last_verified_at = utc_now()
        self.session.flush()

    def rename_owned(
        self, owner_id: str, account_id: str, display_name: str
    ) -> DouyinAccount:
        account = self.get_owned(owner_id, account_id)
        account.display_name = self._validated_display_name(display_name)
        self.session.flush()
        self.audit.write(owner_id, "account.renamed", "douyin_account", account.id)
        return account

    def get_owned(self, owner_id: str, account_id: str) -> DouyinAccount:
        account = self.session.scalar(
            select(DouyinAccount).where(
                DouyinAccount.id == account_id,
                DouyinAccount.owner_user_id == owner_id,
            )
        )
        if account is None:
            raise NotFound("account not found")
        return account

    def list_owned(self, owner_id: str) -> list[dict[str, str]]:
        accounts = self.session.scalars(
            select(DouyinAccount)
            .where(DouyinAccount.owner_user_id == owner_id)
            .order_by(DouyinAccount.created_at)
        ).all()
        return [
            {"id": item.id, "display_name": item.display_name, "validation_state": item.validation_state}
            for item in accounts
        ]

    def record_discovery(
        self,
        account_id: str,
        conversation_names=(),
        contact_identities=(),
        *,
        conversation_order_is_complete: bool = True,
    ) -> int:
        """把一次真实执行中看到的好友名单并回快照表（只增不删）。

        控制台的任务下拉框完全依赖这张快照，而老实现只在扫码登录那一刻拍一张
        首屏快照，之后永不更新——好友改名、新人加进来都看不见。这里做 upsert：
        新名字补进来，老名字只刷新 discovered_at，绝不删除（删了会连用户已绑定的
        选项一起丢）。

        只有「完整滚完左栏」的快照才带顺序。日常任务没触发保鲜时 executor 只会
        顺带记下首屏十来条 + 搜索结果，那份名单是残缺的，绝不能拿来改写位置，
        否则会把最近会话顺序搅乱；此时只补名字，位置保持原值。
        """

        account = self.session.get(DouyinAccount, account_id)
        if account is None:
            return 0
        now = utc_now()
        written = 0
        known = set(
            self.session.scalars(
                select(DouyinConversation.display_name).where(
                    DouyinConversation.account_id == account_id
                )
            ).all()
        )
        for position, display_name in enumerate(conversation_names):
            normalized_name = str(display_name).strip()[:256]
            if not normalized_name or is_ignored_conversation_name(normalized_name):
                continue
            if normalized_name in known:
                refreshed = {"discovered_at": now}
                if conversation_order_is_complete:
                    refreshed["list_position"] = position
                self.session.execute(
                    update(DouyinConversation)
                    .where(
                        DouyinConversation.account_id == account_id,
                        DouyinConversation.display_name == normalized_name,
                    )
                    .values(**refreshed)
                )
            else:
                known.add(normalized_name)
                self.session.add(
                    DouyinConversation(
                        account_id=account_id,
                        display_name=normalized_name,
                        list_position=(
                            position if conversation_order_is_complete else None
                        ),
                    )
                )
            written += 1

        seen_sec_uids = set()
        for identity in contact_identities:
            sec_uid = str(getattr(identity, "sec_uid", "") or "").strip()[:256]
            if not sec_uid or sec_uid in seen_sec_uids:
                continue
            seen_sec_uids.add(sec_uid)
            row = self.session.get(DouyinContactIdentity, (account_id, sec_uid))
            if row is None:
                self.session.add(
                    DouyinContactIdentity(
                        account_id=account_id,
                        sec_uid=sec_uid,
                        short_id=_limited(getattr(identity, "short_id", None), 64),
                        unique_id=_limited(getattr(identity, "unique_id", None), 128),
                        nickname=_limited(getattr(identity, "nickname", None), 256),
                        remark_name=_limited(
                            getattr(identity, "remark_name", None), 256
                        ),
                    )
                )
            else:
                # 用非空值覆盖，别让一次没带昵称的响应把已知信息抹掉。
                for field, length in (
                    ("short_id", 64),
                    ("unique_id", 128),
                    ("nickname", 256),
                    ("remark_name", 256),
                ):
                    value = _limited(getattr(identity, field, None), length)
                    if value:
                        setattr(row, field, value)
                row.discovered_at = now
            written += 1
        self.session.flush()
        return written

    def identity_aliases(self, account_id: str, sec_uid: str) -> tuple[str, ...]:
        """按 sec_uid 取该账号历史上抓到过的身份别名（备注 / 昵称 / 抖音号 / 短号）。

        这条路径**不依赖页面**：`/aweme/v1/web/im/user/info` 只会为「已经出现在
        会话列表里的会话」返回数据，而目标一旦不在列表里就永远抓不到它的别名 ——
        可恰恰只有这类目标才需要靠别名去搜索。所以选人前先从库里取一份兜底，
        让「绑了 sec_uid 就能抗改名」真正成立。
        """

        if not sec_uid:
            return ()
        row = self.session.get(DouyinContactIdentity, (account_id, sec_uid))
        if row is None:
            return ()
        return tuple(
            dict.fromkeys(
                value
                for value in (
                    row.remark_name,
                    row.nickname,
                    row.unique_id,
                    row.short_id,
                )
                if value
            )
        )

    def decrypt_for_worker(self, account_id: str) -> bytearray:
        account = self.session.get(DouyinAccount, account_id)
        if account is None:
            raise NotFound("account not found")
        return bytearray(self.cipher.decrypt(account.encrypted_cookies, account.cookie_nonce))

    def delete_owned(self, owner_id: str, account_id: str) -> None:
        account = self.get_owned(owner_id, account_id)
        self.session.execute(
            update(SparkTask)
            .where(SparkTask.douyin_account_id == account.id)
            .values(enabled=False, douyin_account_id=None)
        )
        account.encrypted_cookies = b""
        account.cookie_nonce = b""
        self.session.flush()
        self.session.delete(account)
        self.audit.write(owner_id, "account.deleted", "douyin_account", account_id)

    @staticmethod
    def _validated_display_name(display_name: str) -> str:
        name = display_name.strip()
        if not name or len(name) > 64:
            raise ValidationError("账号名称须为 1–64 个字符")
        return name


def _limited(value, length: int) -> str | None:
    text = str(value or "").strip()
    return text[:length] or None
