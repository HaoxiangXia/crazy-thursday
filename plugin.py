"""麦麦疯狂星期四插件入口。

纯后台定时任务：
  - 每周四（可配置）在本地时间随机窗口（默认 10:00–20:00）内为每个目标群
    抽取一个发送时间点并持久化到状态文件，重启/重载不重新抽签；
    若当前时间已超过窗口结束时间，则当天不再触发或重试；
  - 到点后通过 maisaka.proactive.trigger 主动唤醒麦麦，依次经
    planner.before_request 与 replyer.before_request 注入可配置提示词；
  - 采用执行链路绑定判定成功（不卡关键词）：仅当 replyer 实际注入了写作要求
    且 send_service.after_send 在确认窗口内返回 sent=True 时才标记当天完成；
  - 若沉默或发送失败，按间隔重试，受 max_attempts 上限约束。
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import shutil
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, ClassVar, Iterable, Optional

from maibot_sdk import HookHandler, MaiBotPlugin
from maibot_sdk.types import HookMode

from .config import CrazyThursdaySettings


def _plugin_dir() -> str:
    """获取插件目录（__init__ 阶段 ctx 尚未注入，直接用 __file__）。"""
    return os.path.dirname(os.path.abspath(__file__))


class CrazyThursdayPlugin(MaiBotPlugin):
    """麦麦疯狂星期四插件主类。"""

    config_model = CrazyThursdaySettings
    config_reload_subscriptions: ClassVar[Iterable[str]] = ()

    STATE_FILE = "crazy_thursday_state.json"
    # planner / replyer 武装有效窗口（秒）
    _ARM_WINDOW_SEC = 120.0
    # replyer 注入后等待 after_send(sent=True) 的确认窗口（秒）
    _SEND_CONFIRM_WINDOW_SEC = 120.0

    def __init__(self) -> None:
        super().__init__()
        self._scheduler_task: Optional[asyncio.Task[None]] = None
        # stream_id -> (武装时间戳, attempt)
        self._planner_armed: dict[str, tuple[float, int]] = {}
        # stream_id -> replyer 武装过期时间戳
        self._replyer_armed: dict[str, float] = {}
        # stream_id -> after_send 确认过期时间戳
        self._awaiting_send: dict[str, float] = {}
        # group_id -> stream_id 解析缓存
        self._stream_cache: dict[str, str] = {}
        self._state: dict[str, Any] = {}

    # ── 生命周期 ──────────────────────────────────────────────────────

    async def on_load(self) -> None:
        """插件加载：先从持久化目录读取状态，再启动后台调度任务。"""
        self._state = self._load_state()
        self.ctx.logger.info("[crazy_thursday] 插件已加载")
        self._start_scheduler()

    async def on_unload(self) -> None:
        """插件卸载：停止后台调度任务。"""
        self._stop_scheduler()
        self.ctx.logger.info("[crazy_thursday] 插件已卸载")

    async def on_config_update(self, scope: str, config_data: dict, version: str) -> None:
        """配置热重载：重启调度任务以应用新配置。"""
        self.ctx.logger.info(f"[crazy_thursday] 配置更新: scope={scope}, version={version}")
        if scope == "self":
            self._stop_scheduler()
            self._state = self._load_state()
            self._start_scheduler()

    # ── 状态持久化 ────────────────────────────────────────────────────

    def _data_dir(self) -> str:
        """返回插件统一持久化目录。

        优先使用 SDK 2.6.0+ 的 `ctx.paths.data_dir`；拿不到时回落到插件目录。
        `__init__` 阶段 ctx 尚未注入，因此读取私有字段 `_ctx`。
        """
        ctx = getattr(self, "_ctx", None)
        paths = getattr(ctx, "paths", None) if ctx is not None else None
        data_dir = getattr(paths, "data_dir", None) if paths is not None else None
        if data_dir:
            try:
                os.makedirs(str(data_dir), exist_ok=True)
                return str(data_dir)
            except Exception:
                pass
        return _plugin_dir()

    def _persist_path(self, filename: str) -> str:
        """返回数据文件的持久化路径；若旧位置存在同名文件则迁移一次。"""
        target_dir = self._data_dir()
        target = os.path.join(target_dir, filename)
        if target_dir != _plugin_dir() and not os.path.exists(target):
            legacy = os.path.join(_plugin_dir(), filename)
            if os.path.exists(legacy):
                try:
                    shutil.copy2(legacy, target)
                except Exception:
                    pass
        return target

    def _state_path(self) -> str:
        return self._persist_path(self.STATE_FILE)

    def _load_state(self) -> dict[str, Any]:
        """读取持久化状态。__init__ 阶段调用，不使用 ctx.logger。"""
        try:
            with open(self._state_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {}

    def _save_state(self) -> None:
        try:
            with open(self._state_path(), "w", encoding="utf-8") as f:
                json.dump(self._state, f, ensure_ascii=False, indent=2)
        except Exception as exc:
            self.ctx.logger.warning(f"[crazy_thursday] 状态保存失败: {exc}")

    @staticmethod
    def _today_str() -> str:
        return datetime.now().strftime("%Y-%m-%d")

    def _ensure_today_state(self) -> None:
        """跨日重置：日期变化时清空当日记录。"""
        today = self._today_str()
        if self._state.get("date") != today:
            self._state = {
                "date": today,
                "sent": {},
                "scheduled_at": {},
                "attempts": {},
                "last_trigger": {},
            }
            self._save_state()
            return
        changed = False
        for key in ("sent", "scheduled_at", "attempts", "last_trigger"):
            if not isinstance(self._state.get(key), dict):
                self._state[key] = {}
                changed = True
        if changed:
            self._save_state()

    def _is_sent(self, stream_id: str) -> bool:
        return bool(self._state.get("sent", {}).get(stream_id, False))

    def _mark_sent(self, stream_id: str) -> None:
        """标记某流当日已完成，并清理内存武装状态。"""
        self._ensure_today_state()
        bucket = self._state.setdefault("sent", {})
        if not bucket.get(stream_id):
            bucket[stream_id] = True
            self._save_state()
            self.ctx.logger.info(f"[crazy_thursday] 已确认发送完成 stream={stream_id}")
        self._planner_armed.pop(stream_id, None)
        self._replyer_armed.pop(stream_id, None)
        self._awaiting_send.pop(stream_id, None)

    # ── 调度任务管理 ──────────────────────────────────────────────────

    def _start_scheduler(self) -> None:
        """启动后台调度循环（若配置启用且当前未运行）。"""
        try:
            settings = self.config
        except RuntimeError:
            self.ctx.logger.warning("[crazy_thursday] 配置尚未就绪，跳过启动调度")
            return

        if not settings.plugin.enabled:
            self.ctx.logger.info("[crazy_thursday] 插件已关闭（plugin.enabled=false）")
            return

        if self._scheduler_task is not None and not self._scheduler_task.done():
            self.ctx.logger.debug("[crazy_thursday] 调度任务已在运行，跳过重复启动")
            return

        self._scheduler_task = asyncio.create_task(
            self._scheduler_loop(), name="crazy-thursday-scheduler"
        )
        self.ctx.logger.info(
            f"[crazy_thursday] 调度已启动：目标星期={settings.schedule.target_weekday}，"
            f"窗口={settings.schedule.window_start_hour:02d}:00–"
            f"{settings.schedule.window_end_hour:02d}:00，"
            f"最大尝试={settings.schedule.max_attempts}，重试间隔={settings.schedule.retry_interval_min}min"
        )

    def _stop_scheduler(self) -> None:
        """停止后台调度循环并清理内存态。"""
        task = self._scheduler_task
        self._scheduler_task = None
        if task is not None and not task.done():
            task.cancel()
        self._planner_armed.clear()
        self._replyer_armed.clear()
        self._awaiting_send.clear()
        self._stream_cache.clear()

    def _sleep_until_next_day_sec(self, now: datetime, settings: CrazyThursdaySettings) -> float:
        """计算静默睡眠时长（秒），确保跨日后半小时内能醒来。"""
        hours_to_midnight = 24.0 - now.hour - now.minute / 60.0 - now.second / 3600.0
        sleep_hours = min(
            max(1.0, float(settings.schedule.non_target_check_interval_hours)),
            hours_to_midnight + 0.5,
        )
        return sleep_hours * 3600.0

    @staticmethod
    def _window_bounds(now: datetime, settings: CrazyThursdaySettings) -> tuple[float, float]:
        """返回当日触发时间窗口的 (start_ts, end_ts)。"""
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        window_start = (day_start + timedelta(hours=settings.schedule.window_start_hour)).timestamp()
        end_delta = timedelta(hours=settings.schedule.window_end_hour)
        if settings.schedule.window_end_hour == 24:
            end_delta -= timedelta(seconds=1)
        window_end = (day_start + end_delta).timestamp()
        return window_start, window_end

    def _get_or_create_scheduled_at(
        self, stream_id: str, now: datetime, settings: CrazyThursdaySettings
    ) -> Optional[float]:
        """获取或生成某流当日的随机触发时间戳（持久化，重启不重新抽签）。

        若当前时间已超过窗口结束时间，则返回 None（当天不再触发）。
        若原计划时间不在当前配置的时间窗口内，则在当前窗口内重新抽取。
        """
        self._ensure_today_state()
        window_start, window_end = self._window_bounds(now, settings)
        now_ts = now.timestamp()
        if now_ts >= window_end:
            return None

        raw_scheduled = self._state.get("scheduled_at", {}).get(stream_id)
        if raw_scheduled is not None:
            try:
                existing_ts = float(raw_scheduled)
                if window_start <= existing_ts <= window_end:
                    return existing_ts
            except (TypeError, ValueError):
                pass

        effective_start = max(now_ts, window_start)
        chosen = random.uniform(effective_start, window_end)

        self._state.setdefault("scheduled_at", {})[stream_id] = chosen
        self._save_state()
        chosen_text = datetime.fromtimestamp(chosen).strftime("%Y-%m-%d %H:%M:%S")
        self.ctx.logger.info(
            f"[crazy_thursday] 已安排今日随机触发时间 stream={stream_id} at={chosen_text}"
        )
        return chosen

    async def _scheduler_loop(self) -> None:
        """调度主循环：非目标日低频静默，目标日在随机窗口内触发并按上限重试。"""
        while True:
            try:
                try:
                    settings = self.config
                except RuntimeError:
                    await asyncio.sleep(5.0)
                    continue

                if not settings.plugin.enabled:
                    self.ctx.logger.info("[crazy_thursday] 运行中检测到 enabled=false，停止调度")
                    return

                self._ensure_today_state()
                now = datetime.now()

                if now.weekday() != settings.schedule.target_weekday_index:
                    sleep_sec = self._sleep_until_next_day_sec(now, settings)
                    self.ctx.logger.debug(
                        f"[crazy_thursday] 今天非目标日(weekday={now.weekday()})，静默 {sleep_sec / 3600:.1f}h"
                    )
                    await asyncio.sleep(sleep_sec)
                    continue

                _, window_end = self._window_bounds(now, settings)
                if time.time() >= window_end:
                    sleep_sec = self._sleep_until_next_day_sec(now, settings)
                    self.ctx.logger.debug(
                        f"[crazy_thursday] 今日触发窗口已结束，静默 {sleep_sec / 3600:.1f}h"
                    )
                    await asyncio.sleep(sleep_sec)
                    continue

                retry_sec = max(60.0, float(settings.schedule.retry_interval_min) * 60.0)
                poll_sec = max(30.0, float(settings.schedule.target_poll_interval_sec))
                max_attempts = int(settings.schedule.max_attempts)

                valid_group_count = 0
                all_resolved = True
                has_pending = False

                for group_id in settings.target.group_ids:
                    gid = str(group_id).strip()
                    if not gid:
                        continue
                    valid_group_count += 1
                    sid = await self._resolve_stream_id(gid, settings)
                    if not sid:
                        all_resolved = False
                        continue
                    if self._is_sent(sid):
                        continue
                    try:
                        attempts = int(self._state.get("attempts", {}).get(sid, 0) or 0)
                    except (TypeError, ValueError):
                        attempts = 0
                    if attempts >= max_attempts:
                        continue

                    has_pending = True
                    scheduled_at = self._get_or_create_scheduled_at(sid, now, settings)
                    if scheduled_at is None:
                        continue
                    now_ts = time.time()
                    if now_ts < scheduled_at:
                        continue
                    try:
                        last_trigger = float(
                            self._state.get("last_trigger", {}).get(sid, 0.0) or 0.0
                        )
                    except (TypeError, ValueError):
                        last_trigger = 0.0
                    if last_trigger and (now_ts - last_trigger) < retry_sec:
                        continue
                    await self._trigger_thursday(sid, settings)

                if valid_group_count > 0 and all_resolved and not has_pending:
                    sleep_sec = self._sleep_until_next_day_sec(now, settings)
                    self.ctx.logger.debug(
                        f"[crazy_thursday] 今日所有目标群均已结束，静默 {sleep_sec / 3600:.1f}h"
                    )
                    await asyncio.sleep(sleep_sec)
                else:
                    await asyncio.sleep(poll_sec)
            except asyncio.CancelledError:
                self.ctx.logger.debug("[crazy_thursday] 调度任务被取消")
                raise
            except Exception:  # noqa: BLE001
                self.ctx.logger.exception("[crazy_thursday] 调度循环异常，5 秒后继续运行")
                await asyncio.sleep(5.0)

    # ── 触发流程 ──────────────────────────────────────────────────────

    async def _resolve_stream_id(self, group_id: str, settings: CrazyThursdaySettings) -> str:
        """把 QQ 群号解析成内部 stream_id（带缓存）。"""
        cached = self._stream_cache.get(group_id)
        if cached:
            return cached
        platform = (settings.target.platform or "qq").strip() or "qq"
        try:
            result = await self.ctx.chat.get_stream_by_group_id(
                group_id=group_id, platform=platform
            )
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.error(f"[crazy_thursday] 查询群 {group_id} 的 stream_id 失败: {exc}")
            return ""
        if not isinstance(result, dict):
            self.ctx.logger.debug(
                f"[crazy_thursday] 群 {group_id} 暂无聊天流（可能麦麦未入群或未收到消息）"
            )
            return ""
        # 兼容 SDK 2.7 自动拆包与旧版 {success, stream} 包装
        if "success" in result:
            if not result.get("success"):
                self.ctx.logger.warning(
                    f"[crazy_thursday] 查询群 {group_id} 的聊天流失败: {result.get('error') or '未知错误'}"
                )
                return ""
            stream = result.get("stream")
        else:
            stream = result
        if not isinstance(stream, dict):
            self.ctx.logger.debug(
                f"[crazy_thursday] 群 {group_id} 暂无聊天流（可能麦麦未入群或未收到消息）"
            )
            return ""
        sid = str(stream.get("stream_id") or stream.get("session_id") or "").strip()
        if sid:
            self._stream_cache[group_id] = sid
            self.ctx.logger.info(f"[crazy_thursday] 群 {group_id} 已解析 stream_id={sid}")
        return sid

    async def _trigger_thursday(self, stream_id: str, settings: CrazyThursdaySettings) -> bool:
        """对单个目标流触发一次疯狂星期四主动发言。"""
        self._ensure_today_state()
        attempts_bucket = self._state.setdefault("attempts", {})
        try:
            attempt = int(attempts_bucket.get(stream_id, 0) or 0) + 1
        except (TypeError, ValueError):
            attempt = 1

        self._planner_armed[stream_id] = (time.time(), attempt)
        reason = (
            f"今天是疯狂星期四（第 {attempt} 次尝试），请主动在群里发一条疯狂星期四抽象整活文案。"
        )
        try:
            result = await self.ctx.maisaka.proactive.trigger(
                stream_id=stream_id,
                intent="crazy_thursday",
                reason=reason,
            )
            if isinstance(result, dict) and not result.get("success", True):
                raise RuntimeError(str(result.get("error") or "主动任务入队失败"))
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.error(f"[crazy_thursday] proactive.trigger 失败: {exc}")
            self._planner_armed.pop(stream_id, None)
            self._replyer_armed.pop(stream_id, None)
            self._awaiting_send.pop(stream_id, None)
            return False

        attempts_bucket[stream_id] = attempt
        self._state.setdefault("last_trigger", {})[stream_id] = time.time()
        self._save_state()
        self.ctx.logger.info(
            f"[crazy_thursday] 已触发流程 stream={stream_id} attempt={attempt}"
        )
        return True

    @staticmethod
    def _build_planner_prompt(settings: CrazyThursdaySettings, attempt: int) -> str:
        template = settings.prompt.planner_prompt or ""
        return template.replace("{attempt}", str(attempt))

    # ── Hook：向 planner 注入触发提示词 ───────────────────────────────

    @staticmethod
    def _build_planner_system_item(text: str) -> dict[str, Any]:
        """构造最小合法的 SystemMessageItem 快照（MaiBot 1.2.0+ Item-first 契约）。"""
        return {
            "item_type": "SystemMessageItem",
            "meta": {
                "item_id": f"crazy-thursday-{uuid.uuid4().hex}",
                "logical_turn_id": None,
                "timestamp": datetime.now().isoformat(),
            },
            "parts": [{"type": "text", "text": text}],
        }

    def _inject_planner_prompt_into_items(self, items: list[Any], prompt: str) -> None:
        """把提示词并入最后一个 SystemMessageItem；若不存在则在头部插入。"""
        for item in reversed(items):
            if not isinstance(item, dict) or item.get("item_type") != "SystemMessageItem":
                continue
            parts = item.get("parts")
            if not isinstance(parts, list) or not parts:
                continue
            last_part = parts[-1]
            if isinstance(last_part, dict) and str(last_part.get("type") or "") == "text":
                last_part["text"] = f"{last_part.get('text') or ''}\n\n{prompt}"
            else:
                parts.append({"type": "text", "text": prompt})
            return
        items.insert(0, self._build_planner_system_item(prompt))

    @HookHandler("maisaka.planner.before_request", mode=HookMode.BLOCKING)
    async def on_planner_before_request(self, **kwargs: Any) -> Optional[dict[str, Any]]:
        """命中武装流且在窗口内时注入 planner 提示词，并武装 replyer 阶段。"""
        session_id = str(kwargs.get("session_id") or "")
        armed = self._planner_armed.get(session_id)
        if not armed:
            return {"action": "continue"}
        armed_ts, armed_attempt = armed
        if (time.time() - armed_ts) > self._ARM_WINDOW_SEC:
            self._planner_armed.pop(session_id, None)
            return {"action": "continue"}
        try:
            settings = self.config
        except RuntimeError:
            return {"action": "continue"}

        prompt = self._build_planner_prompt(settings, armed_attempt)
        items = kwargs.get("items")
        if isinstance(items, list):
            self._inject_planner_prompt_into_items(items, prompt)
        elif isinstance(kwargs.get("messages"), list):
            kwargs["messages"] = [
                {"role": "system", "content": prompt},
                *kwargs["messages"],
            ]
        else:
            self.ctx.logger.warning(
                f"[crazy_thursday] planner Hook 未提供 items/messages，保留武装 stream={session_id}"
            )
            return {"action": "continue"}

        self._planner_armed.pop(session_id, None)
        self._replyer_armed[session_id] = time.time() + self._ARM_WINDOW_SEC
        self.ctx.logger.debug(
            f"[crazy_thursday] 已注入 planner 提示词 stream={session_id} attempt={armed_attempt}"
        )
        return {"action": "continue", "modified_kwargs": kwargs}

    # ── Hook：向 replyer 注入写作要求 ────────────────────────────────

    @HookHandler("maisaka.replyer.before_request", mode=HookMode.BLOCKING)
    async def on_replyer_before_request(self, **kwargs: Any) -> dict[str, Any]:
        """命中 replyer 武装流时追加写作要求，并打开 after_send 确认窗口。

        _replyer_armed 保留到 after_send(sent=True) 或过期，以兼容 replyer 内部重试。
        """
        session_id = str(kwargs.get("session_id") or "")
        replyer_until = self._replyer_armed.get(session_id, 0.0)
        if not replyer_until:
            return {"action": "continue"}
        if time.time() > replyer_until or self._is_sent(session_id):
            self._replyer_armed.pop(session_id, None)
            self._awaiting_send.pop(session_id, None)
            return {"action": "continue"}
        try:
            settings = self.config
        except RuntimeError:
            return {"action": "continue"}

        replyer_prompt = (settings.prompt.replyer_prompt or "").strip()
        if replyer_prompt:
            kwargs["extra_prompt"] = (kwargs.get("extra_prompt") or "") + "\n" + replyer_prompt
        self._awaiting_send[session_id] = time.time() + self._SEND_CONFIRM_WINDOW_SEC
        self.ctx.logger.debug(f"[crazy_thursday] 已注入 replyer 提示词 stream={session_id}")
        return {"action": "continue", "modified_kwargs": kwargs}

    # ── Hook：链路绑定发送确认 ───────────────────────────────────────

    @HookHandler("send_service.after_send", mode=HookMode.OBSERVE)
    async def on_after_send(self, **kwargs: Any) -> None:
        """仅当 replyer 已注入且确认窗口内 sent=True 时标记当天完成。"""
        if not bool(kwargs.get("sent", False)):
            return
        message = kwargs.get("message")
        if not isinstance(message, dict):
            return
        stream_id = str(message.get("session_id") or "")
        if not stream_id:
            return
        deadline = self._awaiting_send.get(stream_id, 0.0)
        if not deadline:
            return
        self._awaiting_send.pop(stream_id, None)
        if time.time() <= deadline:
            self._mark_sent(stream_id)
        else:
            self._replyer_armed.pop(stream_id, None)


def create_plugin() -> MaiBotPlugin:
    """MaiBot 插件工厂函数。"""
    return CrazyThursdayPlugin()
