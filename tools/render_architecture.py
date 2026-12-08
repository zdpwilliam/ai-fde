"""把系统架构画成图。

三张图的分工：

    图 1  总览分层：客户端 → 网关（九步）→ 上游，旁挂存储与观测
    图 2  请求生命周期：九步里每一步失败会怎样（含流式分支）
    图 3  审计三级降级与限流账本：两条互不影响的持久化通道

口径（与 `docs/00-decisions.md` 一致）：

* 图只画**代码里真实存在的组件与端口**，不画设想中的模块；
  端口取自 `deploy/docker-compose.yml`、`deploy/docker-compose.storage.yml`、
  `deploy/compose.bf16.yml`，服务端口 8080 取自 `scripts/demo.sh`。
* 网关自身不暴露 `/metrics`——Prometheus 抓的是 vLLM 与 DCGM，图上照实画。
* 每次出图都确定性重绘（无随机数、无时间戳），便于 diff。

只用 matplotlib（不引入 graphviz），因为项目质量门里已经有它（出图那一步）。
"""

from __future__ import annotations

import argparse
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # 必须在 pyplot 之前

import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch  # noqa: E402

# ---------------------------------------------------------------- 画布与配色

INK = "#111827"        # 主文字
MUTED = "#6B7280"      # 次要文字
LINE = "#D1D5DB"       # 边框
SURFACE = "#F9FAFB"    # 面板底色
ACCENT = "#1D4ED8"     # 主链路
ACCENT_SOFT = "#DBEAFE"
WARN = "#B45309"       # 降级 / 注意
WARN_SOFT = "#FEF3C7"
DANGER = "#B91C1C"     # fail-closed / 错误
DANGER_SOFT = "#FEE2E2"
OK = "#047857"         # 通过
OK_SOFT = "#D1FAE5"

CJK_FONTS = (
    "Microsoft YaHei",
    "SimHei",
    "Noto Sans CJK SC",
    "Source Han Sans SC",
    "WenQuanYi Zen Hei",
    "PingFang SC",
)

FIG_SIZE = (16.0, 9.6)
DPI = 144

PNG_OVERVIEW = "architecture-overview.png"
PNG_LIFECYCLE = "request-lifecycle.png"
PNG_DURABILITY = "audit-durability.png"


def _setup_fonts() -> str:
    """挑一个能显示中文的字体，返回实际用到的族名。"""
    from matplotlib import font_manager

    available = {font.name for font in font_manager.fontManager.ttflist}
    picked = next((name for name in CJK_FONTS if name in available), "")
    plt.rcParams["font.sans-serif"] = [picked] if picked else ["DejaVu Sans"]
    plt.rcParams["font.family"] = "sans-serif"
    plt.rcParams["axes.unicode_minus"] = False
    return picked or "DejaVu Sans"


def _canvas(title: str, subtitle: str, *, xlim: float, ylim: float):
    fig, ax = plt.subplots(figsize=FIG_SIZE, dpi=DPI)
    ax.set_xlim(0, xlim)
    ax.set_ylim(0, ylim)
    ax.axis("off")
    fig.patch.set_facecolor("white")
    ax.text(0.0, ylim - 3.0, title, fontsize=15, weight="bold", color=INK)
    ax.text(0.0, ylim - 7.4, subtitle, fontsize=9, color=MUTED)
    return fig, ax


def _box(
    ax,
    x: float,
    y: float,
    w: float,
    h: float,
    title: str,
    body: str = "",
    *,
    face: str = SURFACE,
    edge: str = LINE,
    title_size: float = 10.0,
    body_size: float = 8.0,
    bold: bool = True,
):
    ax.add_patch(
        FancyBboxPatch(
            (x, y),
            w,
            h,
            boxstyle="round,pad=0.0,rounding_size=1.2",
            linewidth=1.0,
            edgecolor=edge,
            facecolor=face,
            zorder=2,
        )
    )
    if body:
        ax.text(
            x + w / 2,
            y + h / 2 + h / 6,
            title,
            ha="center",
            va="center",
            fontsize=title_size,
            color=INK,
            weight="bold" if bold else "normal",
            zorder=3,
        )
        ax.text(
            x + w / 2,
            y + h / 2 - h / 6,
            body,
            ha="center",
            va="center",
            fontsize=body_size,
            color=MUTED,
            linespacing=1.4,
            zorder=3,
        )
    else:
        ax.text(
            x + w / 2,
            y + h / 2,
            title,
            ha="center",
            va="center",
            fontsize=title_size,
            color=INK,
            weight="bold" if bold else "normal",
            zorder=3,
        )


