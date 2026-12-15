"""Mai_life WebUI 配置模型。

所有分组和字段都提供中文标签、中文说明及英文 i18n，避免 WebUI 直接显示
``user_id``、``wake_probability`` 等内部字段名。
"""
from __future__ import annotations

from typing import Any, ClassVar, Literal

import re

from maibot_sdk import Field, PluginConfigBase
from pydantic import ValidationInfo, field_validator, model_validator

PLUGIN_VERSION = "1.29.0"
CONFIG_SCHEMA_VERSION = "1.13.0"
_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
# v1.28.0（#38）：主人消息里出现这些词，才进入「要不要重排今天剩余安排」的模型判定。
# 关键词只是省额度的预筛，是否重排由判定决定；按字面量子串匹配。
REPLAN_DEFAULT_KEYWORDS: tuple[str, ...] = (
    "加班", "早退", "请假", "调休", "停课", "调课", "出差", "放假",
    "到家", "回家", "出门", "不回家", "晚点回", "来不了", "不过去了",
    "取消", "改期", "改约", "推迟", "临时有事",
    "下雨", "下雪", "台风", "暴雨", "冰雹",
    "来客人", "生病", "发烧", "去医院",
)


def _qq_id(value:Any,field_name:str)->str:
    """Issue #34：放宽为字母数字下划线横线——官方网关 OpenID（32 位字母数字）可直接填入。
    纯数字 QQ 号完全兼容；中文和空格仍然拒绝。"""
    text=str(value or "").strip()
    if text and not re.fullmatch(r"[0-9A-Za-z_-]+",text):
        raise ValueError(f"{field_name} 必须填写 QQ 号或 OpenID（字母数字下划线横线）")
    return text


def _ui(
    label: str,
    hint: str,
    order: int,
    *,
    label_en: str = "",
    hint_en: str = "",
    placeholder: str | None = None,
    hidden: bool = False,
    disabled: bool = False,
    enum_labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """构造 MaiBot WebUI 使用的字段元数据。"""
    zh: dict[str, str] = {"label": label, "hint": hint}
    en: dict[str, str] = {"label": label_en or label, "hint": hint_en or hint}
    result: dict[str, Any] = {
        "label": label,
        "hint": hint,
        "order": order,
        "i18n": {"zh_CN": zh, "en_US": en},
    }
    if placeholder is not None:
        result["placeholder"] = placeholder
        zh["placeholder"] = placeholder
        en["placeholder"] = placeholder
    if hidden:
        result["hidden"] = True
    if disabled:
        result["disabled"] = True
    if enum_labels:
        # 同时提供两种常见枚举翻译扩展，兼容不同 WebUI 渲染版本。
        result["enum_labels"] = enum_labels
        result["x-enumNames"] = [enum_labels[key] for key in enum_labels]
    return result


def _time(value: Any, default: str) -> str:
    """把非法时间恢复为安全默认值。"""
    text = str(value or "").strip()
    return text if _TIME_RE.fullmatch(text) else default


class PluginSettings(PluginConfigBase):
    """插件开关、模型与管理员配置。"""

    __ui_label__: ClassVar[str] = "插件设置"
    __ui_order__: ClassVar[int] = 0
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en_US": {"title": "Plugin Settings", "description": "Basic switch, model and administrator settings."}
    }

    # SDK 2.7+ 强制要求 plugin.config_version，用于配置补齐与迁移判定。
    config_version: str = Field(
        default=CONFIG_SCHEMA_VERSION,
        description="配置 Schema 版本，请勿手动修改。",
        json_schema_extra=_ui(
            "配置版本", "由插件维护，请勿手动修改。", 99,
            label_en="Config Version", hint_en="Managed by the plugin. Do not edit manually.",
            hidden=True, disabled=True,
        ),
    )
    enabled: bool = Field(
        default=True,
        description="麦生活总开关。关闭后停止状态维护、日程生成和主动私聊。",
        json_schema_extra=_ui(
            "启用麦生活", "关闭后保留数据库，但停止所有后台模拟与主动行为。", 0,
            label_en="Enable Mai Life", hint_en="Keep data but stop simulation and proactive behavior when disabled.",
        ),
    )
    admin_user_ids: list[str] = Field(
        default_factory=list,
        description="允许在私聊使用菜单、状态和管理诊断指令的 QQ 号列表。",
        json_schema_extra=_ui(
            "管理员 QQ 列表", "管理员无需同时创建用户档案即可使用管理类指令；关系、撤回摘要和重要日期等个人功能仍需启用用户档案。留空时，第一个有效私聊用户自动成为管理员。", 1,
            label_en="Administrator QQ IDs", hint_en="Administrators can use management commands without a user profile; relationship and personal-record commands still require an enabled profile. If empty, the first valid private user becomes administrator.",
            placeholder="123456789",
        ),
    )

    @field_validator("config_version", mode="before")
    @classmethod
    def normalize_config_version(cls, value: Any) -> str:
        # 只校正框架必需的版本号，其他旧配置值仍由 SDK 默认补齐，不重写用户资料。
        del value
        return CONFIG_SCHEMA_VERSION

    @field_validator("admin_user_ids",mode="before")
    @classmethod
    def normalize_admin_ids(cls,value:Any)->list[str]:
        values=value if isinstance(value,list) else []
        result=[]
        for item in values:
            user_id=_qq_id(item,"管理员 QQ")
            if user_id and user_id not in result:result.append(user_id)
        return result


