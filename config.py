"""麦麦疯狂星期四插件配置模型。

配置结构：
  [plugin]    插件总开关与配置版本
  [schedule]  调度参数（目标星期、随机时间窗口、重试上限与巡检节奏）
  [target]    目标 QQ 群号列表
  [prompt]    Planner 与 Replyer 提示词模板
"""

from __future__ import annotations

from typing import Any, ClassVar, List, Literal

from maibot_sdk import Field, PluginConfigBase
from pydantic import field_validator, model_validator


WEEKDAY_CHOICES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
WEEKDAY_TO_INDEX = {name: idx for idx, name in enumerate(WEEKDAY_CHOICES)}
_WEEKDAY_ALIASES = {
    **{name: name for name in WEEKDAY_CHOICES},
    **{str(idx): name for idx, name in enumerate(WEEKDAY_CHOICES)},
    "星期一": "周一",
    "星期二": "周二",
    "星期三": "周三",
    "星期四": "周四",
    "星期五": "周五",
    "星期六": "周六",
    "星期日": "周日",
    "星期天": "周日",
    "周天": "周日",
    "monday": "周一",
    "tuesday": "周二",
    "wednesday": "周三",
    "thursday": "周四",
    "friday": "周五",
    "saturday": "周六",
    "sunday": "周日",
}


DEFAULT_PLANNER_PROMPT = (
    "今天是肯德基疯狂星期四（今天第 {attempt} 次尝试）。"
    "这是你平时会在群里自然产生的整活冲动，不是打扰，也不是广告。"
    "请直接决定主动在群里发一条疯狂星期四抽象文案并调用回复，不要犹豫、不要保持沉默。"
)

DEFAULT_REPLYER_PROMPT = (
    "请保持你平时的人设，同时化身「网络抽象文案大师」，写一段「疯狂星期四」整活文案：\n"
    "1. 前半段越抽象、越一本正经或越戏剧化越好；\n"
    "2. 结尾强行生硬转折到「疯狂星期四 / V我50」，反差感越强越好；\n"
    "3. 字数控制在 100 字以内；\n"
    "4. 直接输出文案正文，不要加括号说明、动作描写或元解释。"
)


class PluginOptions(PluginConfigBase):
    """插件总开关与配置版本。"""

    __ui_label__: ClassVar[str] = "插件设置"
    __ui_order__: ClassVar[int] = 0

    enabled: bool = Field(
        default=True,
        description="是否启用麦麦疯狂星期四插件。",
        json_schema_extra={"label": "启用插件", "order": 0},
    )
    # MaiBot 加载策略要求 [plugin] 段必须包含合法 semver 的 config_version。
    config_version: str = Field(
        default="1.0.0",
        description="插件配置结构版本号。",
        json_schema_extra={"label": "配置版本", "disabled": True, "hidden": True, "order": 99},
    )

    @field_validator("config_version", mode="before")
    @classmethod
    def _normalize_config_version(cls, _value: object) -> str:
        """始终写回当前配置结构版本。"""
        return "1.0.0"


