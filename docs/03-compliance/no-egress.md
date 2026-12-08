# 不出域证据（no-egress）

## 这份文档证明什么

「本地部署」不等于「数据不出域」。出域有三条通道，任何一条没堵上，架构图上写的「全内网」就是假的：

| 通道 | 触发时刻 | 典型表现 |
|---|---|---|
| **权重与配置拉取** | 每次启动 | HuggingFace 拉 tokenizer/config；`revision: main` 会在你不知情时换成新版 |
| **遥测 / 用量统计** | 启动与周期性 | 引擎给上游发 usage stats；框架给自家端点发崩溃或指标 |
| **依赖安装与镜像拉取** | 部署、升级 | `pip install`、`docker pull`、`hf download` 都发生在外网 |

这份文档给的是**可核查的证据**，不是承诺：每一条都能在目标机上用一条命令复算。
凡是本仓库能实跑的部分（回环地址、环境变量、启动参数），片段是实采的；
凡是需要 GPU 主机、抓包权限的部分，只给命令与判据，并明确标注「本仓无该主机，未代填」。

---

## 证据 A · 启动参数（权重只从本地路径读）

```yaml
# deploy/docker-compose.yml:20
HF_HUB_OFFLINE: "1"               # E8：不出域，权重必须预先离线落地
```

```bash
# 容器里的模型参数：指向挂载目录，不是 HF 仓库名
--model=/models/Qwen2.5-32B-Instruct-AWQ
--served-model-name=qwen32b-awq
```

判据三条，缺一条都不算：

1. `--model` 是**本地绝对路径**（`/models/...`），不是 `Qwen/...` 这样的仓库名。
2. `HF_HUB_OFFLINE=1`（`transformers` / `huggingface_hub` 都认这个开关；置 1 后任何下载尝试直接抛错）。
3. 启动时**无网络**也能起：这是 `docs/04-sop/离线模型导入SOP.md` S6「断网验证」那一步的验收点。

> 遥测：vLLM 0.8.x 里给两条都写上更安全——`VLLM_NO_USAGE_STATS=1` 与 `VLLM_DO_NOT_TRACK=1`
> （不同补丁版本读的可变名不一样）。验证方法很硬：**拔掉出网口再启动**，如果进程在
> `initializing` 阶段卡住十几秒并打印超时，说明它还在尝试出去。

---

## 证据 B · 进程 socket（本仓实采）

### 本仓（Windows + 假上游）实际采样

采集方式：`bash scripts/demo.sh` 跑十四个场景的同时，每 0.6s 采一次 `netstat -ano`，
只留与本项目端口相关的行（8080 网关 / 8100、8101 假引擎）。

```
  TCP    127.0.0.1:58821        127.0.0.1:8080         TIME_WAIT       0
  TCP    127.0.0.1:58830        127.0.0.1:8080         TIME_WAIT       0
  TCP    127.0.0.1:58831        127.0.0.1:8101         TIME_WAIT       0
  TCP    127.0.0.1:58832        127.0.0.1:8100         TIME_WAIT       0
  TCP    127.0.0.1:58833        127.0.0.1:8101         TIME_WAIT       0
  TCP    127.0.0.1:58834        127.0.0.1:8101         TIME_WAIT       0
  TCP    127.0.0.1:58835        127.0.0.1:8101         TIME_WAIT       0
  TCP    127.0.0.1:58836        127.0.0.1:8101         TIME_WAIT       0
```

去重后的远端地址只有三个，全部是回环：

```
127.0.0.1:8080
127.0.0.1:8100
127.0.0.1:8101
```

非回环的 TCP 行计数：**0**。同期 `env | grep -iE '^(http|https|all|no)_proxy='` 输出为 **空**。

> 诚实边界：这台是开发机，跑的是假上游，不是 GPU 主机上的 vLLM。它能证明**网关侧**
> 不主动外联（它只连上游地址），不能替代真机上的 `ss -tnp`。

### 目标机（GPU 主机）上的采集 —— 待粘贴

在 GPU 主机上，网关与 vLLM 都起来、跑过一轮压测之后执行：

```bash
# 1) 网关进程持有的所有 TCP 连接（-p 需要 root 或同用户）
ss -tnp | grep -E 'uvicorn|python' | awk '{print $4, $5}' | sort -u

# 2) vLLM 进程的所有连接（容器内执行）
docker exec vllm ss -tnp | awk 'NR>1 {print $4, $5}' | sort -u

# 3) 只看非回环
ss -tn state established '( dport != 127.0.0.1 )'
```

判据：**第 3 条输出为空**。有输出就逐条解释——NTP（123/udp）不算数据出域但要在合规台账里登记；
任何 443/80 的外联都必须解释清楚，解释不清就是出域。