class UserProfile(PluginConfigBase):
    """单个私聊网友的关系和免打扰设置。"""

    __ui_label__: ClassVar[str] = "私聊用户资料"
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en_US": {"title": "Private User Profile", "description": "Per-user relationship and quiet-hour settings."}
    }

    user_id: str = Field(
        default="",
        description="QQ 用户 ID。",
        json_schema_extra=_ui(
            "QQ 号", "填写允许进入麦生活系统的 QQ 号。", 0,
            label_en="QQ User ID", hint_en="QQ account allowed to use Mai Life.", placeholder="123456789",
        ),
    )
    enabled: bool = Field(
        default=True,
        description="是否记录该用户的互动和关系状态。",
        json_schema_extra=_ui(
            "启用用户档案", "关闭后不记录该用户互动，也不会注入生活上下文。", 1,
            label_en="Enable User Profile", hint_en="Disable to stop relationship tracking and context injection for this user.",
        ),
    )
    proactive_enabled: bool = Field(
        default=True,
        description="是否允许麦麦向该用户主动发起私聊。",
        json_schema_extra=_ui(
            "允许主动私聊", "关闭后仍可正常被动聊天，但麦麦不会主动找这个用户。", 2,
            label_en="Allow Proactive Chat", hint_en="Passive chat remains available, but Mai will not proactively message this user.",
        ),
    )

    role: Literal["owner", "friend"] = Field(
        default="friend",
        description="该私聊用户在麦麦关系中的权限角色。",
        json_schema_extra=_ui(
            "关系角色", "最多只能有一个主人；朋友不会获得主人专属上下文和敏感能力。", 3,
            label_en="Relationship Role", hint_en="At most one owner is allowed. Friends never receive owner-only context.",
            enum_labels={"owner": "主人（owner）", "friend": "朋友（friend）"},
        ),
    )
    daily_proactive_max: int = Field(
        default=1, ge=0, le=20,
        description="该用户每天最多实际收到的主动消息次数（硬上限，不是目标次数）。",
        json_schema_extra=_ui(
            "用户每日主动上限", "每日最多主动发送 N 次（硬上限，非目标次数）。实际次数常少于该值：受免打扰、冷却、精力、候选评分和 Planner 自主决策约束。0 表示禁止主动消息；主人通常填 2，朋友通常填 1。", 4,
            label_en="Per-user Daily Proactive Limit", hint_en="Hard cap of proactive messages per day (not a target). Actual count is often lower due to quiet hours, cooldown, energy, scoring and Planner decisions. Zero disables proactive messages.",
        ),
    )
    initial_temperature: int = Field(
        default=30, ge=0, le=100,
        description="首次创建用户档案时使用的关系温度。",
        json_schema_extra=_ui(
            "初始关系温度", "仅首次创建档案时使用。30 表示“认识”，不会自动进入恋爱语气。", 6,
            label_en="Initial Relationship Temperature", hint_en="Used only when the profile is first created. Default 30 means acquaintance.",
        ),
    )
    quiet_start: str = Field(
        default="00:00",
        description="该用户免打扰时段开始时间。",
        json_schema_extra=_ui(
            "免打扰开始", "此时间后不向该用户主动发消息，支持跨午夜时段。格式 HH:MM。", 7,
            label_en="Quiet Hours Start", hint_en="No proactive messages after this time. HH:MM format.", placeholder="00:00",
        ),
    )
    quiet_end: str = Field(
        default="08:00",
        description="该用户免打扰时段结束时间。",
        json_schema_extra=_ui(
            "免打扰结束", "到达此时间后恢复主动消息。格式 HH:MM。", 8,
            label_en="Quiet Hours End", hint_en="Proactive messaging resumes after this time. HH:MM format.", placeholder="08:00",
        ),
    )
    group_to_private_enabled: bool = Field(
        default=False,
        description="是否允许把白名单群聊中的公开话题低频转述给该用户。",
        json_schema_extra=_ui(
            "允许群聊转私聊", "朋友默认关闭；主人还需启用“社交转述”中的主人群转私开关。", 9,
            label_en="Allow Group-to-private Sharing",
            hint_en="Disabled for friends by default. Owner sharing also requires the social relay owner switch.",
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_daily_limit(cls, value: Any) -> Any:
        """把 v1.6 的 -1 角色默认值迁移为明确数字。"""
        if not isinstance(value,dict):return value
        data=dict(value)
        try:configured=int(data.get("daily_proactive_max",1))
        except (TypeError,ValueError):configured=1
        if configured<0:data["daily_proactive_max"]=2 if str(data.get("role") or "friend")=="owner" else 1
        return data

    @model_validator(mode="before")
    @classmethod
    def default_owner_group_to_private(cls, value: Any) -> Any:
        """主人档案未单独配置群转私开关时默认允许，保持旧版“全局开关即可”的行为。

        群转私对主人是“全局开关 AND 档案开关”；只有显式关闭档案开关的主人才被排除，
        避免既有部署在升级后静默失去主人群转私。朋友仍默认关闭。
        """
        if not isinstance(value,dict):return value
        if str(value.get("role") or "friend")!="owner":return value
        if "group_to_private_enabled" in value:return value
        data=dict(value); data["group_to_private_enabled"]=True
        return data

    @field_validator("user_id", mode="before")
    @classmethod
    def normalize_user_id(cls, value: Any) -> str:
        return _qq_id(value,"私聊用户")

    @field_validator("quiet_start", mode="before")
    @classmethod
    def validate_quiet_start(cls, value: Any) -> str:
        return _time(value, "00:00")

    @field_validator("quiet_end", mode="before")
    @classmethod
    def validate_quiet_end(cls, value: Any) -> str:
        return _time(value, "08:00")


class UsersSettings(PluginConfigBase):
    """允许进入陪伴系统的私聊用户列表。"""

    __ui_label__: ClassVar[str] = "私聊用户"
    __ui_order__: ClassVar[int] = 1
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en_US": {"title": "Private Users", "description": "Users allowed to share Mai's global life timeline."}
    }

    profiles: list[UserProfile] = Field(
        default_factory=list,
        description="允许进入麦生活系统的私聊用户。",
        json_schema_extra=_ui(
            "私聊用户列表", "麦生活状态全局共享，但每位用户的关系、额度和免打扰相互独立。", 0,
            label_en="Private User Profiles", hint_en="Life state is global while relationship, quota and quiet hours are per user.",
        ),
    )
    @model_validator(mode="after")
    def only_one_owner(self) -> "UsersSettings":
        user_ids=[profile.user_id for profile in self.profiles if profile.user_id]
        if len(user_ids)!=len(set(user_ids)):
            raise ValueError("私聊用户 QQ 号不能重复")
        owners = [profile.user_id for profile in self.profiles if profile.enabled and profile.role == "owner"]
        if len(owners) > 1:
            raise ValueError("私聊用户中最多只能配置一个主人")
        return self


class SocialGroupProfile(PluginConfigBase):
    """社交观察和转述使用的 QQ 群白名单。"""

    __ui_label__: ClassVar[str] = "群聊白名单"

    group_id: str = Field(
        default="", description="QQ 群号。",
        json_schema_extra=_ui("QQ群号", "SnowLuma 与 NapCat 均填写真实 QQ 群号字符串。", 0,
                              label_en="QQ Group ID", hint_en="Real QQ group ID used by both SnowLuma and NapCat.",
                              placeholder="123456789"),
    )
    enabled: bool = Field(
        default=True, description="是否启用该群配置。",
        json_schema_extra=_ui("启用群配置", "关闭后该群既不观察也不作为转述目标。", 1,
                              label_en="Enable Group", hint_en="Disable all observation and relay behavior for this group."),
    )
    observe_enabled: bool = Field(
        default=False, description="是否观察该群的公开话题。",
        json_schema_extra=_ui("允许观察公开话题", "只保存短摘要，不保存群聊原文。", 2,
                              label_en="Observe Public Topics", hint_en="Store short summaries only, never raw group messages."),
    )
    relay_target_enabled: bool = Field(
        default=False, description="是否允许管理员向该群发起显式转述。",
        json_schema_extra=_ui("允许作为转述目标", "启用后主人或管理员可用 /麦麦转述 群QQ号 内容触发该群 Planner。", 3,
                              label_en="Allow Relay Target", hint_en="Allow owner/admin to trigger this group's Planner with the Chinese relay command."),
    )
    rest_gate_enabled: bool = Field(
        default=False, description="是否在该群启用夜间静音（休息闸门）。",
        json_schema_extra=_ui("启用夜间静音", "开启后，在「休息回复闸门→群聊闸门」配置的时间窗内，该群只有含强制唤醒词的消息会被回复，其余静默。需先在总开关启用群聊休息闸门。", 4,
                              label_en="Enable Group Night Silence", hint_en="During group quiet windows only force-wake terms get replies in this group."),
    )

    @field_validator("group_id", mode="before")
    @classmethod
    def normalize_text(cls, value: Any) -> str:
        return _qq_id(value,"QQ群")

class CreationSettings(PluginConfigBase):
    """书柜、阅读批注与分阶段创作设置。"""

    __ui_label__: ClassVar[str] = "书柜与写作"
    __ui_order__: ClassVar[int] = 12

    enabled: bool = Field(default=False, description="启用闲暇创作巡检。",
        json_schema_extra=_ui("开启书柜创作", "默认关闭；启用后仍需确认 SQLite 明文存储风险。", 0,
                              label_en="Enable Bookshelf Creation", hint_en="Disabled by default and requires plaintext-storage acknowledgement."))
    plaintext_storage_acknowledged: bool = Field(default=False, description="确认作品和私人文本以 SQLite 明文保存。",
        json_schema_extra=_ui("确认明文存储风险", "数据库文件权限由服务器管理员负责；未确认时不会启动创作和外部阅读。", 1,
                              label_en="Acknowledge Plaintext Storage", hint_en="Creation stays blocked until the server file-permission risk is acknowledged."))
    patrol_interval_minutes: int = Field(default=60, ge=10, le=1440, description="创作巡检间隔。",
        json_schema_extra=_ui("创作巡检间隔（分钟）", "默认每小时检查一次空档，不代表每次都会创作。", 2,
                              label_en="Creation Patrol Interval", hint_en="How often idle-time creation eligibility is checked."))
    daily_max: int = Field(default=1, ge=0, le=5, description="每日最多归档作品数。",
        json_schema_extra=_ui("每日作品上限", "默认 1；失败运行不计入已归档作品。", 3,
                              label_en="Daily Work Limit", hint_en="Maximum archived works per day; failed runs do not count."))
    minimum_energy: int = Field(default=35, ge=0, le=100, description="允许创作的最低精力。",
        json_schema_extra=_ui("创作所需最低精力", "精力不足时优先休息，不启动创作模型链。", 4,
                              label_en="Minimum Creation Energy", hint_en="Creation is skipped when Mai needs rest."))
    allowed_schedule_types: list[str] = Field(default_factory=lambda:["leisure","rest"], description="允许创作的日程类型。",
        json_schema_extra=_ui("允许创作的日程", "建议只保留 leisure 和 rest。", 5,
                              label_en="Allowed Schedule Types", hint_en="Usually leisure and rest only."))
    work_types: list[str] = Field(
        default_factory=lambda:["novel_fragment","poem","essay","screenplay","storyboard","character","worldbuilding"],
        description="允许生成的作品类型。",
        json_schema_extra=_ui("作品类型", "可选小说片段、诗、随笔、短剧、分镜、角色和世界观。", 6,
                              label_en="Work Types", hint_en="Allowed narrative and design formats."))
    public_works_enabled: bool = Field(default=True, description="允许无私密来源的作品公开给朋友。",
        json_schema_extra=_ui("允许公开作品", "日记、梦境和私密阅读来源仍会强制保持 private。", 7,
                              label_en="Allow Public Works", hint_en="Diary, dream and private-reading sources remain private."))
    create_share_opportunity: bool = Field(default=True, description="归档后生成低频分享契机。",
        json_schema_extra=_ui("允许分享完成的作品", "私人作品只会定向给主人，公开作品仍由 Planner 和主动额度终审。", 8,
                              label_en="Share Archived Works", hint_en="Private works target the owner; public works still require Planner review."))
    inspiration_lookback_days: int = Field(default=7, ge=1, le=90, description="灵感来源回看天数。",
        json_schema_extra=_ui("灵感回看天数", "只读取麦麦自己的生活、梦境和日记摘要。", 9,
                              label_en="Inspiration Lookback", hint_en="Reads Mai's own life, dreams and diary summaries only."))
    max_body_chars: int = Field(default=4000, ge=500, le=16000, description="作品正文最大字符数。",
        json_schema_extra=_ui("作品字数上限", "用于限制模型成本和 SQLite 文本体积。", 10,
                              label_en="Maximum Work Length", hint_en="Limits model cost and SQLite text size."))
    external_reading_enabled: bool = Field(default=False, description="从可选插件 API 读取素材摘要。",
        json_schema_extra=_ui("开启外部阅读联动", "默认关闭；只调用下方插件 API，不直接联网。", 11,
                              label_en="Enable External Reading", hint_en="Calls an optional plugin API only and performs no direct networking."))
    external_reading_api_name: str = Field(default="", description="外部阅读插件公开 API 名称。",
        json_schema_extra=_ui("外部阅读 API", "例如 other-plugin.list_reading_items；留空不会调用。", 12,
                              label_en="External Reading API", hint_en="Public plugin API name; left empty to disable calls."))
    external_reading_max_items: int = Field(default=3, ge=1, le=20, description="每次最多读取素材数。",
        json_schema_extra=_ui("每次阅读素材上限", "忽略二进制，只处理标题和有限长度文字。", 13,
                              label_en="External Reading Item Limit", hint_en="Binary fields are ignored; only bounded text is processed."))
    reading_annotation_enabled: bool = Field(default=True, description="为外部阅读摘要生成第一人称批注。",
        json_schema_extra=_ui("生成阅读批注", "批注保持 private，朋友无权读取。", 14,
                              label_en="Generate Reading Annotations", hint_en="Annotations remain private and unavailable to friends."))
    continuation_enabled: bool = Field(default=True, description="启用书柜续写：有资格的旧书可按概率续写下一章。",
        json_schema_extra=_ui("开启续写旧书", "关闭后与仅创作全新作品的行为完全一致，可一键回退。", 15,
                              label_en="Enable Bookshelf Continuation", hint_en="Disable to always create brand-new works instead of continuing old ones."))
    continuation_probability: float = Field(default=0.65, ge=0, le=1, description="存在有资格旧书时选择续写的概率。",
        json_schema_extra=_ui("续写的可能性", "0.65 表示约 2/3 的日子增厚旧书、1/3 开新书；1.0 永远先续旧书，0.0 永久只开新书。", 16,
                              label_en="Continuation Probability", hint_en="Chance of continuing an eligible old book; 1.0 always continues, 0.0 never does."))
    continuation_min_gap_days: int = Field(default=1, ge=0, le=30, description="同一本书两章之间的最小间隔天数。",
        json_schema_extra=_ui("续写最小间隔（天）", "按上一章归档时间判断；必须小于续写停滞天数，否则候选窗口为空、续写静默失效；0 允许同一天续写。", 17,
                              label_en="Continuation Min Gap (days)", hint_en="Minimum days between two chapters of the same book, measured from the last archived chapter."))
    continuation_max_chapters: int = Field(default=8, ge=2, le=100, description="单本书最多续写的章节数。",
        json_schema_extra=_ui("单本书章节上限", "达到上限视为完结、不再续写，把机会让给新书。", 18,
                              label_en="Maximum Chapters per Book", hint_en="A book stops being continued once it reaches this many chapters."))
    continuation_stale_days: int = Field(default=30, ge=1, le=365, description="多少天没有新章节的书视为完结。",
        json_schema_extra=_ui("续写停滞天数", "超过该天数没有新章节的书不再续写；必须大于续写最小间隔，否则候选窗口为空、续写静默失效。", 19,
                              label_en="Continuation Stale Days", hint_en="Books without a new chapter for this many days are treated as finished."))
    continuation_work_types: list[str] = Field(
        default_factory=lambda:["novel_fragment","screenplay","storyboard","worldbuilding","character"],
        description="允许续写的作品类型；运行时与作品类型取交集。",
        json_schema_extra=_ui("可续写的体裁", "默认只保留连载型体裁；诗与随笔以单篇完整性为美，不参与续写。与上方作品类型的交集为空等于禁用续写。", 20,
                              label_en="Continuable Work Types", hint_en="Intersected with Work Types; poems and essays are excluded by default."))
    continuation_context_chapters: int = Field(default=3, ge=1, le=10, description="续写时向模型回看的最近章节数。",
        json_schema_extra=_ui("回看章节数", "控制 Prompt 体积与 Token 成本的线性上限。", 21,
                              label_en="Context Chapters", hint_en="How many recent chapters are replayed into the continuation prompt."))
    continuation_chapter_tail_chars: int = Field(default=400, ge=0, le=2000, description="每章回看携带的正文字尾字符数。",
        json_schema_extra=_ui("每章回看字数", "0 表示只回看章节提纲、不带上文，进一步压低成本。", 22,
                              label_en="Chapter Tail Characters", hint_en="Trailing body characters replayed per chapter; zero replays outlines only."))
    # v1.27.0（#35）：书籍导入开关与单书字符上限。
    book_import_enabled: bool = Field(default=True, description="允许从 WebUI 导入外部书籍到书柜。",
        json_schema_extra=_ui("开启书籍导入", "关闭后 WebUI 导入入口与相关 API 全部拒收；已导入的书仍可读。", 23,
                              label_en="Enable Book Import", hint_en="Disable to reject all book-import APIs; existing imported books remain readable."))
    book_import_max_chars: int = Field(default=2000000, ge=10000, le=5000000, description="单本导入书籍的字符上限。",
        json_schema_extra=_ui("单书字数上限", "默认 200 万字符（约 100 万汉字）；超出在预览与提交时拒收。", 24,
                              label_en="Max Characters Per Book", hint_en="Books exceeding this limit are rejected at preview and commit."))


class EnvironmentSettings(PluginConfigBase):
    """时间与现实天气背景配置。"""

    __ui_label__: ClassVar[str] = "时间与天气"
    __ui_order__: ClassVar[int] = 3
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en_US": {"title": "Environment and Weather", "description": "Timezone and Open-Meteo weather location."}
    }

    timezone: str = Field(
        default="Asia/Shanghai",
        description="IANA 时区名称。",
        json_schema_extra=_ui(
            "时区", "影响日程日期、免打扰和每日结算。中国大陆通常使用 Asia/Shanghai。", 0,
            label_en="Timezone", hint_en="IANA timezone used for schedules, quiet hours and daily settlement.", placeholder="Asia/Shanghai",
        ),
    )
    city: str = Field(
        default="Shanghai",
        description="Open-Meteo 查询天气时使用的城市。",
        json_schema_extra=_ui(
            "天气城市", "填写麦生活所在地的城市名，插件会自动查询天气坐标。", 1,
            label_en="Weather City", hint_en="City name used to automatically resolve weather coordinates.", placeholder="Shanghai",
        ),
    )
    weather_refresh_minutes: int = Field(
        default=30, ge=10, le=360,
        description="天气缓存刷新间隔。",
        json_schema_extra=_ui(
            "天气刷新间隔（分钟）", "后台刷新，不会在被动回复时等待网络请求。建议 30～60 分钟。", 4,
            label_en="Weather Refresh Interval (min)", hint_en="Background refresh interval. Passive replies never wait for weather requests.",
        ),
    )


