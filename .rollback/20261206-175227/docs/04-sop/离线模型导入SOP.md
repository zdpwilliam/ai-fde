# 离线模型导入 SOP

## 这份 SOP 解决什么

「本地部署」不等于「数据不出域」。

只要推理进程在启动时还会去 HuggingFace 拉 tokenizer 配置、或者在初始化时回调某个遥测端点，
出域就已经发生了——而此时你手上的架构图上画的还是「全内网」。

这份 SOP 把「不出域」从一句承诺，变成一条可核查的证据链：谁批的、什么时间、什么文件、
哈希多少、落在哪、断网后是否仍能服务。

---

## 角色

| 角色 | 职责 | 不可兼任 |
|---|---|---|
| 申请人 | 提出模型导入需求，说明用途与数据等级 | — |
| 审批人 | 核准模型来源与版本，签字 | 不可与执行人同一人 |
| 执行人 | 下载、校验、摆渡、落盘 | 不可与复核人同一人 |
| 复核人 | 逐项核对哈希与启动结果，填验收表 | 不可与执行人同一人 |

> 两人四眼不是形式主义。模型权重是二进制黑盒，一旦被替换，后续所有评测结果都失去意义。

---

## 步骤

### S1 · 外网侧下载（在可联网的准备机上）

```bash
# 固定版本号，不用 latest
export MODEL=Qwen/Qwen2.5-32B-Instruct-AWQ
export REV=main

pip install -U "huggingface_hub[cli]"
hf download "$MODEL" --revision "$REV" --local-dir ./stage/models/32b-awq
```

同时记录**来源凭证**（写进导入单，后续归档）：

```bash
{
  echo "model=$MODEL"
  echo "revision=$REV"
  echo "downloaded_at=$(date -Iseconds)"
  echo "operator=$(whoami)"
} >> ./stage/import-record.txt
```

### S2 · 完整性校验（仍在准备机）

```bash
cd ./stage/models/32b-awq

# 逐文件哈希，生成清单
find . -type f \( -name '*.safetensors' -o -name '*.json' -o -name '*.model' \) \
  -exec sha256sum {} \; | sort -k2 > SHA256SUMS

# 体积核对：32B AWQ 约 18–20 GB，明显偏小说明没下全
du -sh .
```

> 为什么必须逐文件而不是整体：整体哈希只能证明「包没变」，逐文件才能定位「哪一个被换了」。

### S3 · 介质摆渡

- 用一次性介质或经审批的网闸/传输平台，**不走个人网盘、不走聊天工具**。
- 介质在摆渡前后各做一次全盘哈希，两次一致才继续。
- 摆渡单上写清：文件名、大小、哈希、介质编号、经手人、时间。

### S4 · 内网侧落地

```bash
# 落盘位置与 compose 的挂载点一致（deploy/docker-compose.yml 里是 ./models:/models:ro）
sudo mkdir -p /opt/models/32b-awq
sudo cp -r /mnt/transfer/32b-awq/. /opt/models/32b-awq/
sudo chown -R root:root /opt/models/32b-awq
sudo chmod -R a-w /opt/models/32b-awq     # 只读，防运行期被改写

# 复核哈希：必须与 S2 的 SHA256SUMS 逐行一致
cd /opt/models/32b-awq
sha256sum -c SHA256SUMS
```

`sha256sum -c` 输出里出现任何一个 `FAILED` 就停，不要「先跑起来再说」。

### S5 · 启动与自检

```bash
# compose 里已设 HF_HUB_OFFLINE=1，这是不出域的第一道闸
docker compose -f deploy/docker-compose.yml --profile cloud up -d

# 等健康检查
curl -s localhost:8000/health
curl -s localhost:8000/v1/models | head
```

### S6 · 断网验证（**最容易被跳过，也最不能跳过**）

在推理容器所在主机上抓包，确认它没有对外发起任何连接：

```bash
# 看当前所有非内网连接，理想输出为空
ss -tnp state established | grep -vE '127\.0\.0\.1|::1|10\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.168\.'

# 或者用 tcpdump 观察 60 秒
sudo timeout 60 tcpdump -i any -n 'not host 127.0.0.1 and not net 10.0.0.0/8' -c 20
```

两条命令的**原始输出**要贴进验收表——这是「不出域」唯一的硬证据，架构图不算。

### S7 · 归档

- `import-record.txt` + `SHA256SUMS` + 摆渡单 + 断网验证输出 → 归档到审计目录
- 在 `docs/00-decisions.md` 的变更记录里追加一行（模型名、版本、日期）
- 哈希清单同步一份到离线介质，作为「日后比对」的基线

---

## 常见问题

**只搬 `*.safetensors` 不搬 tokenizer 会怎样？**
启动时 `transformers` 会尝试联网下载 `tokenizer.json`。表现是容器卡在启动阶段几十秒后报连接超时，
或者更糟——在能联网的测试环境里悄悄成功了，一到生产网就起不来。

**镜像用 tag 还是 digest？**
用 digest。`vllm/vllm-openai:v0.8.5` 这种 tag 可以被重新推送指向不同内容，
`@sha256:...` 不会。compose 里改 `${VLLM_IMAGE}` 时把这个原则带过去。

**启动日志里出现 `HF_ENDPOINT` 或 `huggingface.co` 字样怎么办？**
说明有组件没吃到 `HF_HUB_OFFLINE=1`。查三处：容器环境变量、模型目录里的 `config.json` 是否引用了远程
`auto_map`、以及是否有自定义代码在启动时调 `snapshot_download`。

---

## 验收清单

| # | 检查项 | 证据 | 通过 |
|---|---|---|---|
| 1 | 模型版本与审批单一致 | `import-record.txt` | ☐ |
| 2 | 逐文件哈希校验通过 | `sha256sum -c` 输出无 FAILED | ☐ |
| 3 | 目录只读 | `ls -l` 显示无写权限 | ☐ |
| 4 | 容器 `HF_HUB_OFFLINE=1` | `docker inspect` 环境变量 | ☐ |
| 5 | 启动后 `/health` 返回 200 | curl 输出 | ☐ |
| 6 | `/v1/models` 列出预期模型 | curl 输出 | ☐ |
| 7 | **无非内网出站连接** | `ss` / `tcpdump` 原始输出 | ☐ |
| 8 | 归档完成 | 归档目录文件列表 | ☐ |

第 7 项由复核人亲自执行，不接受执行人的口头确认。
