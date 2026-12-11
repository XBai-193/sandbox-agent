"""集中配置：所有可调参数都在这里，避免散落在模块里的魔法值。

设计取舍：
- 用 pydantic-settings 而非手写 os.getenv：类型/范围校验前置，配置错误在启动时暴露。
- 沙箱相关参数与 LLM 参数分开命名空间，便于把沙箱配置整体替换（例如换成 k8s 后端）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 用户可能已在本机设置这些变量；按顺序回退，避免为了跑起来还要再导一遍 key。
_API_KEY_ENV_FALLBACKS = (
    "SANDBOX_AGENT_MODEL_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "DASHSCOPE_API_KEY",
    "SiliconFlow_API_KEY",
    "MIMO_API_KEY",
)


class Settings(BaseSettings):
    """运行时配置。环境变量前缀 ``SANDBOX_AGENT_``，也可写在 .env 里。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="SANDBOX_AGENT_",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------- LLM ----------
    model: str = Field(
        default="openai:gpt-4o-mini",
        description="传给 langchain.init_chat_model 的模型标识，如 openai:gpt-4o-mini / deepseek:deepseek-chat",
    )
    model_base_url: str | None = Field(
        default=None,
        description="OpenAI 兼容网关地址；使用自建/第三方网关时填写",
    )
    model_api_key: SecretStr | None = Field(default=None, description="模型 API Key")
    model_headers: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "额外请求头（JSON 对象），如 {\"x-opencode-session\": \"sandbox-agent\"}。"
            "部分网关靠自定义头做路由、缓存与计费，缺了直接 400；"
            "留空 = 只发 SDK 默认头"
        ),
    )
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    stream: bool = Field(
        default=True,
        description="模型流式输出：Web 端逐字显示答案与正在生成的代码；CLI 行为不变",
    )
    stream_usage: bool = Field(
        default=True,
        description=(
            "流式响应是否请求 token 用量（OpenAI 的 stream_options.include_usage）。"
            "实测：不显式打开时 usage_metadata 为空，轨迹里的 tokens 会一直是 null。"
            "网关不认这个字段时置 0——代价是失去 token 计量"
        ),
    )
    max_tokens: int = Field(
        default=4096,
        ge=256,
        le=32768,
        description=(
            "单次回复的 token 上限，**不是上下文长度**。"
            "设成等于模型的 max_model_len 会让输入预算变成 0（vLLM 直接 400）。"
        ),
    )
    continue_on_truncation: bool = Field(
        default=True,
        description=(
            "模型因输出上限被截断（finish_reason=length）时自动补发「继续」，把半截任务续完。"
            "思考型模型的 reasoning token 也计入 max_tokens，正文写完、工具调用将出未出时会被截断，"
            "而不完整的工具调用会被网关整个丢弃——关掉这个开关就只剩「复盘时才发现」"
        ),
    )
    max_continues: int = Field(
        default=2, ge=0, le=5, description="单轮最多自动续写几次（0 = 只检测不续写）"
    )
    reasoning_effort: str = Field(
        default="",
        description=(
            "思考档位（OpenAI 兼容字段 reasoning_effort）。空 = 不传、用网关默认值。"
            "本机网关支持 low / medium / xhigh，**默认 xhigh**：遇到语义矛盾的问题"
            "（如字段编码与文本对不上）会把整个 max_tokens 烧进思考链，"
            "实测 4096/4096 全是 reasoning、正文 0 字、工具调用被丢弃；"
            "改 medium 后同题 reasoning 462、正文 463 字、工具调用正常，"
            "常规问题 reasoning 都是 33，速度与 xhigh 无差别"
        ),
    )
    price_input_per_mtok: float = Field(
        default=0.0,
        ge=0.0,
        description=(
            "输入 token 单价（美元/百万），只用于轨迹里的成本估算。"
            "默认 0 = 不估算（自建 vLLM 的真实边际成本为 0，记 0 会与「未采集」混淆）；"
            "接付费 API 时按价目表填写"
        ),
    )
    price_output_per_mtok: float = Field(
        default=0.0, ge=0.0, description="输出 token 单价（美元/百万），语义同上"
    )

    # ---------- 沙箱 ----------
    image: str = Field(default="sandbox-agent-runtime:py313", description="沙箱运行时镜像")
    network_mode: Literal["none", "bridge"] = Field(
        default="none",
        description="none=完全断网（默认）；bridge=允许出网，仅用于调试",
    )
    mem_limit: str = Field(
        default="3g", description="每容器内存上限（tmpfs 占用也计入）；swap 与它同额，见 memswap_limit"
    )
    cpu_limit: float = Field(
        default=2.0, gt=0, le=32, description="每容器 CPU 配额（核数），换算成 Docker 的 nano_cpus"
    )
    pids_limit: int = Field(default=256, ge=32, description="每容器进程数上限，防 fork 炸弹")
    tmpfs_data_mb: int = Field(
        default=512,
        ge=64,
        description="/sandbox/data 的 tmpfs 容量下限（MB）；实际上限取 max(本值, 2×max_upload_mb)",
    )
    tmpfs_work_mb: int = Field(default=512, ge=64, description="/sandbox/work 的 tmpfs 容量（MB）")
    tmpfs_out_mb: int = Field(default=256, ge=64, description="/sandbox/out 的 tmpfs 容量（MB）")
    fsize_limit_mb: int = Field(
        default=256, ge=1, description="单文件大小上限（ulimit fsize，MB）：防一次 df.to_csv 写爆配额"
    )
    nofile_limit: int = Field(default=1024, ge=64, description="每进程打开文件数上限（ulimit nofile）")
    tmpfs_aux_mb: int = Field(
        default=128,
        ge=32,
        le=1024,
        description="辅助目录 tmpfs 容量（MB）：state/skills/内核通道/缓存/home 各自独立挂载的上限",
    )
    read_only_rootfs: bool = Field(
        default=True,
        description="容器根文件系统只读；调试时可关掉退回可写层（上传/回传不依赖它，见 ADR-033）",
    )
    cell_timeout_s: int = Field(default=90, ge=5, le=600, description="单次代码执行超时（秒）")
    session_ttl_s: int = Field(
        default=3600,
        ge=60,
        description="llm-sandbox 的会话计时器；仅 lease=None 的旧路径生效，池模式 attach 时固定传 None",
    )

    # ---------- 容器池 ----------
    pool_enabled: bool = Field(
        default=True, description="启用容器池（Web 模式）；置 0 回到一会话一容器的旧行为"
    )
    pool_size: int = Field(
        default=12, ge=1, le=64, description="池中最多几个容器，约等于同时可执行的轮次数"
    )
    workers: int = Field(
        default=1,
        ge=1,
        le=16,
        description=(
            "Web 进程数（--workers）。>1 时每进程的池容量按 WORKERS 均分，"
            "总容量仍≈POOL_SIZE；实例心跳与对账由每个进程各自登记（ADR-035）"
        ),
    )
    pool_prewarm: int = Field(
        default=2, ge=0, le=64, description="启动时预热几个容器；开发机建议 0~2，生产可等于 pool_size"
    )
    pool_acquire_timeout_s: int = Field(
        default=60, ge=1, le=300, description="池满时单次排队等待上限（秒）"
    )
    lease_idle_ttl_s: int = Field(
        default=600, ge=30, description="会话空闲多久归还容器（归还后 Python 变量丢失）"
    )
    pool_reuse_limit: int = Field(
        default=50,
        ge=1,
        description="复用模式下同一容器被租借多少次后销毁重建",
    )
    pool_reuse_containers: bool = Field(
        default=False,
        description=(
            "容器是否跨会话复用。False（默认）= 租约结束即销毁，下一个会话拿到全新容器，"
            "可写层不可能残留别人的数据；True = 复用但每次重启并清理（更快，适合单人使用）"
        ),
    )
    max_output_chars: int = Field(default=8000, ge=1000, description="stdout/stderr 回显上限")
    max_artifact_mb: int = Field(default=5, ge=1, le=200, description="单个产物回传上限（MB）")
    max_charts_per_exec: int = Field(default=4, ge=1, le=12, description="单次执行最多接受几张交互图表")

    # ---------- 技能 ----------
    skills_enabled: bool = Field(
        default=True,
        description="启用技能机制（skills/<name>/SKILL.md）。目录为空时自动退化为不注册任何技能工具",
    )
    skills_dir: Path = Field(
        default=Path("skills"),
        description="技能根目录（相对路径按进程 cwd 解析）；缺失目录不报错，只是没有技能",
    )
    skills_match_limit: int = Field(
        default=2, ge=1, le=8, description="每轮提问最多自动 pin 几个技能（关键词命中的确定性兜底）"
    )

    # ---------- ClickHouse 数据源（经 db-hub-mcp 网关，ADR-026） ----------
    ch_enabled: bool = Field(
        default=False,
        description="启用数据库数据源（会多注册 3 个 ch_* 工具）。不配就会话只有 5 个工具",
    )
    ch_mcp_url: str = Field(
        default="http://localhost:8080/mcp",
        description="db-hub-mcp 的 Streamable HTTP 端点",
    )
    ch_mcp_transport: Literal["streamable-http", "streamable_http", "http"] = Field(
        default="streamable-http",
        description="MCP 传输方式；适配器三种写法都认，这里限制成 HTTP 系列避免误配",
    )
    ch_mcp_server: str = Field(
        default="db-hub-mcp",
        description="MCP 连接名（MultiServerMCPClient 的 connections key，多网关时用于区分）",
    )
    ch_mcp_headers: dict[str, str] = Field(
        default_factory=dict,
        description='额外请求头（JSON，如 {"Authorization": "Bearer ..."}）；网关无认证时留空',
    )
    ch_mcp_trust_env: bool = Field(
        default=False,
        description=(
            "是否读取系统代理（HTTP_PROXY/NO_PROXY）。默认 False：本机与内网网关常被系统代理劫持，"
            "需要走代理访问网关时才打开"
        ),
    )
    ch_mcp_tool_query: str = Field(default="execute_sql", description="网关的取数工具名")
    ch_mcp_tool_objects: str = Field(default="search_objects", description="网关的元数据工具名")
    ch_database: str = Field(default="default", description="默认库（ch_list_tables 不传库名时提示用）")
    ch_query_timeout_s: int = Field(default=30, ge=1, le=600, description="单条查询的 MCP 调用上限（秒）")
    ch_max_rows: int = Field(default=200, ge=10, le=5000, description="ch_query 返回给模型的最大行数")
    ch_max_chars: int = Field(default=6000, ge=500, description="ch_query / ch_list_tables 结果的字符上限")
    ch_export_timeout_s: int = Field(default=180, ge=10, le=3600, description="导出 parquet 的总时限")
    ch_export_max_rows: int = Field(default=1_000_000, ge=1000, description="单次导出最大行数")
    ch_export_max_mb: int = Field(default=50, ge=1, le=500, description="单次导出文件大小上限（MB）")
    ch_export_page_rows: int = Field(
        default=50_000,
        ge=1000,
        le=200_000,
        description=(
            "导出分页大小。MCP 只能一次返回一个 JSON（没有流式），"
            "按页拉取以控制单次响应与内存峰值"
        ),
    )
    ch_list_max_tables: int = Field(default=200, ge=1, le=1000, description="ch_list_tables 最多列出几张表")

    # ---------- 轨迹 ----------
    trace_payload: bool = Field(
        default=True,
        description=(
            "轨迹是否记录代码正文与 stdout 尾部。关闭后只留 code_sha 与字符数，"
            "轨迹将无法回放；开启时注意 stdout 可能含用户数据，留存策略需与 PII 要求一致"
        ),
    )
    trace_code_chars: int = Field(default=4000, ge=0, le=40000, description="写入轨迹的单次代码上限（字符）")
    trace_stdout_chars: int = Field(
        default=2000, ge=0, le=40000, description="写入轨迹的 stdout 尾部上限（字符，结果通常在末尾）"
    )
    trace_text_chars: int = Field(
        default=4000, ge=0, le=40000, description="写入轨迹的单轮问题/回答上限（字符）"
    )

    # ---------- 验证 ----------
    number_check: bool = Field(
        default=True,
        description=(
            "答案数字溯源探针：统计「答案里的数字能否在本轮工具输出中找到出处」并写入 turn 事件。"
            "**只统计，不拦截、不重试**；先看真实误报率再决定是否升级为硬校验"
        ),
    )
    emit_rewrite: bool = Field(
        default=True,
        description=(
            "模型登记了结果却没在正文里引用时，要求它按 [[名字]] 重写一次。"
            "实测模型只有约一半轮次会主动引用；不返工则核对只覆盖一半，返工代价是多一次模型调用"
        ),
    )
    number_check_derived: bool = Field(
        default=False,
        description=(
            "探针是否把「同一次工具输出内、两数四则能还原的数」认作合法心算。"
            "实测：开启后可疑率 18.6%→5.5%，但 12 个受控编造样本的检出率降到 0%"
            "（两数运算的表达力太强，编造和心算无法区分）。仅供排障与对照，不要在生产开启"
        ),
    )

    # ---------- 智能体 ----------
    max_steps: int = Field(
        default=100,
        ge=4,
        description=(
            "单轮对话内 LangGraph 最大超级步数。注意**一次工具调用要吃 2 步**"
            "（模型节点 + 工具节点），所以 100 步 ≈ 50 次工具调用。"
            "实测「合并 5 个文件 + 出 5 张图」需要约 47 步，原默认 40 会整轮失败"
        ),
    )
    history_turns: int = Field(default=8, ge=1, description="发送给模型的历史轮数上限")
    checkpoint_durability: Literal["exit", "async", "sync"] = Field(
        default="exit",
        description=(
            "checkpointer 的写入时机。exit：一轮只写一次（与原「轮末落盘」语义一致）；"
            "async：每步异步写（进程被杀的窗口更小，但 checkpoint 数量翻倍）；"
            "sync：每步同步写，最稳也最慢"
        ),
    )
    max_upload_mb: int = Field(default=50, ge=1)
    max_sessions: int = Field(
        default=100,
        ge=1,
        le=1000,
        description="Web 模式注册的会话数上限；池化后会话不占容器，满则返回 429",
    )
    max_sessions_per_user: int = Field(
        default=8,
        ge=1,
        le=1000,
        description=(
            "登录模式下每个用户的会话数上限（防一个人开 100 个会话把池占满）；"
            "登录关闭时是单用户，只用 max_sessions"
        ),
    )
    max_turns_per_user: int = Field(
        default=2,
        ge=1,
        le=64,
        description=(
            "登录模式下每个用户同时进行的轮次上限；超出返回 429。"
            "轮次会占容器，这条是“单用户放大器”的第二道闸"
        ),
    )

    # ---------- 登录（Web，ADR-024）----------
    auth_enabled: bool = Field(
        default=False,
        description=(
            "启用 Web 登录（多用户账号 + 会话隔离）。默认关闭，与 pg_enabled 同一套约定："
            "不改变现有单机用法与 CI；账号存 PG users 表（pg_enabled 时）或 workspace/.users.json"
        ),
    )
    auth_secret: SecretStr | None = Field(
        default=None,
        description=(
            "令牌签名密钥。留空则自动生成并写入 workspace/.auth_secret；"
            "换掉它等于让所有浏览器的登录态失效"
        ),
    )
    auth_token_ttl_hours: int = Field(
        default=168, ge=1, le=2160, description="登录态有效期（小时），默认 7 天"
    )
    auth_allow_registration: bool = Field(
        default=True,
        description=(
            "是否允许自助注册。实例暴露到公网时应置 0——本服务会执行模型写的代码，"
            "开放注册等于向任何人开放算力"
        ),
    )
    auth_cookie_secure: bool = Field(
        default=False,
        description="cookie 是否带 Secure 标记；走 HTTPS 反代时置 1（本地 http 下置 1 会让登录失效）",
    )
    login_max_failures: int = Field(
        default=5,
        ge=1,
        le=100,
        description=(
            "登录失败多少次后开始退避（按 用户名+客户端 IP 计数，进程内滑动窗口）。"
            "退避期间返回 429 + Retry-After，成功登录会清零"
        ),
    )
    login_window_s: int = Field(
        default=300,
        ge=10,
        le=86400,
        description="登录失败计数窗口与退避时长（秒）",
    )

    # ---------- 路径 ----------
    data_dir: Path = Field(default=Path("data"), description="上传文件在本机的暂存目录")
    workspace_dir: Path = Field(default=Path("workspace"), description="产物与轨迹输出目录")

    # ---------- 持久化（PostgreSQL，ADR-023）----------
    pg_enabled: bool = Field(
        default=False,
        description="会话历史 / 轨迹 / 文件登记存 PostgreSQL；关闭时沿用 workspace/ 下的文件",
    )
    pg_dsn: SecretStr | None = Field(
        default=None,
        description="postgresql://user:pass@host:port/db；用 SecretStr 避免日志泄露密码",
    )
    pg_pool_min_size: int = Field(default=1, ge=0)
    pg_pool_max_size: int = Field(
        default=16,
        ge=1,
        description="必须 ≥ pool_size + 2：每轮要占 get_state 与 checkpoint 写入，轨迹还要一条连接",
    )
    pg_pool_timeout_s: float = Field(default=5.0, gt=0)
    pg_app_name: str = Field(default="sandbox-agent", description="落到 application_name，便于 pg_stat_activity 排障")
    pg_setup_on_start: bool = Field(
        default=True,
        description="启动时自动建表；关掉后由 DBA 预建（应用账号无 CREATE 权限时用）",
    )
    trace_backend: Literal["file", "pg", "both"] = Field(
        default="file",
        description="轨迹落盘方式。迁移期用 both 对账，稳定后切 pg",
    )

    @field_validator("model")
    @classmethod
    def _require_provider_prefix(cls, value: str) -> str:
        # init_chat_model 需要 "provider:model" 形式；只写模型名时按 OpenAI 兼容处理。
        return value if ":" in value else f"openai:{value}"

    @field_validator("pool_prewarm")
    @classmethod
    def _clamp_prewarm(cls, value: int, info: ValidationInfo) -> int:
        # 上游 PoolConfig 在 min_pool_size > max_pool_size 时直接抛 ValueError，这里先夹住
        limit = info.data.get("pool_size")
        return min(value, limit) if isinstance(limit, int) else value

    @model_validator(mode="after")
    def _require_dsn_when_enabled(self) -> Settings:
        # 配置错误必须在启动时暴露，不要拖到第一个请求才 500
        if self.pg_enabled and self.pg_dsn is None:
            raise ValueError("启用 PostgreSQL 时必须配置 SANDBOX_AGENT_PG_DSN")
        if self.pg_pool_min_size > self.pg_pool_max_size:
            raise ValueError("pg_pool_min_size 不能大于 pg_pool_max_size")
        return self

    def resolve_api_key(self) -> str | None:
        """优先使用显式配置，其次按常见环境变量回退。"""
        if self.model_api_key is not None:
            return self.model_api_key.get_secret_value()
        for name in _API_KEY_ENV_FALLBACKS:
            value = os.getenv(name)
            if value:
                return value
        return None

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)

    def mcp_config(self) -> Any:
        """数据库数据源的 MCP 参数（延迟导入：未启用时不加载 MCP 适配器）。"""
        from .clickhouse.config import resolve_config

        return resolve_config(self)


def load_settings(**overrides: object) -> Settings:
    return Settings(**overrides)