class StateSettings(PluginConfigBase):
    """生活数值推进与身体周期配置。"""

    __ui_label__: ClassVar[str] = "身体与状态"
    __ui_order__: ClassVar[int] = 4
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en_US": {"title": "Life State", "description": "Deterministic energy, hunger, health and body-cycle simulation."}
    }

    tick_interval_minutes: int = Field(
        default=10, ge=1, le=60,
        description="生活状态推进间隔。",
        json_schema_extra=_ui(
            "状态推进间隔（分钟）", "越短状态更新越及时，但数据库写入更频繁。建议保持 10 分钟。", 0,
            label_en="State Update Interval (min)", hint_en="Shorter intervals update faster but write to the database more often.",
        ),
    )
    body_cycle_enabled: bool = Field(
        default=False,
        description="是否启用身体周期模拟。",
        json_schema_extra=_ui(
            "启用身体周期", "默认关闭。启用前请确认符合麦麦的人格和身体设定。", 1,
            label_en="Enable Body Cycle", hint_en="Disabled by default. Enable only when it fits the character setting.",
        ),
    )
    body_cycle_start_date: str = Field(
        default="",
        description="身体周期第 1 天对应的日期。",
        json_schema_extra=_ui(
            "周期起始日期", "格式 YYYY-MM-DD；仅在启用身体周期后使用。", 2,
            label_en="Cycle Start Date", hint_en="Day one of the cycle in YYYY-MM-DD format.", placeholder="2026-07-01",
        ),
    )
    body_cycle_length_days: int = Field(
        default=28, ge=20, le=45,
        description="完整身体周期长度。",
        json_schema_extra=_ui(
            "周期长度（天）", "允许范围 20～45 天，默认 28 天。", 3,
            label_en="Cycle Length (days)", hint_en="Full cycle length, from 20 to 45 days.",
        ),
    )
    body_cycle_period_days: int = Field(
        default=5, ge=1, le=10,
        description="周期中经期持续天数。",
        json_schema_extra=_ui(
            "经期持续天数", "允许范围 1～10 天，只用于轻度状态修正。", 4,
            label_en="Period Duration (days)", hint_en="From 1 to 10 days; only used for mild state adjustments.",
        ),
    )


class MemorySettings(PluginConfigBase):
    """梦境、日记与重要日期。"""

    __ui_label__: ClassVar[str] = "记忆与梦境"
    __ui_order__: ClassVar[int] = 5

    enabled: bool = Field(
        default=True, description="启用离线生活记忆结算。",
        json_schema_extra=_ui("开启生活记忆", "总开关；关闭后保留已有日记和日期数据。", 0,
                              label_en="Enable Life Memory", hint_en="Keep existing data while pausing memory settlement."),
    )
    dream_fragments_enabled: bool = Field(
        default=True, description="在有效夜间睡眠后保存梦境碎片。",
        json_schema_extra=_ui("开启梦境碎片", "梦境摘要之外保存少量醒后片段，不强制在聊天中提起。", 1,
                              label_en="Enable Dream Fragments", hint_en="Store a few wake-up fragments alongside the dream summary."),
    )
    dream_fragment_count: int = Field(
        default=3, ge=1, le=5, description="每次梦境最多保存的碎片数。",
        json_schema_extra=_ui("梦境碎片数量", "范围 1～5，默认 3。", 2,
                              label_en="Dream Fragment Count", hint_en="Maximum fragments stored per dream."),
    )
    dream_probability: float = Field(
        default=0.35, ge=0, le=1, description="合格夜晚醒来后实际生成梦境的概率。",
        json_schema_extra=_ui("做梦的可能性", "每个合格夜晚醒来独立掷一次，0.35 表示约每周 2～3 次；0 永不做梦，1 每晚必做。午睡和短睡路径不掷。", 3,
                              label_en="Dream Probability", hint_en="Rolled once per eligible night wake-up; 0 never dreams, 1 always does. Naps are not rolled."),
    )
    dream_weekly_max: int = Field(
        default=0, ge=0, le=7, description="近 7 天已落库梦境数上限。",
        json_schema_extra=_ui("每周最多做梦次数", "默认 0 不限制，只靠上方概率单旋钮；设为正数后，近 7 天梦境数达到上限的当晚直接跳过做梦，是对冲连彩的可选保险。", 4,
                              label_en="Weekly Dream Limit", hint_en="Default 0 disables the cap. When set, nights already at the recent 7-day limit skip dreaming."),
    )
    diary_enabled: bool = Field(
        default=True, description="每天生成前一天的抽象日记。",
        json_schema_extra=_ui("开启抽象日记", "只使用生活节点、梦境和互动数量，不复制聊天原文。", 5,
                              label_en="Enable Abstract Diary", hint_en="Uses life events and interaction counts, never chat transcripts."),
    )
    diary_max_chars: int = Field(
        default=1200, ge=300, le=4000, description="单篇日记正文最大字符数。",
        json_schema_extra=_ui("日记字数上限", "限制日记和后续 Prompt 占用。", 7,
                              label_en="Diary Length Limit", hint_en="Maximum characters in one diary entry."),
    )
    important_dates_enabled: bool = Field(
        default=True, description="识别并维护生日、考试、约定等日期。",
        json_schema_extra=_ui("开启重要日期", "明确日期自动记录，模糊日期只进入待确认列表。", 8,
                              label_en="Enable Important Dates", hint_en="Save explicit dates and keep ambiguous dates as candidates."),
    )
    date_model_analysis_enabled: bool = Field(
        default=False, description="本地规则未识别时调用快速模型分析日期。",
        json_schema_extra=_ui("开启日期智能分析", "默认关闭；开启会增加私聊后的异步模型调用。", 9,
                              label_en="Enable Date Model Analysis", hint_en="Disabled by default because it adds an asynchronous model call."),
    )
    date_candidate_retention_days: int = Field(
        default=90, ge=7, le=365, description="未确认日期候选的保留天数。",
        json_schema_extra=_ui("日期候选保留天数", "过期候选只清理待确认项，不删除正式日期。", 10,
                              label_en="Date Candidate Retention", hint_en="Retention for unconfirmed date candidates."),
    )
    date_reminder_lead_days: list[int] = Field(
        default_factory=lambda: [30,7,1,0], description="重要日期提前准备和提醒的天数。",
        json_schema_extra=_ui("重要日期提前提醒天数", "默认提前 30、7、1 天以及当天生成一次专属契机。", 11,
                              label_en="Important Date Lead Days", hint_en="Days before an event when a private opportunity may be created."),
    )
    @field_validator("date_reminder_lead_days", mode="before")
    @classmethod
    def normalize_lead_days(cls, value: Any) -> list[int]:
        values=value if isinstance(value,list) else [30,7,1,0]
        cleaned=[]
        for item in values:
            try:number=int(item)
            except (TypeError,ValueError):continue
            if 0<=number<=365 and number not in cleaned:cleaned.append(number)
        return sorted(cleaned or [30,7,1,0],reverse=True)


