"""Chat directories, policies and account-scoped message history."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import math
from pathlib import Path
import sqlite3
from typing import Any

from .group_directory import GroupDirectoryError
from .error_catalog import AccountStatusUnavailableError
from .customer_config import load_robot_settings
from .group_policy import GroupPolicyError
from .private_policy import PrivatePolicyError
from .licensing.protocol import LicenseError


class _HistoryAccount(str):
    """Account string compatible with SQLite, paired with the observed login session."""
    def __new__(cls, value: str, session: str = ""):
        obj = super().__new__(cls, value)
        obj.session = session
        return obj


class ChatApiMixin:
    @staticmethod
    def _conversation_page(items: list[dict], values: dict) -> dict:
        """Page the merged directory by stable identity, including empty groups."""
        def key(item):
            return (-float(item.get("last_timestamp") or 0),
                    str(item.get("type") or ""), str(item.get("conversation_id") or ""))

        items.sort(key=key)
        cursor = values.get("cursor")
        if cursor is not None:
            if (not isinstance(cursor, dict)
                    or not isinstance(cursor.get("timestamp"), (int, float))
                    or not math.isfinite(cursor["timestamp"])
                    or cursor.get("type") not in {"private", "group"}
                    or not isinstance(cursor.get("id"), str) or not cursor["id"]):
                raise ValueError("聊天目录分页位置无效，请刷新后重试。")
            boundary = (-float(cursor["timestamp"]), cursor["type"], cursor["id"])
            items = [item for item in items if key(item) > boundary]
        size = max(1, min(int(values.get("page_size") or 200), 500))
        page, more = items[:size], len(items) > size
        last = page[-1] if more else None
        return {"items": page, "has_more": more, "next_cursor": {
            "timestamp": float(last.get("last_timestamp") or 0),
            "type": last["type"], "id": last["conversation_id"],
        } if last else None}

    @staticmethod
    def _date_timestamp(value: object, *, end: bool = False) -> float | None:
        text = str(value or "").strip()
        if not text:
            return None
        parsed = datetime.fromisoformat(text)
        if end:
            parsed = parsed.replace(hour=23, minute=59, second=59)
        return parsed.astimezone().timestamp()

    def _history_account_id(self) -> str:
        """Return the bot account verified by a fresh runtime probe."""
        try:
            runtime = self._lifecycle.fresh_runtime_snapshot()
        except (AttributeError, OSError, ValueError) as exc:
            raise AccountStatusUnavailableError("微信账号状态暂时不可用，请稍后重试。") from exc
        if runtime is None or getattr(runtime, "account_status_available", True) is False:
            raise AccountStatusUnavailableError("微信账号状态暂时不可用，请稍后重试。")
        if getattr(runtime, "wechat_logged_in", None) is False:
            return ""
        return _HistoryAccount(str(getattr(runtime, "wechat_identity", "") or "").strip(),
                               str(getattr(runtime, "account_session", "") or ""))

    def _authorized_history_account(self, account: str) -> str:
        """Grant history access only to the currently logged-in licensed account."""
        if not account:
            return ""
        status = self._license_client().snapshot(account)
        if status.get("enabled") is False:
            return account
        if status.get("authorized") is True and status.get("account") == account:
            return account
        return ""

    def _history_data_identity(self) -> str:
        return self._authorized_history_account(self._history_account_id())

    def _require_history_account(self, account_id: str) -> None:
        current = self._history_data_identity()
        if (current != account_id or (isinstance(account_id, _HistoryAccount)
                                      and account_id.session != getattr(current, "session", ""))):
            raise ValueError("微信登录或授权状态已变化，请刷新消息中心后重试。")

    def _history_read_result(self, account_id: str, data: object) -> dict[str, object]:
        self._require_history_account(account_id)
        return self._ok(data)

    def _history_contacts(self, user_ids: list[str]) -> dict[str, dict[str, str]]:
        resolver = getattr(getattr(self, "_contacts", None), "contacts", None)
        if not callable(resolver) or not user_ids:
            return {}
        try:
            return resolver(user_ids)
        except (OSError, ValueError, GroupDirectoryError):
            # A failed contact lookup can still use the stored portrait or
            # stable text fallback for the verified history account.
            return {}

    @staticmethod
    def _history_current_group_ids(directory: dict[str, Any]) -> set[str] | None:
        """Use only a complete live directory to infer departed history groups."""
        groups = directory.get("items")
        updated_at = directory.get("updated_at")
        if (directory.get("stale") is not False
                or directory.get("truncated") is not False
                or not isinstance(updated_at, str) or not updated_at.strip()
                or not isinstance(groups, list) or not groups
                or type(directory.get("total")) is not int
                or directory["total"] != len(groups)):
            # An empty successful response can be an unpopulated WeChat cache.
            return None
        group_ids = set()
        for group in groups:
            group_id = group.get("group_id") if isinstance(group, dict) else None
            if (not isinstance(group_id, str) or not group_id.endswith("@chatroom")
                    or not group_id.removesuffix("@chatroom").strip()
                    or group_id != group_id.strip()):
                return None
            group_ids.add(group_id)
        return group_ids if len(group_ids) == len(groups) else None

    def get_conversations(self, filters: dict[str, Any] | None = None) -> dict[str, object]:
        try:
            values = filters or {}
            kind = str(values.get("kind") or "all")
            search = str(values.get("search") or "").strip()
            expected_account = str(values.get("account_id") or "").strip()
            start_time = self._date_timestamp(values.get("start"))
            end_time = self._date_timestamp(values.get("end"), end=True)
            runtime_account = self._history_data_identity()
            empty = {
                "messages": 0,
                "conversations": 0,
                "private_messages": 0,
                "group_messages": 0,
                "visible_conversations": 0,
                "directory_groups": 0,
            }
            if not runtime_account:
                return self._ok({
                    "items": [],
                    "summary": empty,
                    "account_id": "",
                    "requires_login": True,
                })
            if expected_account and expected_account != runtime_account:
                return self._ok({
                    "items": [],
                    "summary": empty,
                    "account_id": runtime_account,
                    "account_changed": True,
                })
            directory = {"items": [], "account_id": runtime_account}
            if kind in {"all", "group"}:
                directory = self._groups.list(values.get("refresh_groups") is True)
            directory_account = str(directory.get("account_id") or "").strip()
            if (
                kind in {"all", "group"}
                and directory_account != runtime_account
            ):
                # Directory failures can discard their cache without confirming
                # a logout. Only the live, licensed account may change this gate.
                current_account = self._history_data_identity()
                if current_account == runtime_account:
                    raise AccountStatusUnavailableError("微信账号状态暂时不可用，请稍后重试。")
                return self._ok({
                    "items": [],
                    "summary": empty,
                    "account_id": current_account,
                    "account_changed" if current_account else "requires_login": True,
                })
            account_id = runtime_account
            history = self._history.conversations(
                kind=kind,
                search=search,
                start_time=start_time,
                end_time=end_time,
                account_id=account_id,
                limit=None,
            )
            items = list(history.get("items") or [])
            private_contacts = self._history_contacts(
                [
                    str(item.get("conversation_id") or "")
                    for item in items
                    if isinstance(item, dict) and item.get("type") == "private"
                ]
            )
            for item in items:
                if not isinstance(item, dict) or item.get("type") != "private":
                    continue
                contact = private_contacts.get(
                    str(item.get("conversation_id") or ""), {}
                )
                item["avatar"] = str(
                    contact.get("avatar") or item.get("avatar") or ""
                )
            if kind in {"all", "group"}:
                current_group_ids = self._history_current_group_ids(directory)
                known = {
                    str(item.get("conversation_id") or ""): item
                    for item in items
                    if isinstance(item, dict)
                }
                keyword = search.casefold()
                for group in directory.get("items") or []:
                    if not isinstance(group, dict):
                        continue
                    group_id = str(group.get("group_id") or "").strip()
                    group_name = str(group.get("name") or "").strip()
                    if not group_id:
                        continue
                    if group_id in known:
                        # Message-content matches still need the group's profile,
                        # even when its name and ID do not match the search.
                        known[group_id]["display_name"] = group_name or known[group_id].get("display_name")
                        # History rows carry the sender's portrait. A group may
                        # only use the portrait returned for that group.
                        known[group_id]["avatar"] = str(group.get("avatar") or known[group_id].get("avatar") or "")
                        known[group_id]["member_count"] = group.get("member_count")
                        continue
                    if (keyword
                            and keyword not in group_id.casefold()
                            and keyword not in group_name.casefold()):
                        continue
                    if start_time is not None or end_time is not None:
                        continue
                    item = {
                        "conversation_id": group_id,
                        "type": "group",
                        "display_name": group_name or f"微信群 · {group_id.removesuffix('@chatroom')[-8:]}",
                        "message_count": 0,
                        "last_timestamp": 0,
                        "avatar": str(group.get("avatar") or ""),
                        "member_count": group.get("member_count"),
                    }
                    items.append(item)
                    known[group_id] = item
                for item in items:
                    if isinstance(item, dict) and item.get("type") == "group":
                        item["group_membership"] = (
                            "unknown" if current_group_ids is None else
                            "joined" if item.get("conversation_id") in current_group_ids else "left"
                        )
                items.sort(
                    key=lambda item: (
                        -float(item.get("last_timestamp") or 0),
                        str(item.get("display_name") or "").casefold(),
                    )
                )
            summary = dict(history.get("summary") or {})
            summary["visible_conversations"] = len(items)
            summary["directory_groups"] = len(directory.get("items") or [])
            return self._history_read_result(account_id, {
                **self._conversation_page(items, values),
                "summary": summary,
                "account_id": account_id,
                "sync_pending": getattr(self._history, "sync_pending", False) is True,
            })
        except (OSError, ValueError, sqlite3.Error) as exc:
            return self._failed(exc)

    def get_groups(self, refresh: bool = False) -> dict[str, object]:
        if refresh:
            getattr(self, "_history_group_members", {}).clear()
        try:
            return self._ok(self._groups.list(bool(refresh)))
        except GroupDirectoryError as exc:
            return self._failed(exc)

    def get_group_members(self, group_id: str) -> dict[str, object]:
        try:
            return self._ok(self._groups.members(group_id))
        except GroupDirectoryError as exc:
            return {"ok": False, "error": {"title": "成员信息未更新", "message": str(exc)}}

    def get_group_qrcode(self, account_id: str, group_id: str) -> dict[str, object]:
        try:
            return self._ok(self._groups.qrcode(account_id, group_id))
        except LicenseError as exc:
            paused = exc.code == "automation_paused"
            result = self._license_failed(exc, record=not paused)
            if paused:
                result["error"]["retryable"] = False
            return result
        except GroupDirectoryError as exc:
            return {"ok": False, "error": {"title": "群二维码暂不可用", "message": str(exc)}}

    def _payment_statuses(self, account, conversation):
        """Read only the last outcome per channel, never amounts or payment identifiers."""
        path = self._install_root / "data/manager/red-packets.sqlite3"
        empty = {"red_packet_status": "", "transfer_status": ""}
        if not path.is_file():
            return empty
        common = {
            "pending": "等待确认", "expired": "已过期", "unknown": "结果待核实", "skipped": "已跳过",
        }
        channels = (
            ("red_packets", "red_packet_status", "上次红包", {
                **common, "claimed": "已领取", "already": "此前已领",
                "empty": "已领完", "restricted": "非指定领取人", "failed": "领取失败",
            }),
            ("transfers", "transfer_status", "上次转账", {
                **common, "accepted": "已收款", "failed": "收款失败",
            }),
        )
        result = empty.copy()
        try:
            active = self._history_data_identity()
            if account != active or not active:
                return empty
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                for table, key, title, labels in channels:
                    # Tables are created independently on the first receipt of each kind.
                    if not db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                    ).fetchone():
                        continue
                    row = db.execute(
                        f"SELECT state,stamp FROM {table} WHERE account=? AND conversation=? "
                        "ORDER BY rowid DESC LIMIT 1", (account, conversation)
                    ).fetchone()
                    if row and row[0] in labels:
                        when = datetime.fromtimestamp(row[1]).strftime("%m-%d %H:%M")
                        result[key] = f"{title}：{labels[row[0]]} · {when}"
            self._require_history_account(active)
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, LicenseError):
            return empty
        return result

    def _red_packet_status(self, account, conversation):
        return self._payment_statuses(account, conversation)["red_packet_status"]

    def _check_payment_account(self, account, values, revision, *, contact=None):
        if not isinstance(values, dict) or not (
            values.get("auto_red_packet") is True or values.get("auto_transfer") is True
        ):
            return
        if not revision or not account:
            raise ValueError("请先重新读取当前会话的规则。")
        active = self._history_data_identity()
        if not active or active != account:
            raise ValueError("微信账号已变化，请刷新后重试。")
        if contact is not None and values.get("auto_transfer") is True:
            # Some official accounts have verify_flag but no gh_ prefix.
            if not isinstance(contact, str) or not contact or contact.strip() != contact:
                raise PrivatePolicyError("请重新选择联系人。")
            item = self._history_contacts([contact]).get(contact)
            if not item or item.get("user_id") != contact or item.get("contact_type") != "微信好友":
                raise PrivatePolicyError("请先确认当前联系人是微信好友，再开启转账自动收款。")
            self._require_history_account(active)

    def get_group_policy(
        self, account_id: str, group_id: str, features_only: bool = False,
    ) -> dict[str, object]:
        try:
            service = self._group_policy_service()
            data = (service.feature_permissions(account_id, group_id) if features_only is True
                    else service.overview(account_id, group_id))
            data = {**data, **self._payment_statuses(account_id, group_id)}
            return self._ok(data)
        except (OSError, ValueError, sqlite3.Error, GroupPolicyError) as exc:
            return self._failed(exc, "15001")

    def save_group_policy(
        self,
        account_id: str,
        group_id: str,
        values: dict[str, Any],
        revision: str = "",
    ) -> dict[str, object]:
        try:
            self._check_payment_account(account_id, values, revision)
            saved = self._group_policy_service().save(
                account_id,
                group_id,
                values,
                expected_revision=revision or None,
            )
            return self._ok(saved, message=str(saved.get("message") or "群聊策略已保存。"))
        except (OSError, ValueError, sqlite3.Error, GroupPolicyError) as exc:
            return self._failed(exc, "15001")

    def preview_group_policy(
        self,
        account_id: str,
        group_id: str,
        values: dict[str, Any],
        revision: str = "",
    ) -> dict[str, object]:
        try:
            return self._ok(
                self._group_policy_service().preview(
                    account_id,
                    group_id,
                    values,
                    expected_revision=revision or None,
                )
            )
        except (OSError, ValueError, sqlite3.Error, GroupPolicyError) as exc:
            return self._failed(exc, "15001")

    def get_contacts(self, refresh: bool = False) -> dict[str, object]:
        return self._ok(self._contacts.list(bool(refresh)))

    def get_contact_detail(self, contact_id: str) -> dict[str, object]:
        try:
            return self._ok(self._contacts.profile(contact_id))
        except GroupDirectoryError as exc:
            return {
                "ok": False,
                "error": {"title": "联系人详情未更新", "message": str(exc)},
            }

    def get_contact_network_profile(
        self, account_id: str, contact_id: str
    ) -> dict[str, object]:
        try:
            return self._ok(self._contacts.network_profile(account_id, contact_id))
        except GroupDirectoryError as exc:
            return {
                "ok": False,
                "error": {"title": "好友资料查询失败", "message": str(exc)},
            }

    def get_private_policy(
        self, account_id: str, contact_id: str
    ) -> dict[str, object]:
        try:
            data = self._private_policies.overview(account_id, contact_id)
            return self._ok({**data, **self._payment_statuses(account_id, contact_id)})
        except (OSError, ValueError, PrivatePolicyError) as exc:
            return self._failed(exc, "15002")

    def save_private_policy(
        self,
        account_id: str,
        contact_id: str,
        values: dict[str, Any],
        revision: str = "",
    ) -> dict[str, object]:
        try:
            self._check_payment_account(account_id, values, revision, contact=contact_id)
            saved = self._private_policies.save(
                account_id,
                contact_id,
                values,
                expected_revision=revision or None,
            )
            return self._ok(
                saved,
                message=str(saved.get("message") or "联系人可用功能已保存。"),
            )
        except (OSError, ValueError, PrivatePolicyError) as exc:
            return self._failed(exc, "15002")

    def get_messages(
        self,
        conversation_id: str,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, object]:
        try:
            values = filters or {}
            account_id = self._history_data_identity()
            expected_account = str(values.get("account_id") or "").strip()
            paged = values.get("paged") is True
            if not account_id:
                if paged:
                    return self._ok({
                        "items": [],
                        "has_more": False,
                        "account_id": "",
                        "requires_login": True,
                    })
                return self._ok([])
            if expected_account and expected_account != account_id:
                if paged:
                    return self._ok({
                        "items": [],
                        "has_more": False,
                        "account_id": account_id,
                        "account_changed": True,
                    })
                return self._ok([])
            page_size = 20
            before_timestamp: float | None = None
            before_id: int | None = None
            if paged:
                page_size = max(1, min(int(values.get("page_size") or 20), 20))
                before = values.get("before")
                if isinstance(before, dict) and before.get("timestamp") is not None:
                    before_timestamp = float(before["timestamp"])
                    if before.get("id") is not None:
                        before_id = int(before["id"])
            query = {
                "account_id": account_id,
                "search": str(values.get("search") or "").strip(),
                "start_time": self._date_timestamp(values.get("start")),
                "end_time": self._date_timestamp(values.get("end"), end=True),
            }
            if paged:
                query.update(
                    before=before_timestamp,
                    before_id=before_id,
                    limit=page_size + 1,
                )
            messages = list(
                self._history.messages(
                    conversation_id,
                    **query,
                )
            )
            has_more = paged and len(messages) > page_size
            if has_more:
                messages = messages[-page_size:]
            if conversation_id.endswith("@chatroom"):
                member_cache = getattr(self, "_history_group_members", None)
                if not isinstance(member_cache, dict):
                    member_cache = {}
                    self._history_group_members = member_cache
                cache_key = (account_id, conversation_id)
                # Never reuse member details from a previously logged-in account.
                for old_key in tuple(member_cache):
                    if old_key[0] != account_id:
                        member_cache.pop(old_key, None)
                members = member_cache.get(cache_key)
                if members is None:
                    members = {}
                    try:
                        directory = self._groups.members(conversation_id)
                        trusted = bool(account_id) and directory.get("account_id") == account_id and not directory.get("stale")
                        for item in (directory.get("items") or []) if trusted else []:
                            if not isinstance(item, dict):
                                continue
                            user_id = str(item.get("user_id") or "").strip()
                            if user_id:
                                members[user_id] = {
                                    "wechat_id": str(item.get("wechat_id") or item.get("alias") or "").strip(),
                                    "wechat_name": str(item.get("name") or "").strip(),
                                    "group_nickname": str(item.get("group_nickname") or "").strip(),
                                    "avatar": str(item.get("avatar") or "").strip(),
                                }
                        if trusted:
                            member_cache[cache_key] = members
                    except (OSError, ValueError, GroupDirectoryError):
                        pass
                for message in messages:
                    if message.get("role") == "assistant":
                        continue
                    profile = members.get(str(message.get("sender_id") or ""), {})
                    for key in ("wechat_name", "group_nickname", "avatar"):
                        if not message.get(key) and profile.get(key):
                            message[key] = profile[key]
                    message["wechat_id"] = str(
                        message.get("wechat_id")
                        or profile.get("wechat_id")
                        or message.get("sender_id")
                        or ""
                    )
            elif any(
                message.get("role") != "assistant"
                and (
                    not message.get("avatar")
                    or not message.get("wechat_name")
                    or not message.get("wechat_id")
                )
                for message in messages
            ):
                contact = self._history_contacts([conversation_id]).get(
                    conversation_id, {}
                )
                avatar = str(contact.get("avatar") or "")
                wechat_name = str(contact.get("name") or "")
                for message in messages:
                    if message.get("role") == "assistant":
                        continue
                    if not message.get("avatar"):
                        message["avatar"] = avatar
                    if not message.get("wechat_name"):
                        message["wechat_name"] = wechat_name
                    if not message.get("wechat_id"):
                        message["wechat_id"] = str(
                            contact.get("alias") or message.get("sender_id") or ""
                        )
            replies = [message for message in messages if message.get("role") == "assistant"]
            if replies:
                robot = self._contacts.self_profile() if hasattr(getattr(self, "_contacts", None), "self_profile") else {}
                name = load_robot_settings(self._install_root).profile.display_name
                for message in replies:
                    message["avatar"] = str(robot.get("avatar") or "")
                    message["sender_id"] = account_id
                    message["sender_name"] = name
            if paged:
                return self._history_read_result(account_id, {
                    "items": messages,
                    "has_more": has_more,
                    "account_id": account_id,
                })
            return self._history_read_result(account_id, messages)
        except (OSError, ValueError, sqlite3.Error) as exc:
            return self._failed(exc)

    def get_message_image(
        self,
        conversation_id: str,
        message_id: int | str,
        image_index: int = 0,
        expected_account_id: str = "",
    ) -> dict[str, object]:
        try:
            account_id = self._history_data_identity()
            if not account_id or not expected_account_id or expected_account_id != account_id:
                raise ValueError("微信账号已变化，请刷新消息中心后重试。")
            source_id = self._history.image_source_id(
                conversation_id, message_id, image_index, account_id=account_id,
            )
            image = self._groups.message_image(
                account_id,
                conversation_id,
                source_id,
                image_index,
            )
            return self._history_read_result(account_id, {
                "account_id": account_id,
                "src": image["image_data_url"],
                "quality": image["quality"],
            })
        except (OSError, ValueError, sqlite3.Error) as exc:
            return {"ok": False, "error": {
                "title": "原图暂不可用",
                "message": "图片记录读取失败，已显示缩略图。" if isinstance(exc, sqlite3.Error) else str(exc),
            }}

    def pick_chat_attachment(
        self, kind: str = "image", expected_account_id: str = ""
    ) -> dict[str, object]:
        try:
            account_id = self._history_data_identity()
            if not account_id:
                return self._ok({"cancelled": True, "requires_login": True})
            if expected_account_id and expected_account_id != account_id:
                return self._ok({"cancelled": True, "account_changed": True})
            if self._window is None:
                raise ValueError("文件选择窗口尚未就绪。")
            normalized_kind = "file" if str(kind or "").strip().lower() == "file" else "image"
            import webview

            dialog_type = getattr(webview, "OPEN_DIALOG", None)
            if dialog_type is None:
                dialog_type = webview.FileDialog.OPEN
            file_types = (
                ("图片文件 (*.png;*.jpg;*.jpeg;*.gif;*.webp;*.bmp)",)
                if normalized_kind == "image"
                else ("所有文件 (*.*)",)
            )
            result = self._window.create_file_dialog(
                dialog_type,
                allow_multiple=False,
                file_types=file_types,
            )
            if not result:
                return self._ok({"cancelled": True})
            selected = result[0] if isinstance(result, (list, tuple)) else result
            path = Path(str(selected)).expanduser().resolve()
            if not path.is_file():
                raise ValueError("所选文件不存在或无法读取。")
            if hasattr(self, "_social_files"):
                self._social_remember_file(account_id, path)
            return self._ok({
                "cancelled": False,
                "kind": normalized_kind,
                "path": str(path),
                "name": path.name,
                "size": path.stat().st_size,
            })
        except (OSError, ValueError) as exc:
            return self._failed(exc)

    def send_chat_message(
        self,
        conversation_id: str,
        payload: dict[str, Any] | None = None,
        expected_account_id: str = "",
    ) -> dict[str, object]:
        try:
            account_id = self._history_data_identity()
            if not account_id:
                return self._ok({"sent": False, "requires_login": True})
            if expected_account_id and expected_account_id != account_id:
                return self._ok({"sent": False, "account_changed": True})
            target_id = str(conversation_id or "").strip()
            if not target_id:
                raise ValueError("请先选择一个群聊或联系人。")
            values = payload if isinstance(payload, dict) else {}
            kind = str(values.get("kind") or "text").strip().lower()
            if kind not in {"text", "image", "file"}:
                raise ValueError("不支持的发送类型。")
            sender_name = load_robot_settings(self._install_root).profile.display_name
            request_payload: dict[str, object] = {
                "kind": kind,
                "sender_name": sender_name,
            }
            if kind == "text":
                text = str(values.get("text") or "").strip()
                if not text:
                    raise ValueError("请输入要发送的消息内容。")
                if len(text) > 4000:
                    raise ValueError("单条消息请控制在 4000 字以内。")
                request_payload["text"] = text
                at_list = values.get("at_list")
                if isinstance(at_list, list):
                    mentions = [str(item).strip() for item in at_list if str(item).strip()]
                    if mentions:
                        request_payload["at_list"] = mentions[:50]
            else:
                file_path = str(values.get("file_path") or "").strip()
                if not file_path:
                    raise ValueError("请选择要发送的文件。")
                request_payload["file_path"] = file_path
            result = self._groups.send_message(account_id, target_id, request_payload)
            try:
                self._history.sync()
            except (OSError, sqlite3.Error):
                pass
            return self._ok(result)
        except LicenseError as exc:
            paused = exc.code == "automation_paused"
            result = self._license_failed(exc, record=not paused)
            if paused:
                result["error"]["retryable"] = False
            return result
        except GroupDirectoryError as exc:
            return {"ok": False, "error": {"title": "消息发送失败", "message": str(exc)}}
        except (OSError, ValueError, sqlite3.Error) as exc:
            return self._failed(exc)

    def delete_conversation(
        self, conversation_id: str, expected_account_id: str = ""
    ) -> dict[str, object]:
        try:
            account_id = self._history_data_identity()
            if not account_id:
                return self._ok({"deleted": 0, "requires_login": True})
            if expected_account_id and expected_account_id != account_id:
                return self._ok({"deleted": 0, "account_changed": True})
            count = self._history.delete_conversation(
                conversation_id,
                account_id=account_id,
                validate_access=lambda: self._require_history_account(account_id),
            )
            return self._ok({"deleted": count})
        except (OSError, ValueError, sqlite3.Error) as exc:
            return self._failed(exc)

    def delete_history_before(
        self, value: str, expected_account_id: str = ""
    ) -> dict[str, object]:
        try:
            account_id = self._history_data_identity()
            if not account_id:
                return self._ok({"deleted": 0, "requires_login": True})
            if expected_account_id and expected_account_id != account_id:
                return self._ok({"deleted": 0, "account_changed": True})
            timestamp = self._date_timestamp(value)
            if timestamp is None:
                raise ValueError("请选择清理日期。")
            count = self._history.delete_before(
                timestamp,
                account_id=account_id,
                validate_access=lambda: self._require_history_account(account_id),
            )
            return self._ok({"deleted": count})
        except (OSError, ValueError, sqlite3.Error) as exc:
            return self._failed(exc)

    def export_history(
        self, format: str = "csv", expected_account_id: str = ""
    ) -> dict[str, object]:
        try:
            account_id = self._history_data_identity()
            if not account_id:
                return self._ok({"cancelled": True, "requires_login": True})
            if expected_account_id and expected_account_id != account_id:
                return self._ok({"cancelled": True, "account_changed": True})
            if self._window is None:
                raise ValueError("导出窗口尚未就绪。")
            import webview

            dialog_type = getattr(webview, "SAVE_DIALOG", None)
            if dialog_type is None:
                dialog_type = webview.FileDialog.SAVE
            suffix = "json" if format.casefold() == "json" else "csv"
            result = self._window.create_file_dialog(
                dialog_type,
                save_filename=f"聊天记录.{suffix}",
                file_types=(
                    "JSON 文件 (*.json)" if suffix == "json" else "CSV 文件 (*.csv)",
                ),
            )
            if not result:
                return self._ok({"cancelled": True})
            try:
                self._require_history_account(account_id)
            except ValueError:
                return self._ok({"cancelled": True, "account_changed": True})
            selected = result[0] if isinstance(result, (list, tuple)) else result
            target = self._history.export(
                selected,
                format=suffix,
                account_id=account_id,
                validate_access=lambda: self._require_history_account(account_id),
            )
            return self._ok({"path": str(target)})
        except (OSError, ValueError, sqlite3.Error) as exc:
            return self._failed(exc)
