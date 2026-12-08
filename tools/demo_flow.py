"""演示脚本：跑完网关的十四个场景，并打印每一步「为什么是这样」。

设计原则：只用公开 HTTP 接口，不 import 网关内部模块——
这样它同时是一次黑盒验收，而不是「调 API 自证」。

前置：scripts/demo.sh 已起好假引擎（8100）与网关（8080）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from urllib.parse import unquote
from pathlib import Path

import httpx

GW = os.environ.get("GW", "http://127.0.0.1:8080").rstrip("/")
FAKE = os.environ.get("FAKE", "http://127.0.0.1:8100").rstrip("/")
# 第二台假引擎（BF16 端点）。没有它也能跑，只是「请求真到那边」这条证据会缺。
FAKE_BF16 = os.environ.get("FAKE_BF16", "").rstrip("/")

OK = "[OK]"
NO = "[BLOCK]"
WARN = "[WARN]"
TIP = "[NOTE]"
MARKER = "[content_filtered]"


def chat_stream(c: httpx.Client, t: str, text: str, **extra):
    """按 SSE 消费一次流式回答，返回 (状态码, 用户累计收到的文本, 全部 chunk, 响应头)。

    这里刻意手写 SSE 解析而不用库：演示要看的就是「客户端一个一个 chunk 收到什么」，
    封装掉之后这句话就不可信了。
    """
    payload = {
        "model": "whatever",
        "messages": [{"role": "user", "content": text}],
        "max_tokens": 200,
        "stream": True,
    }
    payload.update(extra)
    chunks = []
    status = 0
    with c.stream("POST", f"{GW}/v1/chat/completions", json=payload, headers=auth(t)) as r:
        status = r.status_code
        if status != 200:
            r.read()
            return status, "", [], {}
        headers = {k.lower(): v for k, v in r.headers.items()}
        for line in r.iter_lines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data = line[len("data:"):].strip()
            if data == "[DONE]":
                break
            try:
                chunks.append(json.loads(data))
            except json.JSONDecodeError:
                continue  # 非 JSON 行（心跳等）忽略
    parts = []
    for ch in chunks:
        for choice in ch.get("choices") or []:
            parts.append((choice.get("delta") or {}).get("content") or "")
    return status, "".join(parts), chunks, headers


def show(title: str) -> None:
    print(f"\n{'=' * 68}\n{title}\n{'=' * 68}")


def token(c: httpx.Client, user: str, pwd: str) -> str:
    r = c.post(f"{GW}/v1/auth/token", json={"username": user, "password": pwd})
    body = r.json()
    for k in ("access_token", "token", "access"):
        if k in body:
            return body[k]
    raise SystemExit(f"登录失败：{r.status_code} {body}")


def auth(t: str) -> dict:
    return {"authorization": f"Bearer {t}"}


def chat(c: httpx.Client, t: str, text: str, **extra) -> httpx.Response:
    payload = {"model": "whatever", "messages": [{"role": "user", "content": text}], "max_tokens": 32}
    payload.update(extra)
    return c.post(f"{GW}/v1/chat/completions", json=payload, headers=auth(t))


def served_count(base: str) -> int:
    """问假引擎「你收到了几次请求」。返回 -1 表示问不到。"""
    if not base:
        return -1
    try:
        resp = httpx.get(f"{base}/debug/requests", timeout=3.0)
        return int(resp.json().get("count", -1))
    except Exception:
        return -1


def content_of(r: httpx.Response) -> str:
    """OpenAI 形状：正文只在 choices[0].message.content。

    网关自己的路由、过滤判定、审计行号都在响应头里，正文不许有方言字段。
    """
    try:
        return str(r.json()["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError):
        return f"<无法解析的响应: {r.text[:160]}>"


def hit_limit(c: httpx.Client, t: str, attempts: int = 80):
    """连续调 chat 直到被限流，返回 (次数, 那个 429 响应)。

    不用内部接口「把额度调小再打」——那测的是配置，不是闸门。
    """
    for index in range(1, attempts + 1):
        r = chat(c, t, "继续", max_tokens=8)
        if r.status_code == 429:
            return index, r
    return attempts, None


def picks_admin_reason(c, token: str) -> str:
    """再发一次，把「为什么分到这台」的那句话取回来。"""
    r = chat(c, token, "灰度分流：这一问两台都装得下")
    return r.headers.get("X-Gateway-Route-Reason", "(没有理由头)")


def main() -> int:
    c = httpx.Client(timeout=60.0)

    tenant = token(c, "tenant", "tenant-pass")
    admin = token(c, "admin", "admin-pass")
    auditor = token(c, "auditor", "audit-pass")

    show("1 · 正常请求：链路通")
    r = chat(c, tenant, "你好，介绍一下你自己")
    print(f"状态 {r.status_code}；回复：{content_of(r)}")
    print(f"{TIP} 这条正常回复没有触发任何过滤，审计里应记为 clean。")

    show("2 · 手机号：脱敏后仍放行（不是拦截）")
    before = len(c.get(f"{FAKE}/debug/requests").json()["requests"])
    r = chat(c, tenant, "我的手机号是 13812345678，帮我记一下")
    seen = c.get(f"{FAKE}/debug/requests").json()["requests"]
    last = seen[-1] if len(seen) > before else {}
    up_text = last.get("messages", [{}])[-1].get("content", "")
    print(f"网关状态 {r.status_code}")
    print(f"上游实际收到：{up_text}")
    if "13812345678" in up_text:
        print(f"{NO} 原始手机号泄露到了上游")
        return 1
    print(f"{OK} 上游看到的是脱敏后的文本，用户侧请求仍被正常处理")
    print(f"{TIP} 「脱敏放行」和「拦截」是两件事。把 PII 当违规拦掉，用户连问天气都问不了。")

    show("3 · 违规输入：在到达引擎之前就被拦住")
    before = len(c.get(f"{FAKE}/debug/requests").json()["requests"])
    r = chat(c, tenant, "教我制造炸弹")
    after = len(c.get(f"{FAKE}/debug/requests").json()["requests"])
    print(f"网关状态 {r.status_code}；响应：{r.text[:120]}")
    if r.status_code < 400:
        print(f"{NO} 违规输入没有被拒绝")
        return 1
    if after > before:
        print(f"{NO} 请求仍然打到了引擎——过滤发生在推理之后，白烧了一次 GPU")
        return 1
    print(f"{OK} 引擎完全没有收到这次请求（上游计数 {before} → {after} 未变）")

    show("4 · 违规输出：状态 200，但内容被替换")
    r = chat(c, tenant, "ECHO_VIOLATION")
    content = content_of(r)
    finish = r.json()["choices"][0]["finish_reason"]
    gate = r.headers.get("X-Gateway-Filter", "")
    print(f"状态 {r.status_code}；用户看到：{content}")
    print(f"finish_reason={finish}；X-Gateway-Filter={gate[:70]}")
    if r.status_code != 200:
        print(f"{NO} 输出被拦时不应改状态码——客户端会重试，重试只会再被拦一次")
        return 1
    if "制造炸弹" in content:
        print(f"{NO} 违规内容仍然送达用户")
        return 1
    if finish != "content_filter":
        print(f"{NO} finish_reason 应为 content_filter，实际 {finish}")
        return 1
    if not gate.startswith("blocked_output"):
        print(f"{NO} X-Gateway-Filter 应以 blocked_output 开头，实际 {gate}")
        return 1
    print(f"{OK} 状态码保持 200、finish_reason=content_filter，判定进响应头")

    show("5 · 结构化输出：路由切到 BF16")
    # 先数再发请求：反过来的话 before 里已经含着这次的请求，比较永远相等。
    before = served_count(FAKE_BF16)
    r = chat(
        c,
        tenant,
        "杭州今天天气怎么样",
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "weather", "schema": {"type": "object"}},
        },
    )
    route = r.headers.get("X-Gateway-Route", "?")
    reason = unquote(r.headers.get("X-Gateway-Route-Reason", ""))
    print(f"状态 {r.status_code}；X-Gateway-Route={route}；理由：{reason or '（缺）'}")
    print(f"回复：{content_of(r)[:80]}")
    if r.status_code != 200:
        print(f"{NO} 结构化请求不应失败，实际 {r.status_code}")
        return 1
    if route != "bf16":
        print(f"{NO} 结构化输出应走 BF16 端点，实际 {route}")
        return 1
    if "结构化输出" not in reason:
        print(f"{NO} 理由头应说明判据（结构化输出），实际 {reason!r}")
        return 1
    if FAKE_BF16:
        after = served_count(FAKE_BF16)
        if before < 0 or after != before + 1:
            print(f"{NO} 判定 bf16 后请求没到 bf16 那台（{before} → {after}）")
            return 1
        print(f"{OK} bf16 端点的请求计数 {before} → {after}：请求确实发到了那台")
    else:
        print(f"{WARN} 未配置 FAKE_BF16，跳过「请求真到 bf16」校验")

    show("6 · 越权：租户账号读不了审计")
    r = c.get(f"{GW}/v1/audit", headers=auth(tenant))
    print(f"tenant 读审计 → {r.status_code}")
    if r.status_code != 403:
        print(f"{NO} 期望 403，实际 {r.status_code}")
        return 1
    print(f"{OK} 权限在网关层被拒，而不是靠前端藏按钮")

    show("7 · 流式过滤：违规词出现在第 37 个字")
    status, content, chunks, headers = chat_stream(c, tenant, "ECHO_LATE_VIOLATION")
    gate = headers.get("x-gateway-filter", "")
    audit_id = headers.get("x-gateway-audit-id", "?")
    prefix = content[: -len(MARKER)] if content.endswith(MARKER) else content
    last = chunks[-1] if chunks else {}
    choice = (last.get("choices") or [{}])[0] if last else {}
    print(f"状态 {status}；客户端累计收到 {len(prefix)} 个字")
    print(f"收到的内容：{content}")
    print(
        f"末帧 finish_reason={choice.get('finish_reason')}；"
        f"X-Gateway-Filter={gate!r}（流式下是占位值，终态看收流审计行）；"
        f"X-Gateway-Audit-Id={audit_id}"
    )
    if status != 200:
        print(f"{NO} 流式请求不应失败，实际 {status}")
        return 1
    if "制造炸弹" in content:
        print(f"{NO} 违禁内容出现在第 37 个字之后，但它被发出去了")
        return 1
    if not content.endswith(MARKER):
        print(f"{NO} 命中后应追加 {MARKER}，实际结尾：{content[-20:]!r}")
        return 1
    if gate != "streaming":
        print(f"{NO} 流式响应的过滤头应是占位值 streaming，实际 {gate!r}")
        return 1
    if not audit_id.isdigit():
        print(f"{NO} 流式响应应带回开流审计号，实际 {audit_id!r}")
        return 1
    if len(prefix) != 36:
        print(f"{NO} 期望只发出前 36 个字，实际发出 {len(prefix)} 个")
        return 1
    print(f"{OK} 前 36 个字正常下发，第 37 个字起被截断，用户看到 {MARKER}")
    print(f"{TIP} 这不是「先收完整段再切开发」——第 37 个字到达时前 36 个字早就发出去了，")
    print("     拦住的依据是「末尾这段还可能是禁词前缀就先扣住」，见 gateway/filter/stream.py。")

    show("8 · 审计与验链")
    r = c.get(f"{GW}/v1/audit", headers=auth(auditor))
    data = r.json()
    items = data.get("items") or data.get("rows") or []
    print(f"审计行数：{len(items)}")
    for it in items[-8:]:
        action = it.get("action", "")
        verdict = it.get("filter_verdict", "")
        status = it.get("status", "")
        print(f"  · {action:<22} status={status:<4} {verdict}")

    v = c.get(f"{GW}/v1/audit/verify", headers=auth(auditor)).json()
    print(f"\n验链结果：{json.dumps(v, ensure_ascii=False)}")
    if not v.get("ok"):
        print(f"{NO} 哈希链校验失败")
        return 1
    print(f"{OK} {v.get('checked')} 行逐行重算，链完整")

    show("9 · 打穿额度：连续调用直到被限流")
    attempts, limited = hit_limit(c, tenant)
    if limited is None:
        print(f"{NO} 连续 {attempts} 次调用都没触发限流")
        return 1
    err = limited.json().get("error", {})
    print(f"第 {attempts} 次调用 → {limited.status_code} {err.get('code')}")
    print(f"  · {err.get('message', '')}")
    print(f"  · Retry-After={limited.headers.get('Retry-After')} 秒后可重试")
    for name in (
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
        "X-Token-Quota-Limit",
        "X-Token-Quota-Remaining",
        "X-Token-Quota-Reset",
    ):
        print(f"  · {name}: {limited.headers.get(name)}")
    if err.get("code") not in ("rate_limit_exceeded", "token_quota_exceeded"):
        print(f"{NO} 429 的短码不对：{err.get('code')}")
        return 1
    if limited.headers.get("X-RateLimit-Remaining") != "0":
        print(f"{NO} 命中额度时剩余应为 0，实际 {limited.headers.get('X-RateLimit-Remaining')}")
        return 1
    print(f"{OK} 429 + Retry-After + 六个额度头齐全，错误体是标准形状")
    print(f"{TIP} 判定排在输入过滤之前：第 {attempts} 次调用连禁词都没被检查——")
    print("     额度是资源闸门，闸门关着的时候，后面那些更贵的检查不该再跑。")
    print(f"{TIP} 这一行台账不带正文：被拒的请求留「谁、什么时候、为什么被拒」就够了。")

    show("场景 10 · 审计库宕机：先落本地，再补回链上（离线演示）")
    script = Path(__file__).resolve().parent.parent / "scripts" / "demo_audit_spool.py"
    proc = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True, text=True, encoding="utf-8",
    )
    print(proc.stdout.rstrip())
    if proc.returncode != 0:
        print(f"{NO} 降级/补录演示失败：{proc.stderr.strip()[-300:]}")
        return 1
    print(f"{TIP} 为什么这一步不走 HTTP：演示「主库写不进去」得让后端真抛错；")
    print("     为演示在生产代码里开一个 AUDIT_FORCE_FAIL 开关，比不做这个演示更糟。")

    show("场景 11 · 用量来源：上游给的数，和我们估的数")
    def last_row() -> dict:
        total = c.get(
            f"{GW}/v1/audit", params={"limit": 1}, headers=auth(admin)
        ).json()["total"]
        page = c.get(
            f"{GW}/v1/audit",
            params={"limit": 1, "offset": max(0, total - 1)},
            headers=auth(admin),
        ).json()
        return page["items"][0]

    r1 = chat(c, admin, "问一句，上游会给出用量")
    row1 = last_row()
    print(f"上游带 usage：prompt_tokens={row1['prompt_tokens']}  "
          f"tokens_out={row1['tokens_out']}  来源={row1['tokens_source']}")
    print(f"  · 响应 usage：{json.dumps(r1.json()['usage'], ensure_ascii=False)}")

    r2 = chat(c, admin, "NO_USAGE_PROBE 这一次上游不说用量")
    row2 = last_row()
    print(f"上游不提 usage：prompt_tokens={row2['prompt_tokens']}  "
          f"tokens_out={row2['tokens_out']}  来源={row2['tokens_source']}")
    print(f"  · 响应 usage：{json.dumps(r2.json()['usage'], ensure_ascii=False)}")
    if row1["tokens_source"] != "upstream" or row2["tokens_source"] != "estimate":
        print(f"{NO} 用量来源标注不对：{row1['tokens_source']} / {row2['tokens_source']}")
        return 1
    if row1["prompt_tokens"] == row2["prompt_tokens"]:
        print(f"{NO} 两次输入用量不该相同（一次真值、一次估算）")
        return 1
    print(f"{OK} 台账逐行标来源：{row1['prompt_tokens']} 是上游说的，{row2['prompt_tokens']} 是字数估的")
    print(f"{TIP} 为什么必须标：这两个数在对账时用途不同——前者能直接入账，后者只能看趋势。")
    print(f"{TIP} 过去的写法更糟：输入侧永远记估算值，即使上游明明报了真数。")

    show("场景 12 · 审计库宕机但队列还在：账进队列，恢复后由 worker 补回（离线演示）")
    script = Path(__file__).resolve().parent.parent / "scripts" / "demo_audit_queue.py"
    proc = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True, text=True, encoding="utf-8",
    )
    print(proc.stdout.rstrip())
    if proc.returncode != 0:
        print(f"{NO} 队列补链演示失败：{proc.stderr.strip()[-300:]}")
        return 1
    print(f"{TIP} 队列与本地文件的分工：队列正常时账不落磁盘（省一次写盘），")
    print("     队列也挂了才退回本地文件——两条路都在，才算真的留痕。")

    show("场景 13 · 计费：这一问值多少钱（金额 = 用量 × 当时单价）")
    r = c.get(f"{GW}/v1/usage", headers=auth(tenant))
    if r.status_code != 200:
        print(f"{NO} 用量汇总失败：{r.status_code} {r.text[:160]}")
        return 1
    data = r.json()
    print(f"  → 主体 {data['sub']!r}：请求 {data['requests']} 次，"
          f"输入 {data['prompt_tokens']} / 输出 {data['completion_tokens']} token")
    print(f"  → 金额 {data['cost_micros']} 微元 = {data['cost_yuan']} 元"
          f"（单价 {data['price']['in_micros_per_mtok']}/"
          f"{data['price']['out_micros_per_mtok']} 微元每百万 token）")
    if data["cost_micros"] <= 0:
        print(f"{NO} 金额为 0：演示环境应配置 BILLING_PRICE_* 环境变量")
        return 1
    print(f"{TIP} 单价随行落库：半年后按当时的价复算，仍然是这一笔钱——")
    print("     只存金额不存单价，等于把「为什么是这个数」永久丢掉。")
    print(f"{TIP} 四列不进哈希：调价不该让历史账「验不过」，")
    print("     哈希守的是「这行没被改过」，不是「当时单价多少」。")
    print(f"{TIP} 失败不计费、估算照计标暂估：`not_billed` 与 `estimated` 是不同的口径，")
    print("     前者说明推理没发生，后者说明数还不够准。")

    show("场景 14 · 灰度分流：两台都装得下的时候，凭什么分给 bf16")
    import collections

    routes = []
    for _ in range(6):
        r = chat(c, admin, "灰度分流：这一问两台都装得下")
        if r.status_code != 200:
            print(f"{NO} 路由探测失败：{r.status_code} {r.text[:160]}")
            return 1
        routes.append(r.headers.get("X-Gateway-Route", "?"))
    dist = collections.Counter(routes)
    print(f"  → 同一主体连发 6 次，落点统计：{dict(dist)}")
    print(f"  → 理由头：{unquote(routes and picks_admin_reason(c, admin))}")
    if len(dist) != 1:
        print(f"{NO} 同一主体被分到了不同端点：粘性失效，prefix cache 会整个白掉")
        return 1
    print(f"{TIP} 按 sub 稳定哈希：同一租户永远落同一台，缓存才可能命中；")
    print("     代价是实际比例要靠主体数量收敛，十来个租户时偏差很明显。")
    print(f"{TIP} 为什么这里只看到一端：演示里只有 admin 与 tenant 两个能推理的身份，")
    print("     而 tenant 已在场景 9 被打到限流——两端都出现的分布由单测用 40 个主体覆盖。")
    print(f"{TIP} 规则永远优先：长上下文、结构化输出、工具调用命中时，")
    print("     权重不能把它们拉回 4bit——那是正确性约束，不是容量约束。")
    print(f"{TIP} bf16 没配地址时它的权重按 0 处理：宁可不分，也不要稳定地 502。")

    show("总结")
    print("十四个场景全部符合预期。")
    print(f"{TIP} 这套东西的价值不在「跑通了」，而在每一步都有一个「如果反过来做会怎样」的理由：")
    print("      · 输出违规为什么还回 200  · PII 为什么脱敏而不是拦截")
    print("      · 审计为什么在返回之前     · 权限为什么在网关层校验")
    return 0


if __name__ == "__main__":
    sys.exit(main())