class NetworkSettings(PluginConfigBase):
    """宿主统一联网：总开关、搜索工具、搜索历史、见闻关联、新闻与主动探索。"""

    __ui_label__: ClassVar[str] = "见闻与搜索"
    __ui_order__: ClassVar[int] = 11

    enabled: bool = Field(default=False,description="联网总开关：联网工具、新闻阅读与主动探索的共同前提。",json_schema_extra=_ui(
        "启用联网","关闭后联网工具不可用、新闻与探索跳过；服务本身在主程序「模型设置→功能分配→联网搜索」配置。",0,
        label_en="Enable Networking",hint_en="Master switch for the web-search tool, news reading and exploration."))
    tool_enabled: bool = Field(default=True,description="允许麦麦按需调用联网搜索工具。",json_schema_extra=_ui(
        "允许麦麦使用联网搜索工具","总开关之上的工具子开关；工具只返回搜索摘要，不会直接发送消息。",1,
        label_en="Enable Web Search Tool",hint_en="Tool-level switch under the master switch."))
    max_results: int = Field(default=5,ge=1,le=20,description="单次搜索最多保留结果数。",json_schema_extra=_ui(
        "单次结果数","联网工具、新闻和主动搜索共同使用；宿主服务可能有自己的上限。",2,
        label_en="Maximum Results",hint_en="Shared result limit for tool, news and exploration."))
    max_attempts: int = Field(default=3,ge=1,le=5,description="宿主搜索失败后的最大尝试次数。",json_schema_extra=_ui(
        "失败重试次数","宿主搜索失败时按次数重试（短退避）；仍失败则记录历史并返回空结果。",3,
        label_en="Retry Attempts",hint_en="Retries host search failures with short backoff."))

    @field_validator("max_attempts",mode="before")
    @classmethod
    def clamp_legacy_attempts(cls,value:Any)->Any:
        """旧降级链时代该字段上限 12（默认 12）；收紧到 1～5 后旧配置会整体校验失败，
        导致宿主暂停工具与调度。这里把超范围值夹回边界（12→5），旧 TOML 无需手改。"""
        try:return max(1,min(5,int(value)))
        except (TypeError,ValueError):return 3

    history_enabled: bool = Field(default=True,description="本地记录每次逻辑搜索的查询词与结果摘要。",json_schema_extra=_ui(
        "记录搜索历史","记录联网工具、主动搜索和新闻阅读的查询词与结果摘要；查询词已做隐私清洗。",4,
        label_en="Record Search History",hint_en="Store sanitized query and result summaries for local audit."))
    history_retention_days: int = Field(default=30,ge=1,le=365,description="本地搜索历史保留天数。",json_schema_extra=_ui(
        "搜索历史保留天数","到期自动清理；新闻与探索笔记仍按各自保留期管理。",5,
        label_en="Search History Retention (days)",hint_en="Expired history rows are cleaned automatically."))
    association_enabled: bool = Field(default=True,description="判断外界信息与麦麦自身的关系。",json_schema_extra=_ui(
        "启用自我关联","先判断与人格、状态、兴趣、创作或关系是否有关，再考虑分享。",6,label_en="Enable Self-association",hint_en="Relate external information to Mai before considering sharing."))
    association_threshold: float = Field(default=0.65,ge=0,le=1,description="创建主动契机的最低关联分。",json_schema_extra=_ui(
        "关联分数阈值","越高越克制；低于阈值只保留为近期见闻。",7,label_en="Association Threshold",hint_en="Items below this score remain notes and do not create opportunities."))
    proactive_share_enabled: bool = Field(default=True,description="允许高关联见闻创建主动契机。",json_schema_extra=_ui(
        "允许见闻主动分享","仍受用户额度、休息、免打扰和 Planner 终审限制。",8,label_en="Allow Discovery Sharing",hint_en="Still subject to quota, rest, quiet hours and Planner review."))
    context_item_limit: int = Field(default=3,ge=0,le=10,description="被动上下文最多包含的近期见闻数。",json_schema_extra=_ui(
        "近期见闻上下文数量","设为 0 可只积累记录、不注入被动回复。",9,label_en="Discovery Context Items",hint_en="Set to zero to store discoveries without passive context injection."))
    news_enabled: bool = Field(default=False,description="启用低频新闻阅读。",json_schema_extra=_ui(
        "启用新闻阅读","总开关之上的新闻子开关；阅读走宿主统一联网。",10,label_en="Enable News Reading",hint_en="News-level switch under the master switch."))
    news_daily_max: int = Field(default=1,ge=0,le=12,description="每天最多发起的新闻阅读次数。",json_schema_extra=_ui(
        "每日新闻阅读次数","默认 1 次；失败或空结果也计入，避免持续请求。",11,label_en="Daily News Reads",hint_en="Failures and empty results count to prevent repeated requests."))
    news_full_text_count: int = Field(default=3,ge=0,le=3,description="最多继续读取正文的结果数。",json_schema_extra=_ui(
        "正文读取数量","经宿主 web.fetch 抓取正文，最多 3 篇；0 表示只用搜索摘要。",12,label_en="Full-text Articles",hint_en="Read up to three source pages via the host; zero uses summaries only."))
    news_max_concurrency: int = Field(default=2,ge=1,le=4,description="正文读取最大并发数。",json_schema_extra=_ui(
        "正文读取并发","建议保持 1～2。",13,label_en="Article Concurrency",hint_en="Keep low to be gentle on the host service."))
    news_max_article_chars: int = Field(default=8000,ge=1000,le=30000,description="保存和整理的正文最大字符数。",json_schema_extra=_ui(
        "正文长度上限","超长正文会在本地截断。",14,label_en="Article Length Limit",hint_en="Truncate long articles locally."))
    news_retention_days: int = Field(default=7,ge=1,le=90,description="新闻正文和摘要保留天数。",json_schema_extra=_ui(
        "新闻保留天数","过期缓存自动清理。",15,label_en="News Retention",hint_en="Expired cached articles are removed automatically."))
    news_allowed_schedule_types: list[Literal["leisure","rest"]] = Field(default_factory=lambda:["leisure","rest"],description="允许阅读新闻的日程类型。",json_schema_extra=_ui(
        "允许阅读的日程","默认只在闲暇或休息时阅读。",16,label_en="News Allowed Schedules",hint_en="Read news only during leisure or rest.",enum_labels={"leisure":"闲暇","rest":"休息"}))
    search_enabled: bool = Field(default=False,description="启用低频主动搜索。",json_schema_extra=_ui(
        "启用主动搜索","总开关之上的主动探索子开关。",17,label_en="Enable Proactive Search",hint_en="Exploration-level switch under the master switch."))
    search_daily_max: int = Field(default=1,ge=0,le=10,description="每天最多发起的主动搜索次数。",json_schema_extra=_ui(
        "每日主动搜索上限","默认 1 次；失败或空结果也会计入，避免持续请求。",18,label_en="Daily Search Limit",hint_en="Failures and empty results count to prevent repeated external requests."))
    search_include_chat_topics: bool = Field(default=False,description="允许使用匿名未完话题规划搜索。",json_schema_extra=_ui(
        "允许参考聊天话题","默认关闭，避免把私聊内容变成外部搜索词。",19,label_en="Use Chat Topics",hint_en="Disabled by default to keep private chat out of external queries."))
    search_allowed_schedule_types: list[Literal["leisure","rest","travel"]] = Field(default_factory=lambda:["leisure","rest"],description="允许主动搜索的日程类型。",json_schema_extra=_ui(
        "允许搜索的日程类型","只在空档、休息或按配置允许的出行段探索。",20,label_en="Search Allowed Schedules",hint_en="Search only during configured free schedule segments.",enum_labels={"leisure":"闲暇","rest":"休息","travel":"出行"}))
    search_note_retention_days: int = Field(default=30,ge=1,le=365,description="探索笔记保留天数。",json_schema_extra=_ui(
        "探索笔记保留天数","过期笔记自动清理。",21,label_en="Exploration Note Retention",hint_en="Expired exploration notes are removed automatically."))
    topic_recommend_cooldown_minutes: int = Field(default=360,ge=0,le=10080,description="同一见闻两次主动推荐的冷却分钟数。",json_schema_extra=_ui(
        "见闻推荐冷却（分钟）","同一用户同一条见闻进入「最近想聊」后，冷却期内不再主动推荐；0 表示不冷却。",22,
        label_en="Discovery Recommendation Cooldown (minutes)",hint_en="A note recommended to the same user is skipped for this long; zero disables the cooldown."))
    topic_shared_cooldown_minutes: int = Field(default=1440,ge=0,le=43200,description="主动分享确认后的见闻冷却分钟数。",json_schema_extra=_ui(
        "见闻分享冷却（分钟）","主动任务经宿主确认发送成功后，用更长冷却避免同一见闻反复出现；0 表示不延长。",23,
        label_en="Discovery Share Cooldown (minutes)",hint_en="After a proactive share is confirmed sent, keep the note out of recommendations for this long; zero disables it."))


class RestGateSettings(PluginConfigBase):
    """睡眠和午休期间的被动回复判醒设置。"""

    __ui_label__: ClassVar[str] = "作息与睡眠"
    __ui_order__: ClassVar[int] = 6
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en_US": {"title": "Rest Reply Gate", "description": "Decides whether Mai wakes up for passive messages during rest."}
    }

    enabled: bool = Field(
        default=False,
        description="是否启用睡眠和午休期间的判醒闸门。",
        json_schema_extra=_ui(
            "启用休息回复闸门", "默认关闭。开启后，麦麦睡眠或午休时可能暂不回复普通消息。", 0,
            label_en="Enable Rest Schedule", hint_en="When enabled, Mai may remain silent for ordinary messages during sleep or naps.",
        ),
    )
    mode: Literal["probability", "llm"] = Field(
        default="probability",
        description="普通消息使用概率还是 LLM 进行判醒。",
        json_schema_extra=_ui(
            "判醒模式", "规则会先处理明确勿扰和紧急叫醒；这里只控制剩余普通消息。", 2,
            label_en="Wake Decision Mode", hint_en="Explicit quiet and urgent wake signals are handled before this mode.",
            enum_labels={"probability": "规则边界 + 概率", "llm": "LLM 模型判断"},
        ),
    )
    gate_mode: Literal["time_window", "schedule"] = Field(
        default="time_window", description="闸门生效方式：按设定时间窗，或按日程段型自行判断。",
        json_schema_extra=_ui(
            "闸门生效方式", "按设定时间：只在下方夜间/午休时间窗内闸门生效；按日程判断：日程进入「闸门生效的日程类型」所列段型时即生效（跟着日程作息走，如日程 22:30 就寝则 22:30 开始休息，忽略时间窗），晚安与入睡推迟同样跟随日程睡眠段。", 1,
            label_en="Rest Schedule Mode",
            hint_en="time_window: gate only inside configured windows; schedule: gate whenever the schedule enters listed segment kinds.",
            enum_labels={"time_window": "按设定时间", "schedule": "按日程判断"},
        ),
    )
    wake_probability: float = Field(
        default=0.18, ge=0, le=1,
        description="概率模式下普通消息叫醒麦麦的概率。",
        json_schema_extra=_ui(
            "普通消息醒来概率", "0.18 表示 18%。只在 probability 模式下生效。", 3,
            label_en="Wake Probability", hint_en="0.18 means 18%. Only used in probability mode.",
        ),
    )
    llm_threshold: int = Field(
        default=70, ge=0, le=100,
        description="LLM 判醒分数阈值。",
        json_schema_extra=_ui(
            "LLM 判醒阈值", "分数达到该值且模型认为应回复时才会醒来。只在 LLM 模式生效。", 4,
            label_en="LLM Wake Threshold", hint_en="Wake only when the model score reaches this threshold.",
        ),
    )
    awake_grace_minutes: int = Field(
        default=30, ge=0, le=240,
        description="被叫醒后免于重复判醒的时间。",
        json_schema_extra=_ui(
            "醒来缓冲（分钟）", "缓冲期间普通消息直接放行，避免睡眠段内每条消息都重新判醒。", 5,
            label_en="Awake Grace Period (min)", hint_en="Messages pass directly during this period without another wake decision.",
        ),
    )
    gate_segment_types: list[Literal["sleep", "nap", "rest"]] = Field(
        default_factory=lambda: ["sleep", "nap"],
        description="按日程判断模式下启用闸门的日程类型；按设定时间模式下不参与生效。",
        json_schema_extra=_ui(
            "闸门生效的日程类型", "按日程判断模式下：日程进入所列段型时闸门即生效（主力开关，任意时间）；按设定时间模式下：本列表不参与闸门生效，仅用于判醒提示词里的活动描述。加入 rest 后，按日程判断时普通休息段也可能不回复。", 6,
            label_en="Active Schedule Types", hint_en="In schedule mode the gate activates on listed segment kinds; in time-window mode this list only labels the wake-judgment prompt.",
            enum_labels={"sleep": "夜间睡眠（sleep）", "nap": "午休小睡（nap）", "rest": "普通休息（rest）"},
        ),
    )
    force_wake_terms: list[str] = Field(
        default_factory=lambda: ["救命","急事","报警","醒醒","快醒","叫醒","出事了","很难受","撑不住","危险","轻生","自杀"],
        description="强制唤醒词：消息含其中任意一词时无视勿扰词与概率，立即放行并建立待醒候选。",
        json_schema_extra=_ui("强制唤醒词","含任意一词立即放行；可自由增删",7,
                              label_en="Force Wake Terms",
                              hint_en="Any term in the message bypasses quiet terms and probability, waking Mai immediately."),
    )
    night_start: str = Field(
        default="22:30", description="夜间闸门开始时间。",
        json_schema_extra=_ui("晚上几点开始休息", "默认 22:30，支持跨午夜；仅在「按设定时间」模式下生效，与结束时间相同则该窗口永不生效。", 8, label_en="Night Rest Start", hint_en="Night gate start in HH:MM format."),
    )
    night_end: str = Field(
        default="08:00", description="夜间闸门结束时间。",
        json_schema_extra=_ui("早上几点结束休息", "默认 08:00。", 9, label_en="Night Rest End", hint_en="Night gate end in HH:MM format."),
    )
    nap_start: str = Field(
        default="12:00", description="午休闸门开始时间。",
        json_schema_extra=_ui("午休开始时间", "默认 12:00。仅在「按设定时间」模式下生效。", 10, label_en="Nap Start", hint_en="Nap gate start in HH:MM format."),
    )
    nap_end: str = Field(
        default="14:30", description="午休闸门结束时间。",
        json_schema_extra=_ui("午休结束时间", "默认 14:30。", 11, label_en="Nap End", hint_en="Nap gate end in HH:MM format."),
    )

    # v1.24.0：群聊闸门字段迁移到 GroupChatSettings（[group] 节）。

    @field_validator("night_start", "night_end", "nap_start", "nap_end", mode="before")
    @classmethod
    def validate_gate_time(cls, value: Any, info: ValidationInfo) -> str:
        defaults={"night_start":"22:30","night_end":"08:00","nap_start":"12:00","nap_end":"14:30"}
        return _time(value,defaults.get(info.field_name,"00:00"))