```
<<< 粘贴位：目标机 `ss -tn state established '( dport != 127.0.0.1 )'` 原始输出 >>>
```

---

## 证据 C · 抓包（tcpdump，200 包）

socket 只能看到「还活着的连接」，短命的 DNS 查询与 UDP 遥测可能采不到。抓包补这个洞。

```bash
# 抓 200 个包就停，不写文件（避免把包内容落盘）
sudo tcpdump -c 200 -n -i any 'not port 22 and not port 8080 and not port 8000'

# 只看目标地址分布（跑完一轮完整压测后再看）
sudo tcpdump -c 200 -n -i any -q 2>/dev/null | awk '{print $5}' | cut -d. -f1-4 | sort | uniq -c
```

判据：

| 观察 | 结论 |
|---|---|
| 只有 `127.0.0.1` / 内网段（10/172/192.168） | 通过 |
| 出现 DNS（53）指向外网 DNS 服务器 | 记录并解释：解析了谁？为什么不是内网 DNS |
| 出现 443/80 | **不通过**，逐条定位进程 |
| 出现 UDP 到公网 | 大概率是遥测，先关遥测再抓一次 |

```
<<< 粘贴位：目标机 `sudo tcpdump -c 200 -n -i any` 原始输出（前 40 行） >>>
```

> 本仓没有 `tcpdump`（Windows 开发机）也没有 GPU 主机，所以上面两段是**空的粘贴位**，
> 不是「省略」。空着的证据位比编一段看起来很像的输出安全——后者会让整份合规材料失信。

---

## 证据 D · 环境与依赖面

```bash
# 代理变量必须为空（空 = 不走代理；有值就要解释它指向哪）
env | grep -iE '^(http|https|all|no)_proxy=' || echo "(none)"

# 运行期不该再有安装动作：容器里不应出现 pip/uv 的缓存增长
docker exec vllm sh -c 'du -sh /root/.cache 2>/dev/null || echo "no cache"'

# 版本固定：镜像用 digest 或明确 tag，不用 latest（台账 G2）
docker image inspect vllm/vllm-openai:v0.8.5 --format '{{index .RepoDigests 0}}'
```

`requirements.txt` 里没有运行期下载；`uv pip install` 只在准备机执行，产物随镜像走。
这条的意义：**部署不该改变字节**。只要容器里还在装包，你每次重启跑的都是不同的软件。

---

## 证据 E · 一次演练的时间线（模板）

| 时间（UTC） | 动作 | 证据 |
|---|---|---|
| T0 | 准备机下载 + 生成 `SHA256SUMS` | 清单文件 + 摆渡单 |
| T0+2h | 摆渡，介质哈希前后一致 | 介质编号、两次全盘哈希 |
| T1 | 内网 `bash deploy/offline/import.sh --from … --to …` | `deploy/offline/records/import-*.json`（含树指纹） |
| T1+10m | 断网启动 | 启动日志 + `ss -tn state established '( dport != 127.0.0.1 )'` 空 |
| T1+20m | 跑一轮压测 | `bench/results/*.jsonl` + 抓包 200 包 |

`import.sh` 的导入记录里有 `tree_sha256`：它把「这次装进去的是哪一版权重」变成一个可比对的字符串。
两次导入的树指纹不同，就说明中间有人动过文件——不需要相信任何人的口头保证。

---

## 验收清单

- [ ] `--model` 是本地路径；`HF_HUB_OFFLINE=1` 在容器 env 里（`docker exec vllm env | grep HF_HUB`）
- [ ] 断网启动成功，日志里没有 HF/telemetry 的超时重试
- [ ] 目标机 `ss -tn state established '( dport != 127.0.0.1 )'` 为空（或每条都有登记解释）
- [ ] 目标机 `tcpdump -c 200` 无 443/80 外联（DNS 若出现已登记）
- [ ] 代理变量为空；镜像有明确 tag 或 digest
- [ ] `deploy/offline/records/import-*.json` 存在且 `status=ok`、`tree_sha256` 与复核结果一致

## 常见问题

**Q：内网就是不出域，为什么还要抓包？**
答：内网里也有能出网的路由、也有会发遥测的组件。「内网」是网络拓扑属性，「不出域」是行为属性，
两者的差集就是事故发生的空间。抓包是唯一能证明行为的方法。

**Q：`ss` 显示为空就够了，为什么还要 tcpdump？**
答：`ss` 只看**当下**的 TCP。DNS 查询是 UDP 且几十毫秒就结束，遥测可能每小时一次。
抓包覆盖时间窗，两者互补，不能互相替代。

**Q：粘贴位什么时候填？**
答：在目标机上跑完一轮之后。填之前这份文档的合规结论是「未验证」——
把未验证写成已验证，是这套材料里唯一不能修的错误。