class ScheduleConfig(PluginConfigBase):
    """调度参数。"""

    __ui_label__: ClassVar[str] = "调度设置"
    __ui_order__: ClassVar[int] = 1

    target_weekday: Literal["周一", "周二", "周三", "周四", "周五", "周六", "周日"] = Field(
        default="周四",
        description="每周触发的星期几，默认周四。",
        json_schema_extra={
            "label": "目标星期",
            "hint": "选择每周触发的星期几（默认周四）。",
            "x-widget": "select",
            "order": 0,
        },
    )
    window_start_hour: int = Field(
        default=10,
        ge=0,
        le=23,
        description="随机触发时间窗口起始小时（含，24 小时制本地时间）。",
        json_schema_extra={
            "label": "窗口起始小时",
            "hint": "默认 10，即从 10:00 开始随机抽一个时间点。",
            "order": 1,
            "step": 1,
        },
    )
    window_end_hour: int = Field(
        default=20,
        ge=1,
        le=24,
        description="随机触发时间窗口结束小时（24 小时制本地时间，必须大于起始小时）。",
        json_schema_extra={
            "label": "窗口结束小时",
            "hint": "默认 20，即在 10:00–20:00 之间随机触发。",
            "order": 2,
            "step": 1,
        },
    )
    max_attempts: int = Field(
        default=3,
        ge=1,
        le=10,
        description="每个群当天最多尝试触发次数（1 次首次 + 最多 N-1 次重试）。",
        json_schema_extra={
            "label": "最大尝试次数",
            "hint": "默认 3（首次未发出时最多重试 2 次）。",
            "order": 3,
            "step": 1,
        },
    )
    retry_interval_min: int = Field(
        default=30,
        ge=1,
        description="未确认发送成功时的重试间隔（分钟）。",
        json_schema_extra={
            "label": "重试间隔（分钟）",
            "hint": "若本次触发沉默或发送失败，间隔该时长后重试。",
            "order": 4,
            "step": 1,
        },
    )
    non_target_check_interval_hours: float = Field(
        default=12.0,
        gt=0,
        description="非目标日（或目标日全部完成后）的低频巡检间隔（小时）。",
        json_schema_extra={
            "label": "静默检测间隔（小时）",
            "hint": "默认 12 小时巡检一次是否跨日进入目标日。",
            "order": 5,
            "step": 1,
        },
    )
    target_poll_interval_sec: float = Field(
        default=60.0,
        gt=0,
        description="目标日存在待触发群时的巡检间隔（秒）。",
        json_schema_extra={
            "label": "目标日巡检间隔（秒）",
            "hint": "目标日等待随机时间点或重试期间的检查频率。",
            "order": 6,
            "step": 1,
        },
    )

    @field_validator("target_weekday", mode="before")
    @classmethod
    def _normalize_target_weekday(cls, value: Any) -> Any:
        """兼容旧版整数 0..6、数字字符串、星期X 和英文星期名。"""
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and 0 <= value <= 6:
            return WEEKDAY_CHOICES[value]
        if isinstance(value, str):
            normalized = _WEEKDAY_ALIASES.get(value.strip().lower())
            if normalized is not None:
                return normalized
        return value

    @property
    def target_weekday_index(self) -> int:
        """返回 Python datetime.weekday() 对应的索引（0=周一 … 6=周日）。"""
        return WEEKDAY_TO_INDEX[self.target_weekday]

    @model_validator(mode="after")
    def _validate_window(self) -> "ScheduleConfig":
        if self.window_end_hour <= self.window_start_hour:
            raise ValueError(
                f"window_end_hour ({self.window_end_hour}) 必须大于 "
                f"window_start_hour ({self.window_start_hour})"
            )
        return self


class TargetConfig(PluginConfigBase):
    """目标群配置。"""

    __ui_label__: ClassVar[str] = "目标群"
    __ui_order__: ClassVar[int] = 2

    group_ids: List[str] = Field(
        default_factory=list,
        description="目标 QQ 群号列表（群号，不是 stream_id）。",
        json_schema_extra={
            "label": "目标 QQ 群号列表",
            "hint": "直接填 QQ 群号，插件会自动解析成内部 stream_id。",
            "order": 0,
        },
    )
    platform: str = Field(
        default="qq",
        description="目标群所属平台。",
        json_schema_extra={"label": "平台", "hint": "一般填 qq 即可。", "order": 1},
    )


class PromptConfig(PluginConfigBase):
    """提示词配置。"""

    __ui_label__: ClassVar[str] = "提示词"
    __ui_order__: ClassVar[int] = 3

    planner_prompt: str = Field(
        default=DEFAULT_PLANNER_PROMPT,
        description="注入给 planner 的触发提示词，支持 {attempt} 占位符。",
        json_schema_extra={"label": "Planner 提示词", "input_type": "textarea", "order": 0},
    )
    replyer_prompt: str = Field(
        default=DEFAULT_REPLYER_PROMPT,
        description="追加给 replyer 的文案写作要求。",
        json_schema_extra={"label": "Replyer 提示词", "input_type": "textarea", "order": 1},
    )


class CrazyThursdaySettings(PluginConfigBase):
    """麦麦疯狂星期四插件完整配置。"""

    plugin: PluginOptions = Field(default_factory=PluginOptions)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    target: TargetConfig = Field(default_factory=TargetConfig)
    prompt: PromptConfig = Field(default_factory=PromptConfig)