class GroupChatSettings(PluginConfigBase):
    """群聊集中设置：白名单、休息闸门与轮次注册、观察与转述（原社交转述并入）。"""

    __ui_label__: ClassVar[str] = "群聊设置"
    __ui_order__: ClassVar[int] = 2

    profiles: list[SocialGroupProfile] = Field(default_factory=list,description="QQ群白名单。",
        json_schema_extra=_ui("群聊白名单","逐群开关：启用 / 观察 / 转述 / 夜间静音；只填真实 QQ 群号，群名由 MaiBot 会话自动读取。",0,
                              label_en="Group Allowlist",hint_en="Controls observation sources and explicit relay targets."))
    gate_enabled: bool = Field(
        default=False, description="群聊休息闸门总开关。",
        json_schema_extra=_ui("启用群聊休息闸门", "默认关闭。开启后，在群时间窗（按设定时间）或日程段型（按日程判断）期间，群里只有含强制唤醒词的消息会被回复，其余静默。", 1,
                              label_en="Enable Group Rest Gate", hint_en="During group quiet windows only force-wake terms get replies."),
    )
    gate_mode: Literal["time_window", "schedule"] = Field(
        default="time_window", description="群闸门生效方式：按设定时间=只认群夜窗/群午休窗；按日程判断=日程段型命中即生效（任意时间）。",
        json_schema_extra=_ui("群闸门生效方式", "与私聊闸门的生效方式相互独立，可分别选择。按设定时间：只在群夜间/午休时间窗内生效（窗口仍受下方日程类型列表约束：夜窗需含 sleep/rest、午休窗需含 nap）；按日程判断：日程进入所列段型时即生效，忽略时间窗，跟着日程作息走。", 2,
                              label_en="Group Gate Mode",
                              hint_en="time_window: group windows only; schedule: gate on listed segment kinds. Independent from the private gate mode.",
                              enum_labels={"time_window": "按设定时间", "schedule": "按日程判断"}),
    )
    gate_scope: Literal["all", "selected"] = Field(
        default="all", description="群闸门作用范围：all=所有群；selected=只对群聊白名单中开了「夜间静音」的群生效。",
        json_schema_extra=_ui("群闸门作用范围", "「所有群」开箱即用；「指定群」需先在上方白名单登记该群并打开「夜间静音」。", 3,
                              label_en="Group Gate Scope", hint_en="All groups, or only selected allowlisted groups with night-silence on.",
                              enum_labels={"all": "所有群", "selected": "指定群（白名单）"}),
    )
    gate_segment_types: list[Literal["sleep", "nap", "rest", "study", "work", "leisure", "meal", "travel"]] = Field(
        default_factory=lambda: ["sleep", "nap"],
        description="按日程判断模式下触发群闸门的日程类型；按设定时间模式下不参与生效。",
        json_schema_extra=_ui("群闸门生效的日程类型",
            "按日程判断模式下：日程进入所列段型时群闸门即生效（任意时间）；按设定时间模式下不参与生效。默认与私聊一致：夜间睡眠+午休。", 4,
            label_en="Group Gated Schedule Types",
            hint_en="In schedule mode the group gate activates on listed kinds; in time-window mode this list is inert."),
        enum_labels={"sleep": "夜间睡眠（sleep）", "nap": "午休小睡（nap）", "rest": "普通休息（rest）",
                     "study": "学习（study）", "work": "工作（work）", "leisure": "休闲（leisure）",
                     "meal": "餐饮（meal）", "travel": "出行（travel）"})
    night_start: str = Field(
        default="22:30", description="群夜间闸门开始时间。",
        json_schema_extra=_ui("群夜间闸门开始", "默认 22:30，支持跨午夜；仅在群闸门「按设定时间」模式下生效，与结束时间相同则该窗口永不生效。", 5, label_en="Group Night Start", hint_en="Group night window start in HH:MM format."),
    )
    night_end: str = Field(
        default="08:00", description="群夜间闸门结束时间。",
        json_schema_extra=_ui("群夜间闸门结束", "默认 08:00。", 6, label_en="Group Night End", hint_en="Group night window end in HH:MM format."),
    )
    nap_start: str = Field(
        default="12:00", description="群午休闸门开始时间。",
        json_schema_extra=_ui("群午休闸门开始", "默认 12:00。仅在群闸门「按设定时间」模式下生效。", 7, label_en="Group Nap Start", hint_en="Group nap window start in HH:MM format."),
    )
    nap_end: str = Field(
        default="14:30", description="群午休闸门结束时间。",
        json_schema_extra=_ui("群午休闸门结束", "默认 14:30。", 8, label_en="Group Nap End", hint_en="Group nap window end in HH:MM format."),
    )
    force_wake_terms: list[str] = Field(
        default_factory=lambda: ["救命","急事","报警","醒醒","快醒","叫醒","出事了","很难受","撑不住","危险","轻生","自杀"],
        description="群强制唤醒词：群消息含其中任意一词时放行；独立于私聊词表。",
        json_schema_extra=_ui("群强制唤醒词","群消息含任意一词立即放行；可自由增删",9,
                              label_en="Group Force Wake Terms",
                              hint_en="Group messages containing any term bypass the group silence."),
    )
    turn_enabled: bool = Field(
        default=True, description="群聊中为每条消息注册回复轮次锁，防止同一条群消息触发多次回复。",
        json_schema_extra=_ui("群聊轮次注册", "开启后按群号和发送者隔离轮次；关闭则群聊不做防重。", 10,
                              label_en="Group Turn Registration",
                              hint_en="Register reply turns for group messages, isolated by group and sender."),
    )
    relay_enabled: bool = Field(default=False, description="社交转述总开关。",
        json_schema_extra=_ui("启用社交转述", "默认关闭；只处理白名单里开了「观察」的 QQ 群。", 10,
                              label_en="Enable Social Relay", hint_en="Disabled by default and limited to allowlisted groups."))
    catchup_enabled: bool = Field(default=False, description="睡醒补读群消息：静默期留痕，晨间生成补读摘要并在群被动轮注入知晓。默认关闭。",
        json_schema_extra=_ui("睡醒补读群消息", "默认关闭。开启后群静默期留痕（每群环形 120 条、保留 24h），自然醒后生成补读摘要，下次群被动轮一次性注入知晓。", 10,
                              label_en="Wake-up Group Catch-up",
                              hint_en="Record group messages during quiet hours and summarize them after waking. Off by default."))
    catchup_reply_enabled: bool = Field(default=False, description="晨间补读事后回复：夜间消息明确指明 bot 时，睡醒后由 Planner 在群里回应。需先开启补读。默认关闭。",
        json_schema_extra=_ui("补读事后回复", "默认关闭；需先开启「睡醒补读群消息」。仅在夜间消息明确指明（@或点名）麦麦时，睡醒后触发一次群内回应。", 10,
                              label_en="Catch-up Morning Reply",
                              hint_en="Reply in the group after waking only when night messages explicitly mention the bot. Requires catch-up enabled. Off by default."))
    observation_wait_seconds: float = Field(default=3.0, ge=0.5, le=20, description="群聊话题收口等待。",
        json_schema_extra=_ui("群话题等待（秒）", "使用独立群缓冲，收口群内连发再判定话题。", 11,
                              label_en="Group Topic Wait (sec)", hint_en="Wait window before judging a group topic."))
    max_buffer_messages: int = Field(default=20, ge=2, le=100, description="单个群话题最多暂存消息数。",
        json_schema_extra=_ui("群缓冲消息上限", "只在内存中短暂保留，入库前会整理成摘要。", 12,
                              label_en="Group Buffer Limit", hint_en="Kept briefly in memory and summarized before storage."))
    interesting_threshold: float = Field(default=0.65, ge=0, le=1, description="公开话题进入群转私候选的最低分。",
        json_schema_extra=_ui("公开话题阈值", "越高越克制；模型不可用时使用保守本地规则。", 13,
                              label_en="Public Topic Threshold", hint_en="Higher is more conservative; local fallback is used without a model."))
    summary_retention_hours: int = Field(default=72, ge=1, le=720, description="群聊短摘要保留时长。",
        json_schema_extra=_ui("群摘要保留（小时）", "到期自动删除，不保存群聊原文。", 14,
                              label_en="Group Summary Retention", hint_en="Expired summaries are deleted; raw messages are never stored."))
    relay_pending_seconds: int = Field(default=120, ge=30, le=600, description="显式转述与发送关联窗口。",
        json_schema_extra=_ui("转述确认窗口（秒）", "Planner 沉默或超时不会记为已发送。", 15,
                              label_en="Relay Confirmation Window", hint_en="Planner silence or expiry is not counted as sent."))
    owner_group_to_private_enabled: bool = Field(default=True, description="允许向主人低频分享群聊公开话题。",
        json_schema_extra=_ui("允许向主人群转私", "仍需群观察开启、已知主人离群至少指定时长，并遵守主动额度。", 16,
                              label_en="Share Group Topics with Owner", hint_en="Requires observation, inactivity proof and proactive quota."))
    inactivity_hours: float = Field(default=6.0, ge=1, le=168, description="群转私前用户需离群的最短时间。",
        json_schema_extra=_ui("离群时长（小时）", "无已知群活跃记录时不推断用户离群，避免误打扰。", 17,
                              label_en="Group Inactivity (hours)", hint_en="Unknown activity is not treated as proven absence."))
    group_share_daily_max: int = Field(default=1, ge=0, le=5, description="每用户每日群转私候选上限。",
        json_schema_extra=_ui("每日群转私上限", "该上限同时受用户主动消息总额度约束。", 18,
                              label_en="Daily Group-share Limit", hint_en="Also constrained by the user's total proactive quota."))
    group_share_min_interval_minutes: int = Field(default=360, ge=30, le=10080, description="群转私候选最小间隔。",
        json_schema_extra=_ui("群转私最小间隔（分钟）", "默认 6 小时，避免连续搬运群话题。", 19,
                              label_en="Group-share Interval (min)", hint_en="Default six hours to avoid repeated topic relays."))

    @field_validator("night_start", "night_end", "nap_start", "nap_end", mode="before")
    @classmethod
    def validate_gate_time(cls, value: Any, info: ValidationInfo) -> str:
        defaults={"night_start":"22:30","night_end":"08:00","nap_start":"12:00","nap_end":"14:30"}
        return _time(value,defaults.get(info.field_name,"00:00"))

    @model_validator(mode="after")
    def unique_group_ids(self) -> "GroupChatSettings":
        ids=[item.group_id for item in self.profiles if item.group_id]
        if len(ids)!=len(set(ids)):raise ValueError("群聊白名单中的 QQ 群号不能重复")
        return self