def _arrow(ax, start, end, *, color: str = ACCENT, width: float = 1.1, style: str = "-", rad: float = 0.0):
    ax.add_patch(
        FancyArrowPatch(
            start,
            end,
            arrowstyle="-|>,head_length=5,head_width=2.6",
            mutation_scale=1.0,
            linewidth=width,
            linestyle=style,
            color=color,
            connectionstyle=f"arc3,rad={rad}",
            shrinkA=2.0,
            shrinkB=2.0,
            zorder=1,
        )
    )


def _tag(ax, x: float, y: float, text: str, *, color: str = MUTED, size: float = 7.6, weight: str = "normal"):
    ax.text(x, y, text, fontsize=size, color=color, weight=weight, zorder=4)


# ---------------------------------------------------------------- 图 1：总览


def draw_overview(out_path: Path) -> Path:
    fig, ax = _canvas(
        "图 1  系统架构总览：一个可部署单元 + 三条旁挂通道",
        "依据：gateway/main.py（九步编排）、deploy/docker-compose.yml（端口与服务）、"
        "deploy/prometheus/prometheus.yml（抓取目标）",
        xlim=160,
        ylim=100,
    )

    # 客户端列
    _box(ax, 1.5, 76, 26, 10, "浏览器 / OpenAI SDK", "POST /v1/chat/completions")
    _box(ax, 1.5, 61, 26, 10, "批量脚本 / 内部系统", "X-API-Key（长期钥匙）")
    _box(ax, 1.5, 46, 26, 10, "压测客户端", "bench/client（SSE 半包与断流）")
    _tag(ax, 1.5, 40.4, "三入口同一契约：成功 OpenAI 形状 / 错误四字段", size=7.4)

    # 网关面板
    ax.add_patch(
        FancyBboxPatch(
            (31.5, 20.5),
            73.0,
            70.0,
            boxstyle="round,pad=0.0,rounding_size=1.6",
            linewidth=1.4,
            edgecolor=ACCENT,
            facecolor="#FFFFFF",
            zorder=1,
        )
    )
    ax.text(34.0, 88.2, "网关 gateway/ · 唯一可部署单元（FastAPI + uvicorn，:8080）", fontsize=11, weight="bold", color=INK)
    ax.text(
        34.0,
        85.4,
        "九步顺序见 图 2；每步失败都不留「看起来成功」的返回",
        fontsize=8.2,
        color=MUTED,
    )

    stages_left = [
        ("① 认证", "JWT HS256 / X-API-Key\n→ Claims(sub, role, via)"),
        ("② 授权", "RBAC 4 角色 × 7 权限\n缺权限 → 403"),
        ("③ 限流", "双额度：请求数 + token\n先扣后补（失败退量）"),
        ("④ 输入过滤", "禁词拦截 → 400\nPII 脱敏 → 改写后再发上游"),
        ("⑤ 路由", "规则表 → 回退阈值 → 权重\n决定 awq / bf16"),
    ]
    stages_right = [
        ("⑥ 上游调用", "httpx，120s 超时\n流式走 client.stream"),
        ("⑦ 输出过滤", "整段：命中换 BLOCKED_REPLY\n流式：holdback + marker"),
        ("⑧ 审计", "哈希链一行\n写不进 → 503（fail-closed）"),
        ("⑨ 计费 · 用量", "微元整数结算\n用量真值优先，估算兜底"),
    ]

    for index, (title, body) in enumerate(stages_left):
        y = 74.0 - index * 11.4
        _box(ax, 34.5, y, 31.0, 9.4, title, body, face=ACCENT_SOFT, edge="#93C5FD", title_size=10.5, body_size=8.0)
    for index, (title, body) in enumerate(stages_right):
        y = 74.0 - index * 11.4
        _box(ax, 69.5, y, 31.0, 9.4, title, body, face=ACCENT_SOFT, edge="#93C5FD", title_size=10.5, body_size=8.0)

    # 左侧三条入线接到 ①
    for start_y in (81.0, 66.0, 51.0):
        _arrow(ax, (27.8, start_y), (34.3, 78.6), color=ACCENT, width=1.0, rad=0.05)

    # 三个旁注徽章：面板右侧竖排（面板内放不下，宁可外挂也不压字）
    for index, (text, face, edge) in enumerate(
        [
            ("双凭证\nBearer / X-API-Key", ACCENT_SOFT, "#93C5FD"),
            ("流式 holdback\n[content_filtered]", WARN_SOFT, "#FCD34D"),
            ("审计 fail-closed\n写不进 → 503", DANGER_SOFT, "#FCA5A5"),
        ]
    ):
        y = 78.0 - index * 13.0
        _box(ax, 103.2, y, 17.6, 10.4, text, "", face=face, edge=edge, title_size=8.6)

    # 上游列
    _box(ax, 124.0, 74.0, 34.0, 11.0, "vllm-awq（主实验）", "Qwen2.5-32B-Instruct-AWQ · :8000\n64 层 · max-model-len 8192", face=OK_SOFT, edge="#6EE7B7")
    _box(ax, 124.0, 58.0, 34.0, 11.0, "vllm-bf16（对照）", "TP=2 · bfloat16 · :8001\nmax-model-len 4096", face=OK_SOFT, edge="#6EE7B7")
    _box(ax, 124.0, 42.0, 34.0, 11.0, "fake_upstream（演示）", "aiohttp · :8100 / :8101\n逐字出流，不需要 GPU", face=WARN_SOFT, edge="#FCD34D")
    _box(ax, 124.0, 26.0, 34.0, 11.0, "离线权重", "deploy/offline/import.sh\nsha256 四道关 → /models", face=SURFACE, edge=LINE)
    _arrow(ax, (101.0, 72.0), (123.6, 78.0), color=ACCENT, width=1.2)

    # 底部基础设施通道（标题已经写在副标题里，这一行只放箭头与短标签，避免压字）
    infra = [
        ("PostgreSQL :5432", "审计哈希链主介质\nexport 三件套 + 游标", OK_SOFT, "#6EE7B7"),
        ("Redis :6379", "三级降级里的一级\n+ 跨副本限流账本", OK_SOFT, "#6EE7B7"),
        ("本地 JSONL spool", "第三级待补台账\n锁目录必须在本地盘", WARN_SOFT, "#FCD34D"),
        ("Prometheus :9090", "抓 vLLM / DCGM\n网关自身不暴露 /metrics", SURFACE, LINE),
        ("Grafana :3000", "四块看板\nTTFT / TPOT / KV / 命中率", SURFACE, LINE),
        ("DCGM :9400", "GPU 显存与利用率\n显存拐点就是 KV 拐点", SURFACE, LINE),
    ]
    for index, (title, body, face, edge) in enumerate(infra):
        _box(ax, 1.5 + index * 26.4, 2.0, 25.0, 11.2, title, body, face=face, edge=edge, title_size=9.0, body_size=7.4)
    _arrow(ax, (40.4, 20.3), (40.4, 13.6), color=ACCENT, width=1.1, style="--")
    _tag(ax, 35.2, 16.0, "③", size=8.4, color=ACCENT, weight="bold")
    _tag(ax, 41.4, 16.0, "限流账本 → Redis", size=7.6, color=ACCENT)
    _arrow(ax, (66.6, 20.3), (66.6, 13.6), color=DANGER, width=1.1, style="--")
    _tag(ax, 67.6, 16.0, "⑧ 审计三级：PG → Redis → spool（详见图 3）", size=7.6, color=DANGER)
    _arrow(ax, (141.0, 26.0), (141.0, 20.0), color=MUTED, width=0.9, style=":")
    _tag(ax, 142.0, 22.4, "Prometheus 抓取", size=7.2, color=MUTED)

    fig.savefig(out_path, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out_path


# ---------------------------------------------------------------- 图 2：请求链路


def draw_lifecycle(out_path: Path) -> Path:
    fig, ax = _canvas(
        "图 2  请求生命周期：每一步的失败会变成什么",
        "依据：gateway/main.py（chat 端点与 _prepare_chat / _chat_once / _stream_chat）、gateway/contract.py（错误体与响应头）",
        xlim=160,
        ylim=100,
    )

    steps = [
        ("① 认证 current_claims", "Authorization: Bearer <JWT> 或 X-API-Key；两路都给时只认 Bearer"),
        ("② 授权 require_perm", "RBAC 矩阵：admin 全权；auditor 只读台账；tenant 只能推理 + 读自己的用量"),
        ("③ 限流 limit.reserve", "双额度先扣后补：请求数 + token；流式在首包前就扣，失败退量"),
        ("④ 输入过滤 filter.check", "禁词命中 → 400 并记一条 blocked_input；PII → 脱敏后放行"),
        ("⑤ 路由 router.plan", "端点表 → 双条件回退（失败率 + 额度）→ 权重分流（awq / bf16）"),
        ("⑥ 上游 upstream", "httpx 120s；非流式拿整包，流式拿 SSE 逐帧"),
        ("⑦ 输出过滤", "整段命中 → 200 + BLOCKED_REPLY（不装成功）；流式按 holdback 放行"),
        ("⑧ 审计 audit.append", "哈希链一行，先落账后返回；写不进 → 503 fail-closed"),
        ("⑨ 计费 / 用量", "微元整数结算 + 用量三态；结果落响应头与 body"),
    ]

    for index, (title, body) in enumerate(steps):
        y = 84.0 - index * 8.9
        _box(ax, 4.0, y, 52.0, 7.4, title, body, face=ACCENT_SOFT, edge="#93C5FD", title_size=9.6, body_size=7.4)
        if index < len(steps) - 1:
            _arrow(ax, (30.0, y), (30.0, y - 1.5), color=ACCENT, width=1.0)

    # 每个分支必须贴着它真正对应的那一步（写死 y 值会错位，所以按下标算）
    branches = [
        (0, "401 / 403", "错误体四字段\nmessage · type · code · param", DANGER_SOFT, "#FCA5A5"),
        (2, "429 + Retry-After", "额度用尽：请求额度或 token 额度\n退补按凭据号，不按内容", WARN_SOFT, "#FCD34D"),
        (3, "400 blocked_input", "记一条审计（verdict=blocked_input）\n上游一次都不发", DANGER_SOFT, "#FCA5A5"),
        (4, "route_reason", "X-Gateway-Route 头\n说明「为什么是这个端点」", ACCENT_SOFT, "#93C5FD"),
        (5, "502 upstream_failed", "超时 / 连接重置 / 首包即失败\n全额退款，审计照记", DANGER_SOFT, "#FCA5A5"),
        (6, "200 + 换内容", "filter=blocked_output：\n不把违规文本交给用户", WARN_SOFT, "#FCD34D"),
        (7, "503 fail-closed", "台账写不进 → 请求中止\n宁可不答，也不留无账之答", DANGER_SOFT, "#FCA5A5"),
    ]
    for (step_index, code, note, face, edge) in branches:
        y = 84.0 - step_index * 8.9 + 0.2
        _box(ax, 68.0, y, 40.0, 7.0, code, note, face=face, edge=edge, title_size=9.6, body_size=7.2)
        _arrow(ax, (56.4, y + 3.5), (67.6, y + 3.5), color=edge, width=0.9, style=":")

    # 流式分支单独一条竖带
    ax.add_patch(
        FancyBboxPatch(
            (112.0, 30.0),
            46.0,
            58.0,
            boxstyle="round,pad=0.0,rounding_size=1.4",
            linewidth=1.2,
            edgecolor=WARN,
            facecolor="#FFFDF5",
            zorder=1,
        )
    )
    ax.text(114.4, 86.6, "流式（stream=true）的分叉", fontsize=10.5, weight="bold", color=WARN, va="top")
    ax.text(
        114.4,
        82.6,
        "开流先写 chat.stream.open，失败即 503，\n一个字节都不发；收流补记 chat.stream.close",
        fontsize=8.0,
        color=INK,
        linespacing=1.55,
        va="top",
    )
    flow = [
        ("上游 chunk", "delta.content 逐帧到达"),
        ("StreamGuard.feed", "命中的话在第 36 个字处停"),
        ("只发 holdback 前缀", "用户看到 head + [content_filtered]"),
        ("finish_reason", "content_filter（不是 stop）"),
        ("断流 / 客户端取消", "独立任务补记 status=499"),
    ]
    for index, (title, body) in enumerate(flow):
        y = 66.6 - index * 8.6
        _box(ax, 114.4, y, 42.0, 6.8, title, body, face=WARN_SOFT, edge="#FCD34D", title_size=9.2, body_size=7.2)
        if index < len(flow) - 1:
            _arrow(ax, (135.0, y), (135.0, y - 1.8), color=WARN, width=0.9)

    _tag(ax, 4.0, 5.0, "注：④ 的 400 与 ⑦ 的 200 是刻意不对称——输入被拦时上游不该收到脏数据，", size=8.0)
    _tag(ax, 4.0, 2.8, "输出被拦时字节已经花掉了，所以回 200 但换内容，并在审计里记 blocked_output。", size=8.0)

    fig.savefig(out_path, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out_path


# ---------------------------------------------------------------- 图 3：审计与限流


def draw_durability(out_path: Path) -> Path:
    fig, ax = _canvas(
        "图 3  两条独立持久化通道：审计三级降级 · 限流双账本",
        "依据：gateway/audit/store.py（三级链）、gateway/audit/spool.py（锁与目录）、"
        "gateway/limit/redis_limiter.py（Lua 分桶）、docs/00-decisions.md（E11、E19–E21）",
        xlim=160,
        ylim=100,
    )

    # ---- 左：审计
    ax.text(2.0, 88.4, "A · 审计台账：任一级成功即返回；全失败 = 503", fontsize=11.5, weight="bold", color=INK, va="top")
    _box(ax, 2.0, 78.0, 44.0, 8.0, "⑧ 审计入口 audit.append", "先算这一行的哈希，再落介质", face=DANGER_SOFT, edge="#FCA5A5", title_size=9.6, body_size=7.6)
    levels = [
        ("① PostgreSQL（主）", "哈希链逐行：prev_hash + 规范 JSON\n台账权限 REVOKE UPDATE, DELETE", OK_SOFT, "#6EE7B7", 64.0),
        ("② Redis Stream（次）", "投递队列，worker 单消费者补录\n这一级失败继续退到第三级", WARN_SOFT, "#FCD34D", 53.0),
        ("③ 本地 JSONL spool", "排他锁目录必须本地盘；锁名 =\n数据目录绝对路径 sha256 前 16 位", WARN_SOFT, "#FCD34D", 42.0),
    ]
    for title, body, face, edge, y in levels:
        _box(ax, 2.0, y, 44.0, 8.0, title, body, face=face, edge=edge, title_size=9.6, body_size=7.4)
    _arrow(ax, (24.0, 78.0), (24.0, 72.2), color=ACCENT, width=1.1)
    _tag(ax, 25.2, 74.6, "失败才降级；成功即返回 200", size=7.4, color=ACCENT)
    _arrow(ax, (24.0, 64.0), (24.0, 61.2), color=ACCENT, width=1.1, style="--")
    _arrow(ax, (24.0, 53.0), (24.0, 50.2), color=ACCENT, width=1.1, style="--")
    _box(ax, 2.0, 30.0, 44.0, 9.0, "三级全失败 → 503", "错误体 message / type / code / param\n「审计不可用，请求已中止（fail-closed）」", face=DANGER_SOFT, edge="#FCA5A5", title_size=9.8, body_size=7.4)
    _arrow(ax, (24.0, 42.0), (24.0, 39.2), color=DANGER, width=1.1)

    # 审计后处理
    _tag(ax, 2.0, 26.6, "事后三件套（离线、只读、可独立复算）", size=8.6, weight="bold")
    post = [
        ("audit_verify", "逐行复算，报首个坏行号\n换介质不改语义", 2.0),
        ("audit_export", "CSV / JSONL / 增量游标\n导出件不依赖本项目代码", 23.0),
        ("audit_worker", "--once 或 --interval\n补录队列，失败再退 spool", 44.0),
    ]
    for title, body, x in post:
        _box(ax, x, 15.0, 20.0, 10.0, title, body, face=SURFACE, edge=LINE, title_size=9.2, body_size=7.2)

    # ---- 右：限流
    ax.text(66.0, 88.4, "B · 限流账本：两个实现，一套语义", fontsize=11.5, weight="bold", color=INK, va="top")
    _box(ax, 66.0, 78.0, 46.0, 9.0, "限流入口 limit.reserve", "额度 = 请求数（更准）+ token（估算）\n两把尺子任一不足 → 429", face=ACCENT_SOFT, edge="#93C5FD", title_size=9.6, body_size=7.4)
    _box(ax, 66.0, 62.0, 46.0, 11.0, "A · 进程内 limiter.py", "一个进程一个字典即可\n单机部署 / 单测默认走这里", face=SURFACE, edge=LINE, title_size=9.4, body_size=7.4)
    _box(ax, 66.0, 46.0, 46.0, 11.0, "B · 共享账本 redis_limiter.py", "Lua：HINCRBY 1 秒分桶，原子判额度\n多副本共用一个 Redis，副本漂移不掉额度", face=OK_SOFT, edge="#6EE7B7", title_size=9.4, body_size=7.4)
    _arrow(ax, (89.0, 78.0), (89.0, 73.2), color=ACCENT, width=1.0, style="--")
    _arrow(ax, (89.0, 62.0), (89.0, 57.2), color=ACCENT, width=1.0)
    _box(ax, 66.0, 31.0, 46.0, 11.0, "失败退补", "非流式：上游失败即退\n流式：首包前全退；中途断流按已发字节折算\n凭据号唯一，重复退补只生效一次", face=WARN_SOFT, edge="#FCD34D", title_size=9.4, body_size=7.2)
    _arrow(ax, (89.0, 46.0), (89.0, 42.2), color=WARN, width=1.0)
    _box(ax, 66.0, 15.0, 46.0, 11.0, "两套语义必须一致（台账 E11 / E20）", "键 = 角色 + 凭据 + 端点；窗口 1 s；\n退补用凭据号；429 带 Retry-After 与剩余额度", face=SURFACE, edge=LINE, title_size=9.4, body_size=7.2)
    _arrow(ax, (89.0, 31.0), (89.0, 26.2), color=WARN, width=1.0, style="--")

    _tag(ax, 2.0, 9.4, "两条通道互不依赖：审计要好的是「一行都不丢」，限流要好的是「一份额度不多给」。", size=8.4)
    _tag(ax, 2.0, 6.4, "把两者塞进同一次 Redis 调用，就会变成「Redis 抖动 = 既丢账又丢额度」。", size=8.4)

    fig.savefig(out_path, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out_path


def render_all(out_dir: Path) -> dict:
    # 字体必须在画之前设好：main() 调过一次，但直接调 render_all（测试/别的脚本）也要生效，
    # 否则 rcParams 还是默认 DejaVu，中文会变成方块（还刷一屏 missing glyph 警告）。
    _setup_fonts()
    out_dir.mkdir(parents=True, exist_ok=True)
    return {
        PNG_OVERVIEW: draw_overview(out_dir / PNG_OVERVIEW),
        PNG_LIFECYCLE: draw_lifecycle(out_dir / PNG_LIFECYCLE),
        PNG_DURABILITY: draw_durability(out_dir / PNG_DURABILITY),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="把系统架构渲染成 PNG（确定性，可重复出图）")
    parser.add_argument("--out", default="docs/figures", help="输出目录，默认 docs/figures")
    args = parser.parse_args(argv)

    font = _setup_fonts()
    paths = render_all(Path(args.out))
    print(f"[architecture] 中文字体：{font}")
    for name, path in paths.items():
        print(f"[architecture] {name}  {path.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