class ContextSettings(PluginConfigBase):
    """被动回复增强与朋友边界。"""

    __ui_label__: ClassVar[str] = "聊天时的麦麦"
    __ui_order__: ClassVar[int] = 7

    enabled: bool = Field(
        default=True, description="向配置私聊注入生活与关系背景。",
        json_schema_extra=_ui("开启聊天背景", "只处理配置的私聊用户，不影响群聊。", 0, label_en="Enable Chat Context", hint_en="Inject context only for configured private users."),
    )
    continuity_enabled: bool = Field(
        default=True, description="维护轻量未完话题元数据。",
        json_schema_extra=_ui("开启连续话题", "异步整理意图与未完话题，不复制完整聊天记忆。", 1, label_en="Enable Conversation Continuity", hint_en="Maintain lightweight unfinished-topic metadata asynchronously."),
    )
    continuity_interval_minutes: int = Field(
        default=10, ge=1, le=180, description="同一会话整理连续话题的最小间隔。",
        json_schema_extra=_ui("话题整理间隔（分钟）", "默认 10 分钟，不阻塞当前回复。", 2, label_en="Continuity Update Interval", hint_en="Minimum interval between continuity summaries."),
    )
    owner_only_terms: list[str] = Field(
        default_factory=lambda: ["主人", "老公", "老婆", "亲爱的主人"],
        description="朋友回复中禁止出现的主人专属称呼。",
        json_schema_extra=_ui("主人专属称呼", "朋友回复命中后会重生成一次，仍命中则静默。请只填写明确专属词。", 3, label_en="Owner-only Terms", hint_en="Terms forbidden in friend replies."),
    )
    background_cache_minutes: int = Field(
        default=5, ge=0, le=60,
        description="慢变背景块（生活记忆/外界见闻/书柜/梦境）的会话级缓存分钟数；0 表示每轮实时读取。",
        json_schema_extra=_ui(
            "背景缓存（分钟）", "记忆/见闻/书柜/梦境按用户缓存指定分钟数，减少每轮重复读取与注入；0 关闭。",
            5, label_en="Background Cache (min)",
            hint_en="Cache slow-changing background blocks per user; 0 disables.",
        ),
    )
    replyer_detail: Literal["full", "compact"] = Field(
        default="full", description="Replyer 背景详略：full 完整背景；compact 精简（日记行省略、书柜/见闻预算减半）。",
        json_schema_extra=_ui(
            "回复背景详略", "full=与 Planner 同源完整背景；compact=精简版（省 token，日记余韵不进回复层、"
            "书柜与见闻摘要减半）。默认 full 不改行为。",
            6, label_en="Replyer Detail",
            hint_en="full keeps parity with planner; compact slims replyer-only background to save tokens.",
            enum_labels={"full": "full（完整）", "compact": "compact（精简）"},
        ),
    )
    # v1.24.0：防抖移除后，轮次锁字段从 DebounceSettings 迁入此处。
    outbound_turn_guard: bool = Field(
        default=True, description="阻止同一消息触发多次独立 Replyer 回复。",
        json_schema_extra=_ui("开启同轮回复防重", "同一轮用户消息只允许触发一次独立回复；不影响一次回复内部的正常分段。", 7,
                              label_en="Enable Reply Turn Guard",
                              hint_en="Prevent repeated independent Replyer responses for the same user message."),
    )
    turn_expire_seconds: int = Field(
        default=120, ge=20, le=600, description="轮次锁过期时间。",
        json_schema_extra=_ui("回复锁过期（秒）", "超时自动释放；发送失败时会提前释放。", 8,
                              label_en="Turn Lock Expiry", hint_en="How long a reply turn lock remains valid."),
    )
    prompt_max_chars: int = Field(
        default=4000, ge=600, le=8000, description="Planner 生活背景的最大字符数。",
        json_schema_extra=_ui("背景字数上限", "限制额外 Prompt 大小，避免状态信息挤占正常聊天。", 4, label_en="Context Character Limit", hint_en="Maximum characters appended by Mai Life."),
    )
    # v1.26.6：lean 注入模式——正常对话 Planner 只拿决策所需极简背景，内容素材留给 Replyer。
    planner_mode: Literal["lean", "full"] = Field(
        default="lean", description="Planner 注入模式：lean 极简决策背景；full 完整背景（旧行为）。",
        json_schema_extra=_ui(
            "Planner 注入模式", "lean=正常对话只注入关系/意图/未完话题/状态的极简决策背景（不碰 system，"
            "内容素材全留给回复层，主动任务轮仍注入完整背景）；full=每轮注入完整生活背景（旧行为，"
            "Planner 背景很多时可能导致模型不调用工具而直接作答）。默认 lean。",
            9, label_en="Planner Injection Mode",
            hint_en="lean injects a minimal decision aid for normal chat (full background only on proactive task turns); "
                    "full keeps the legacy always-complete injection.",
            enum_labels={"lean": "lean（精简决策）", "full": "full（完整背景）"},
        ),
    )


class RecallSettings(PluginConfigBase):
    """撤回增强已删除（v1.24.7）。保留空壳配置节以维持旧 config.toml 兼容。"""

    __ui_label__: ClassVar[str] = "撤回增强（已移除）"
    __ui_order__: ClassVar[int] = 99

    enabled: bool = Field(
        default=False, description="已废弃，撤回增强功能已在 v1.24.7 删除。",
        json_schema_extra=_ui("撤回增强（已移除）", "该功能已删除，此配置节仅为兼容旧 config.toml 保留，可整段删去。",
                              0, label_en="Recall (Removed)", hint_en="Feature removed in v1.24.7; this section only keeps old config.toml valid.",
                              hidden=True, disabled=True))
    cache_summary_enabled: bool = Field(
        default=False, description="已废弃。",
        json_schema_extra=_ui("撤回摘要缓存（已移除）", "该功能已删除。", 1,
                              label_en="Summary Cache (Removed)", hint_en="Feature removed.",
                              hidden=True, disabled=True))
    summary_ttl_minutes: int = Field(
        default=10, description="已废弃。",
        json_schema_extra=_ui("摘要缓存时长（已移除）", "该功能已删除。", 2,
                              label_en="Summary TTL (Removed)", hint_en="Feature removed.",
                              hidden=True, disabled=True))
    summary_max_chars: int = Field(
        default=240, description="已废弃。",
        json_schema_extra=_ui("摘要长度上限（已移除）", "该功能已删除。", 3,
                              label_en="Summary Max Chars (Removed)", hint_en="Feature removed.",
                              hidden=True, disabled=True))


class ModelRoutingSettings(PluginConfigBase):
    """MaiBot 任务路由名，而不是 Provider API Key。"""

    __ui_label__: ClassVar[str] = "模型与花费"
    __ui_order__: ClassVar[int] = 13

    fast_task: str = Field(default="utils", description="快速整理任务名。", json_schema_extra=_ui("快速任务", "默认 utils，用于连续话题等轻量任务。", 0, label_en="Fast Task", hint_en="MaiBot task name for lightweight analysis."))
    reasoning_task: str = Field(default="planner", description="推理任务名。", json_schema_extra=_ui("推理任务", "默认 planner，用于搜索规划、自我关联等复杂判断（日程与场景已改走快速任务）。", 1, label_en="Reasoning Task", hint_en="MaiBot task name for reasoning."))
    creative_task: str = Field(default="replyer", description="创作任务名。", json_schema_extra=_ui("创作任务", "默认 replyer，用于梦境和叙事文本。", 2, label_en="Creative Task", hint_en="MaiBot task name for narrative generation."))
    schedule_task: str = Field(default="", description="日程任务覆盖。", json_schema_extra=_ui("日程任务模型", "留空继承快速任务；日程是结构化 JSON 任务，慢推理模型容易撞 30 秒超时。", 4, label_en="Schedule Override", hint_en="Leave empty to inherit fast task; slow reasoning models hit the 30s timeout."))
    rest_wakeup_task: str = Field(default="", description="判醒任务覆盖。", json_schema_extra=_ui("判醒任务模型", "留空继承快速任务。", 5, label_en="Wake Decision Override", hint_en="Leave empty to inherit fast task."))
    continuity_task: str = Field(default="", description="连续话题任务覆盖。", json_schema_extra=_ui("话题整理任务模型", "留空继承快速任务。", 6, label_en="Continuity Override", hint_en="Leave empty to inherit fast task."))
    dream_task: str = Field(default="", description="梦境任务覆盖。", json_schema_extra=_ui("梦境任务模型", "留空继承创作任务。", 7, label_en="Dream Override", hint_en="Leave empty to inherit creative task."))
    diary_task: str = Field(default="", description="日记任务覆盖。", json_schema_extra=_ui("日记任务模型", "留空继承创作任务。", 9, label_en="Diary Override", hint_en="Leave empty to inherit creative task."))
    date_analysis_task: str = Field(default="", description="日期分析任务覆盖。", json_schema_extra=_ui("日期分析任务模型", "留空继承快速任务。", 10, label_en="Date Analysis Override", hint_en="Leave empty to inherit fast task."))
    news_task: str = Field(default="", description="新闻整理任务覆盖。", json_schema_extra=_ui("新闻整理任务模型", "留空继承快速任务。", 11, label_en="News Digest Override", hint_en="Leave empty to inherit fast task."))
    search_task: str = Field(default="", description="主动搜索任务覆盖。", json_schema_extra=_ui("主动搜索任务模型", "留空继承推理任务。", 12, label_en="Search Planning Override", hint_en="Leave empty to inherit reasoning task."))
    relevance_task: str = Field(default="", description="自我关联任务覆盖。", json_schema_extra=_ui("自我关联任务模型", "留空继承推理任务。", 13, label_en="Self-association Override", hint_en="Leave empty to inherit reasoning task."))
    group_judgment_task: str = Field(default="", description="群聊公开话题判断任务覆盖。", json_schema_extra=_ui("群聊判断任务模型", "留空继承快速任务。", 15, label_en="Group Judgment Override", hint_en="Leave empty to inherit fast task."))
    creation_outline_task: str = Field(default="", description="创作提纲任务覆盖。", json_schema_extra=_ui("创作提纲任务模型", "留空继承推理任务。", 17, label_en="Creation Outline Override", hint_en="Leave empty to inherit reasoning task."))
    creation_body_task: str = Field(default="", description="创作正文任务覆盖。", json_schema_extra=_ui("创作正文任务模型", "留空继承创作任务。", 18, label_en="Creation Body Override", hint_en="Leave empty to inherit creative task."))
    creation_review_task: str = Field(default="", description="创作审校任务覆盖。", json_schema_extra=_ui("创作审校任务模型", "留空继承推理任务。", 19, label_en="Creation Review Override", hint_en="Leave empty to inherit reasoning task."))
    reading_annotation_task: str = Field(default="", description="阅读批注任务覆盖。", json_schema_extra=_ui("阅读批注任务模型", "留空继承创作任务。", 20, label_en="Reading Annotation Override", hint_en="Leave empty to inherit creative task."))
    scene_detail_task: str = Field(default="", description="临近场景细化任务覆盖。", json_schema_extra=_ui(
        "场景细化任务覆盖", "留空继承快速任务；同日程，慢推理模型容易撞 30 秒超时。", 21,
        label_en="Scene Detail Override", hint_en="Leave empty to inherit fast task; slow reasoning models hit the 30s timeout."))


    max_output_tokens: int = Field(default=0, ge=0, description="模型输出 token 上限；0=不限制，由服务商决定。", json_schema_extra=_ui("单次回复字数上限", "0=不限制（推荐）。推理模型的思考链占用输出预算，写死小上限会把正文挤成空响应；仅在对成本敏感时设正数。", 22, label_en="Max Output Tokens", hint_en="0 = unlimited (provider decides). Tight caps starve content on reasoning models."))
    llm_rpc_timeout_ms: int = Field(default=0, ge=0, le=600000, description="日程、场景细化与创作调用的单次 RPC 超时（毫秒）；0=使用宿主默认 30 秒。",
        json_schema_extra=_ui("等待模型回应上限（毫秒）", "日程/场景细化/创作（含长文续写）的单次推理可能超过宿主默认 30 秒——设为大于所用模型最长推理时长（如 190000≈190 秒，需大于该任务的模型 hard_timeout）。0 保持宿主默认。仅影响这几类长任务。", 23,
                              label_en="Long Task RPC Timeout (ms)", hint_en="Per-call RPC timeout for schedule, scene and creation tasks. 0 = host default 30s."))


class UsageSettings(PluginConfigBase):
    """插件模型调用统计。"""

    __ui_label__: ClassVar[str] = "用量统计"
    __ui_order__: ClassVar[int] = 14

    enabled: bool = Field(default=True, description="记录插件与观察到的 Host 模型用量。", json_schema_extra=_ui("开启用量统计", "不限制每日额度，只记录调用、Token、耗时与失败。", 0, label_en="Enable Usage Statistics", hint_en="Record usage without enforcing a daily budget."))
    retention_days: int = Field(default=30, ge=1, le=365, description="明细保留天数。", json_schema_extra=_ui("明细保留天数", "每日聚合可长期保留，调用明细按此清理。", 1, label_en="Detail Retention Days", hint_en="Retention period for individual call records."))


class ScheduleSettings(PluginConfigBase):
    """每日生活框架与临近场景细化设置。"""

    __ui_label__: ClassVar[str] = "每日安排"
    __ui_order__: ClassVar[int] = 8
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en_US": {"title": "Schedule and Scenes", "description": "Daily framework generation and near-term scene expansion."}
    }

    generate_hour: int = Field(
        default=3, ge=0, le=23,
        description="每天强制重新生成生活框架的小时。",
        json_schema_extra=_ui(
            "日程生成时间（小时）", "0～23 的整数。默认凌晨 3 点；缺少当日日程时仍会立即生成。", 0,
            label_en="Schedule Generation Hour", hint_en="Hour from 0 to 23. Missing schedules are still generated immediately.",
        ),
    )
    detail_lead_minutes: int = Field(
        default=60, ge=10, le=240,
        description="提前多少分钟细化即将开始的生活场景。",
        json_schema_extra=_ui(
            "场景提前细化时间（分钟）", "默认提前 60 分钟细化当前段和下一段，减少模型调用并保持环境新鲜。", 1,
            label_en="Scene Detail Lead Time (min)", hint_en="Expand current and next scenes this many minutes before they start.",
        ),
    )
    template_file: str = Field(
        default="mai_template.json",
        description="日程骨架模板文件名。",
        json_schema_extra=_ui(
            "日程模板文件", "相对于插件目录。LLM 失败或返回非法日程时使用该模板降级。", 2,
            label_en="Schedule Template File", hint_en="Path relative to the plugin directory, used as generation fallback.", placeholder="mai_template.json",
        ),
    )
    detailed_schedule: bool = Field(
        default=False,
        description="日程细化描写：开启后日程生成要求地点具体到位置、休闲段点名具体游戏或作品；默认关闭（输出更短更稳）。",
        json_schema_extra=_ui(
            "日程细化描写", "开启后：地点必须落到「场所+具体位置」（如图书馆三楼自习区），休闲段必须点名具体游戏/作品；输出更长、生成耗时略增。默认关闭。", 3,
            label_en="Detailed Schedule Descriptions", hint_en="Require precise locations and named games/works in generated schedules. Off by default.",
        ),
    )
    persona_schedule_hint: str = Field(
        default="",
        description="主人补充的作息说明：原样注入日程生成提示词且优先级最高（如「她是大三学生，周二周四有实验课，周末去画室兼职」）。留空则完全按人格设定推导。",
        json_schema_extra=_ui(
            "人设备注作息", "自由文本，400 字以内；存在时优先级最高——日程优先服从这段说明，其次才是人格设定。留空则完全按人格设定推导作息。", 4,
            label_en="Persona Schedule Hint", hint_en="Free-text schedule notes injected verbatim with top priority. Empty = derive from persona only.",
        ),
    )
    # ---- v1.28.0（#38）：今天剩余日程重排。已发生的安排不动，只换「现在之后」。----
    replan_enabled: bool = Field(
        default=True,
        description="日程自动重排：主人的消息提到变化（关键词）或天气翻转时，先由模型判断是否需要调整今天剩余安排。",
        json_schema_extra=_ui(
            "日程自动重排", "默认开启。主人提到加班/到家/下雨等变化，或天气由晴转雨雪时，先让模型判断要不要调整；需要才重排今天「现在之后」的安排，已发生的不变。", 5,
            label_en="Auto Schedule Replan", hint_en="On by default. When the owner mentions a change or the weather flips, an LLM judge decides whether to replan the rest of today. Past activities stay untouched.",
        ),
    )
    replan_keywords: list[str] = Field(
        default_factory=lambda: list(REPLAN_DEFAULT_KEYWORDS),
        description="重排关键词：主人消息含其中任意一词时进入模型判定（判定通过才重排）；按字面量匹配。",
        json_schema_extra=_ui("重排关键词","主人消息含任意一词就进入模型判定；可自由增删",6,
                              label_en="Replan Keywords",
                              hint_en="Owner messages containing any term go to the LLM judge. Add or remove freely."),
    )
    replan_judge_enabled: bool = Field(
        default=True,
        description="重排前模型判定：命中关键词或天气翻转后，先让模型判断是否真的需要调整日程；关闭则命中即重排。",
        json_schema_extra=_ui("重排前模型判定","默认开启：先判断再重排，避免闲聊误触发。关闭＝命中即重排，更省一次判定但容易误改日程",7,
                              label_en="Judge Before Replan",
                              hint_en="On by default: an LLM judge confirms before replanning. Off = replan on every hit, cheaper but more false triggers."),
    )
    replan_quiet_minutes: int = Field(
        default=0, ge=0, le=720,
        description="安静触发：主人连续安静达到该分钟数后，让模型回看最近消息判断是否要重排；0=关闭。",
        json_schema_extra=_ui("安静触发（分钟）","主人这么久没再说话时，让模型回看最近消息，判断剩下的安排里有没有不会再发生的事（如原定陪主人做的事）。0＝关闭（默认，最省额度）",8,
                              label_en="Quiet Trigger (min)",
                              hint_en="After this much owner silence, an LLM judge reviews recent messages. 0 = off (default, saves tokens)."),
    )
    replan_weather_enabled: bool = Field(
        default=True,
        description="天气翻转触发：天气在晴与雨雪之间翻转时进入模型判定。",
        json_schema_extra=_ui("天气翻转触发","默认开启：天气由晴转雨雪（或反过来）时，让模型判断剩下的安排要不要改（比如原定的外出改成室内）",9,
                              label_en="Weather Flip Trigger",
                              hint_en="On by default: when weather flips between clear and rain/snow, an LLM judge decides whether the rest of the day should change."),
    )
    replan_min_gap_minutes: int = Field(
        default=60, ge=0, le=720,
        description="两次自动重排之间的最小间隔（分钟）。",
        json_schema_extra=_ui("自动重排最小间隔（分钟）","两次自动重排至少间隔这么久，避免日程被反复改动；手动重排不受限。",10,
                              label_en="Auto Replan Min Gap (min)",
                              hint_en="Minimum time between automatic replans. Manual replans are not limited."),
    )
    replan_daily_max: int = Field(
        default=3, ge=0, le=20,
        description="每天自动重排次数上限；0=不自动重排（手动仍可用）。",
        json_schema_extra=_ui("每日自动重排上限","每天最多自动重排这么多次；0＝不自动重排（手动仍可用）。",11,
                              label_en="Daily Auto Replan Limit",
                              hint_en="Maximum automatic replans per day. 0 = no automatic replans (manual still works)."),
    )
    replan_latest_hour: int = Field(
        default=23, ge=0, le=24,
        description="到了该整点后不再自动重排；24=不限。",
        json_schema_extra=_ui("自动重排截止时间（整点）","到了这个整点就不再自动重排，只保留手动；24＝不限。",12,
                              label_en="Auto Replan Cutoff Hour",
                              hint_en="No automatic replans from this hour on; 24 = no cutoff."),
    )


class ProactiveSettings(PluginConfigBase):
    """主动私聊的公共冷却和评分阈值；每日额度只在用户档案中配置。"""

    __ui_label__: ClassVar[str] = "主动私聊"
    __ui_order__: ClassVar[int] = 9
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en_US": {"title": "Proactive Private Chat", "description": "Shared cooldown and candidate scoring settings."}
    }

    enabled: bool = Field(
        default=True,
        description="是否启用主动私聊巡检。",
        json_schema_extra=_ui(
            "启用主动私聊", "关闭后麦麦仍维护生活状态，但不会主动找任何用户。", 0,
            label_en="Enable Proactive Chat", hint_en="Life simulation continues, but Mai will not proactively message users.",
        ),
    )
    patrol_interval_minutes: int = Field(
        default=10, ge=1, le=60,
        description="检查主动聊天契机的间隔。",
        json_schema_extra=_ui(
            "主动巡检间隔（分钟）", "建议 10 分钟。更短只会增加检查频率，不代表一定发送更多消息。", 1,
            label_en="Proactive Patrol Interval (min)", hint_en="How often proactive opportunities are evaluated.",
        ),
    )
    dedup_hours: float = Field(
        default=6, ge=0, le=72,
        description="契机去重窗口（小时）：同一用户相同主题的机会在此窗口内只投递一次，避免同一话题反复占用 Planner 评估。",
        json_schema_extra=_ui(
            "契机去重窗口（小时）", "同一用户相同 topic 的机会在该窗口内只投递一次；0=关闭去重。默认 6 小时。", 1,
            label_en="Topic Dedup Window (h)", hint_en="Same-topic opportunities are delivered once within this window. 0 disables."),
    )
    daily_eval_max: int = Field(
        default=8, ge=0, le=100,
        description="每日契机评估预算：投递给 Planner 评估的次数上限（与发送额度分离）；0=不限制。",
        json_schema_extra=_ui(
            "每日评估预算", "投递给 Planner 评估的每日次数上限，与每日主动发送额度分离——评估被否决也计数。0=不限制。默认 8。", 1,
            label_en="Daily Evaluation Budget", hint_en="Daily cap on Planner evaluations (separate from send quota). 0 = unlimited."),
    )
    min_interval_minutes: int = Field(
        default=180, ge=1, le=1440,
        description="同一用户两次主动消息之间的最小间隔。",
        json_schema_extra=_ui(
            "主动消息最小间隔（分钟）", "默认 180 分钟，防止短时间连续打扰同一用户。", 2,
            label_en="Minimum Proactive Interval (min)", hint_en="Minimum time between proactive messages to the same user.",
        ),
    )
    recent_user_silence_minutes: int = Field(
        default=30, ge=0, le=240,
        description="用户刚发言后暂停主动消息的时间。",
        json_schema_extra=_ui(
            "用户发言后冷却（分钟）", "用户刚刚聊过时无需再主动开场。默认等待 30 分钟。", 3,
            label_en="Cooldown after User Message (min)", hint_en="Do not start another proactive topic immediately after the user speaks.",
        ),
    )
    pending_expire_seconds: int = Field(
        default=120, ge=30, le=600,
        description="主动触发与 Replyer 回复关联的有效时间。",
        json_schema_extra=_ui(
            "主动回复确认窗口（秒）", "用于判断 Planner 是否真的生成了主动回复。通常无需修改。", 4,
            label_en="Proactive Confirmation Window (sec)", hint_en="Window used to correlate a Planner trigger with an actual Replyer response.",
        ),
    )
    max_retries_per_opportunity: int = Field(
        default=2, ge=0, le=5,
        description="主动候选过期或 Planner 沉默后，同一生活契机最多重新进入候选池的次数。",
        json_schema_extra=_ui(
            "契机重试次数", "Planner 沉默或超时后，同一契机最多重试这么多次；超过后不再重复触发，避免反复打扰。0 表示不重试。", 5,
            label_en="Opportunity Retry Limit", hint_en="How many times one opportunity re-enters the candidate pool after Planner silence or timeout.",
        ),
    )
    minimum_energy: int = Field(
        default=25, ge=0, le=100,
        description="允许普通主动聊天所需的最低精力。",
        json_schema_extra=_ui(
            "主动聊天最低精力", "低于该值时麦麦优先休息，不产生普通主动开场。", 5,
            label_en="Minimum Energy for Proactive Chat", hint_en="Mai prioritizes rest below this energy level.",
        ),
    )
    score_threshold: float = Field(
        default=0.45, ge=0, le=2,
        description="主动候选进入 Planner 终审所需的最低综合分。",
        json_schema_extra=_ui(
            "主动候选分数阈值", "越高越克制。综合考虑契机、精力、心情、关系和用户活跃时间。", 6,
            label_en="Proactive Candidate Score Threshold", hint_en="Higher values make proactive behavior more conservative.",
        ),
    )


class LinkageSettings(PluginConfigBase):
    """与其它插件的联动开关；目标插件未安装时开关不生效。"""

    __ui_label__: ClassVar[str] = "联动插件"
    __ui_order__: ClassVar[int] = 15

    drawpic_enabled: bool = Field(
        default=False,
        description="启用麦麦绘图联动：聊天中麦麦想分享日常生活画面时，可调用麦麦绘图插件（maimai-drawpic-plugin）的工具生成并发送。",
        json_schema_extra=_ui(
            "启用麦麦绘图联动",
            "默认关闭；需已安装麦麦绘图插件。检测仅确认插件已加载（不校验其版本与绘图平台 Key），注入时另需 draw 工具对当前对话可见，否则不生效。",
            0, label_en="Drawpic Linkage",
            hint_en="Off by default; requires the maimai-drawpic-plugin installed. Detection confirms the plugin is loaded only (no version or platform-key check); injection also requires the draw tool to be visible in the current chat.",
        ),
    )
    persona_ref_draw: bool = Field(
        default=False,
        description="参考图直发：在「系统与配置」页上传默认角色参考图后，拍照分享场景改为按参考图直发图生图（需已装配麦麦绘图）。默认关闭。",
        json_schema_extra=_ui(
            "参考图直发", "默认关闭。开启且已上传默认角色参考图（≤3 张）时，拍照/生活照场景不再只做文字引导，而是直接以参考图+当前日程场景向麦麦绘图提交图生图，成品自动发进会话；提交失败自动回退文字引导。",
            1, label_en="Persona Reference img2img",
            hint_en="With persona reference images uploaded, submit img2img directly using current schedule/scene. Off by default; falls back to text guidance on failure.",
        ),
    )
    share_location: bool = Field(
        default=True,
        description="允许其他插件读取麦生活的时区与城市（只读公开接口 get_location），用于对齐「今天」与天气。",
        json_schema_extra=_ui(
            "允许其他插件读取时区与城市",
            "默认开启。其他插件（如麦麦衣橱）可经公开接口读取「时间与天气」里的时区与城市，免去重复配置；只读，不含聊天或日程数据。关闭后接口返回 location_sharing_disabled。",
            2, label_en="Share Timezone & City with Plugins",
            hint_en="On by default. Other plugins may read the timezone and city via the public get_location API (read-only, no chat or schedule data). When off the API returns location_sharing_disabled.",
        ),
    )
    wardrobe_enabled: bool = Field(
        default=False,
        description="启用麦麦衣橱联动：生图时读取衣橱的今日穿搭写进提示词，画面里的穿着与衣橱一致。需已安装麦麦衣橱插件（github.nethielchou.mai-wardrobe）。",
        json_schema_extra=_ui(
            "启用麦麦衣橱联动",
            "默认关闭；需麦麦衣橱 v0.4.5 或更高版本。参考图直发与文字引导生图可使用当天的公开服饰、配色和妆发；未安装、无穿搭或读取失败都不影响生图。",
            3, label_en="Wardrobe Linkage",
            hint_en="Off by default; requires the mai-wardrobe plugin. Today's outfit from the wardrobe is added to image prompts. Falls back silently when unavailable.",
        ),
    )


class MaiLifeSettings(PluginConfigBase):
    """麦生活完整配置。"""

    plugin: PluginSettings = Field(
        default_factory=PluginSettings,
        json_schema_extra=_ui("插件设置", "总开关、模型与管理员。", 0, label_en="Plugin Settings", hint_en="Switch, model and administrators."),
    )
    users: UsersSettings = Field(
        default_factory=UsersSettings,
        json_schema_extra=_ui("私聊用户", "配置允许互动和主动私聊的用户。", 1, label_en="Private Users", hint_en="Users allowed to interact with Mai Life."),
    )
    group: GroupChatSettings = Field(
        default_factory=GroupChatSettings,
        json_schema_extra=_ui("群聊设置", "白名单、休息闸门与轮次注册、观察与转述。", 2,  label_en="Group Chat", hint_en="Group rest gate and reply turn registration."),
    )
    environment: EnvironmentSettings = Field(
        default_factory=EnvironmentSettings,
        json_schema_extra=_ui("时间与天气", "时区、城市和天气刷新。", 3, label_en="Time and Weather", hint_en="Timezone, location and weather refresh."),
    )
    state: StateSettings = Field(
        default_factory=StateSettings,
        json_schema_extra=_ui("身体与状态", "精力、饥饿、健康和周期。", 4, label_en="Body and State", hint_en="Energy, hunger, health and body cycle."),
    )
    memory: MemorySettings = Field(
        default_factory=MemorySettings,
        json_schema_extra=_ui("记忆与梦境", "梦境碎片、抽象日记和重要日期。", 5,
                              label_en="Memory and Dreams", hint_en="Dream fragments, diary and important dates."),
    )
    rest_gate: RestGateSettings = Field(
        default_factory=RestGateSettings,
        json_schema_extra=_ui("作息与睡眠", "睡眠和午休期间的判醒逻辑。", 6, label_en="Rest and Sleep", hint_en="Wake decisions during sleep and naps."),
    )
    context: ContextSettings = Field(
        default_factory=ContextSettings,
        json_schema_extra=_ui("聊天时的麦麦", "关系、状态、意图和连续话题。", 7, label_en="Chat Context", hint_en="Relationship, state, intent and conversation continuity."),
    )
    schedule: ScheduleSettings = Field(
        default_factory=ScheduleSettings,
        json_schema_extra=_ui("每日安排", "每日框架和临近场景细化。", 8, label_en="Daily Schedule", hint_en="Daily framework and scene expansion."),
    )
    proactive: ProactiveSettings = Field(
        default_factory=ProactiveSettings,
        json_schema_extra=_ui("主动私聊", "公共冷却和评分；每日额度在每个私聊用户中设置。", 9, label_en="Proactive Private Chat", hint_en="Shared cooldown and scoring; daily limits are configured per user."),
    )
    network: NetworkSettings = Field(
        default_factory=NetworkSettings,
        json_schema_extra=_ui("见闻与搜索", "总开关、搜索工具、搜索历史、见闻关联、新闻与主动探索。", 11,
                              label_en="Discovery and Search", hint_en="Master switch, tool, history, discovery, news and exploration."),
    )
    recall: RecallSettings = Field(
        default_factory=RecallSettings,
        json_schema_extra=_ui("撤回增强（已移除）", "功能已删除，保留空壳以兼容旧配置。", 99,
                              label_en="Recall (Removed)", hint_en="Feature removed in v1.24.7."),
    )
    creation: CreationSettings = Field(
        default_factory=CreationSettings,
        json_schema_extra=_ui("书柜与写作", "作品、日记、阅读批注和分阶段创作。", 12,
                              label_en="Bookshelf and Writing", hint_en="Works, diaries, reading notes and staged creation."),
    )
    models: ModelRoutingSettings = Field(
        default_factory=ModelRoutingSettings,
        json_schema_extra=_ui("模型与花费", "基础任务路由和高级覆盖。", 13, label_en="Models and Cost", hint_en="Base task routes and per-task overrides."),
    )
    usage: UsageSettings = Field(
        default_factory=UsageSettings,
        json_schema_extra=_ui("用量统计", "调用次数、Token、耗时和失败统计。", 14, label_en="Usage Statistics", hint_en="Calls, tokens, latency and failure statistics."),
    )
    linkage: LinkageSettings = Field(
        default_factory=LinkageSettings,
        json_schema_extra=_ui("联动插件", "与其它插件的协作开关；目标插件未安装时不生效。", 15, label_en="Linked Plugins", hint_en="Collaboration switches; ineffective when the target plugin is absent."),
    )

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_sections(cls,data:Any)->Any:
        """v1.24.0 设置大整合：旧 [social] 搬进 [group]、旧 [information]/[search_api]/[news]/[search]
        合并进 [network]。旧 TOML 零丢失、无需手改；SDK extra=ignore 会忽略残留旧键。"""
        if not isinstance(data,dict):return data
        social=data.pop("social",None)
        if isinstance(social,dict):
            group=data.get("group") if isinstance(data.get("group"),dict) else {}
            if "groups" in social and "profiles" not in group:group["profiles"]=social.pop("groups")
            if "enabled" in social and "relay_enabled" not in group:group["relay_enabled"]=social.pop("enabled")
            for key,value in social.items():group.setdefault(key,value)
            data["group"]=group
        net=data.get("network") if isinstance(data.get("network"),dict) else {}
        info=data.pop("information",None)
        if isinstance(info,dict):
            for key,value in info.items():net.setdefault(key,value)
        api=data.pop("search_api",None)
        if isinstance(api,dict):
            for key in ("tool_enabled","max_results","max_attempts","history_enabled","history_retention_days"):
                if key in api:net.setdefault(key,api[key])
        news=data.pop("news",None)
        if isinstance(news,dict):
            for old,new in (("enabled","news_enabled"),("daily_max","news_daily_max"),
                            ("full_text_count","news_full_text_count"),("max_concurrency","news_max_concurrency"),
                            ("max_article_chars","news_max_article_chars"),("retention_days","news_retention_days"),
                            ("allowed_schedule_types","news_allowed_schedule_types")):
                if old in news:net.setdefault(new,news[old])
        search=data.pop("search",None)
        if isinstance(search,dict):
            for old,new in (("enabled","search_enabled"),("daily_max","search_daily_max"),
                            ("include_chat_topics","search_include_chat_topics"),
                            ("allowed_schedule_types","search_allowed_schedule_types"),
                            ("note_retention_days","search_note_retention_days")):
                if old in search:net.setdefault(new,search[old])
        if net:data["network"]=net
        group=data.get("group")
        if isinstance(group,dict) and "gate_mode" not in group:
            # 群闸门生效方式曾与私聊共用：旧配置继承 rest_gate.gate_mode，行为不变。
            rest=data.get("rest_gate")
            if isinstance(rest,dict) and "gate_mode" in rest:group["gate_mode"]=rest["gate_mode"]
        return data

