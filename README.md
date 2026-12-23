# Buddy2api 2.0

[English](README_EN.md) | 中文

---

> ### ⚠️ 免责声明
>
> 本项目是**个人学习与技术研究项目**，仅供**本机自用与学习交流**。作者**不鼓励、不授权任何商业使用**—— 包括但不限于对外提供付费服务、二次销售、打包进商业产品、用于生产环境。
>
> - 与 WorkBuddy / CodeBuddy、QClaw、千问办公、TraeWork 等任何厂商**均无关联**，也未获得其授权或认可；请自行确认并遵守各厂商的用户协议与服务条款。
> - 使用本工具可能导致的**账号风控、封禁、额度损失**及任何其他后果，**由使用者自行承担**。
> - 请勿公开部署，也不要分享登录凭据、API Key 或数据库文件。
>
> 继续使用即表示已理解并接受以上内容。代码许可证以 [LICENSE](LICENSE) 为准。

---

> 把本机已登录的 Work Buddy / CodeBuddy、QClaw、千问办公（QwenWork）、TraeWork 客户端，接成 OpenAI 兼容接口（`http://127.0.0.1:8787/v1`），给 DSH、Codex、OpenCode、Cherry Studio 等用。一次请求只走一个通道。

当前版本 **2.1.9**。**只适合本机自用**：不要公开部署，也不要把登录凭据、API Key、数据库文件发给别人。

本机启动自动打开管理页，无需填管理 Token（重复启动会打开同一实例；同一数据库不能同时被多个实例使用，后台跑可加 `--no-browser`）。显式设置 `--admin-token` 或 `CB_GATEWAY_ADMIN_TOKEN` 才启用凭证管理模式——**非本机监听必须设置它**，并在管理页设置里填一次。

## 这是什么？

网关读取本机官方客户端的登录凭据，把请求转发给对应厂商。普通客户端走 Chat Completions；Codex 走 `/v1/responses`（管理页把 Key 类型选成 Codex 会做一轮内容清洗）。

**只想把 WorkBuddy 反代给 DSH（DeepSeek Harness）用**，按这条最短路径走：

1. 启动网关 → 打开 `http://127.0.0.1:8787/`；
2. 「账号」页导入本机 WorkBuddy 登录（账号显示 `expired` 时点「无感登录」用浏览器重新授权即可，不必重装客户端）；
3. 「API Keys」页建一把通道为 `workbuddy` 的 Key；
4. 按 [接入 DSH](#接入-dshdeepseek-harness) 把 Key 与 provider 填进 `~/.dsh`。

四个通道默认都开，没登录的通道检测为空、不会入库：

| 通道 | 本机登录位置 |
|---|---|
| WorkBuddy / CodeBuddy | Windows `%LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth`；macOS `~/Library/Application Support/CodeBuddyExtension/Data/Public/auth` |
| QClaw | `%APPDATA%\QClaw` |
| 千问办公 QwenWork | `%APPDATA%\QwenWorkCN` |
| TraeWork | Windows `%APPDATA%\TRAE SOLO CN\User\globalStorage`；macOS `~/Library/Application Support/TRAE SOLO CN/User/globalStorage` |

路径不对时用 `CB_AUTH_DIR` / `CB_QCLAW_AUTH_DIR` / `CB_QWENWORK_AUTH_DIR` / `CB_TRAEWORK_AUTH_DIR` 指定（四个通道的登录文件不要混在同一目录）；只要其中一家时设 `CB_GATEWAY_PROVIDERS=workbuddy` 收窄。

### WorkBuddy AI 桌面端的加密凭据

WorkBuddy AI 桌面端 5.6.2 起，auth 文件里的 `accessToken` / `refreshToken` 不再是明文，而是 `{"$wbEncrypted": 1, "envelope": "…"}` 加密信封（AES-256-GCM）。密钥只存在客户端侧，所以旧版网关读不出来，**国际版账号一个都导不进来**（国内版的 `workbuddy-desktop.info` 仍是明文，不受影响）。

网关现在能自己解开：密钥取自运行中的客户端（原生绑定 `workbuddyStorage.loggerGet()`），所以**导入前先把 WorkBuddy AI 客户端开着**，导入时自动解密。密钥推导与 AAD 拼装见 `buddy2api/wb_at_rest.py`（推导结果会和信封自报的 `keyId` 对账，密钥不对时明确报错而不是硬解）。

不想让客户端开着，也可以直接给密钥（同一个密钥，两个环境变量二选一）：

```bash
export CB_GATEWAY_WB_AT_REST_KEY='<44 字符 canonical base64>'
```

密钥取不到或解不开时，导入按「无凭据」跳过并在账号页说明原因 —— 不会写坏库里已有的令牌。另一种做法是用「无感登录」拿明文凭据（官方 OAuth 接口不受信封影响）。

## 注意事项

1. **启动后账号页是空的，这是正常的** —— 2.0 起不再自动入库。选通道 → 重新检测 → 一键导入。
2. **一把 API Key 只打一个通道**（创建时必须选通道，通道与模型对不上会 400/403，不会自动转到别家）。也可以**把 Key 钉在某个账号上**：请求只走那个账号，该账号不可用时直接失败（503 `channel_unavailable`）、**不会静默换号**。不填就是自动选号。
3. **某个通道返回 503 `channel_unavailable`**：该通道还没有可用账号——先确认是不是钉住的账号挂了。
4. **QClaw / QwenWork 要在 Windows 上直接跑** `python -m buddy2api`；Linux Docker 读不了这两家 DPAPI 加密的登录文件。WorkBuddy 不受影响。
5. **客户端最好和网关同一台机器**；客户端在 Docker 里时 Base URL 填 `http://host.docker.internal:8787/v1`，不要填 `127.0.0.1`。


## 安装与启动

可选 [Docker Compose](#docker-compose) 或本机 Python。以下本机方式需要 **Python 3.12+** 和 **Git**；并先登录你要用的官方客户端（至少 WorkBuddy / CodeBuddy）。

```bash
git clone https://github.com/lyston11/Buddy2api.git
cd Buddy2api
python3 -m venv .venv                      # Windows: python -m venv .venv
.venv/bin/pip install -r requirements.txt  # Windows: .venv\Scripts\pip install -r requirements.txt
.venv/bin/python -m buddy2api              # Windows: .venv\Scripts\python -m buddy2api
```

看到监听信息后打开 `http://127.0.0.1:8787`；`Ctrl+C` 停止。**改完代码或 `git pull` 后要重启才生效**。

- 习惯 conda 的话把上面三行换成 `conda create -n buddy2api python=3.12 -y && conda activate buddy2api`，再 `pip install -r requirements.txt` 与 `python -m buddy2api`。
- 一键脚本：Windows `.\scripts\start.bat`；Linux / macOS `chmod +x scripts/start.sh && ./scripts/start.sh`（优先用名为 `buddy2api` 的 conda 环境，没有才建 `.venv`）。
- Docker：`powershell -ExecutionPolicy Bypass -File .\scripts\start-docker-win.ps1`。容器里 QClaw / QwenWork 读不了 DPAPI 登录文件，请改用上面的 `python -m buddy2api`。

### Docker Compose

安装 Docker 和 Compose 插件后，在仓库根目录执行。以下命令适用于 macOS / Linux，**只在 `.env` 不存在时生成管理凭证**。已有 `.env` 时，请确认其中设置了强随机值 `CB_GATEWAY_ADMIN_TOKEN`。

```bash
if [ ! -e .env ]; then
  (umask 077; printf 'CB_GATEWAY_ADMIN_TOKEN=%s\n' "$(openssl rand -hex 32)" > .env)
fi
docker compose up -d --build --wait
docker compose ps
```

- 默认仅本机可访问。打开 `http://127.0.0.1:8787`，在「设置 → 管理凭证」填入 `.env` 中的 `CB_GATEWAY_ADMIN_TOKEN`，保存后返回账号页。客户端使用 `http://127.0.0.1:8787/v1` 和单独创建的 API Key，不要用管理凭证。
- 如端口已占用，在 `.env` 中加入 `CB_GATEWAY_HOST_PORT=8788` 后重新执行启动命令，并同步修改访问地址。容器内仍监听 `8787`。
- `./data` 挂载到 `/app/data`。默认不挂载宿主机登录目录，不会自动导入本机账号。**从本机版迁移**：先停止两个实例并备份，确认目标库为空，再将原 SQLite 库的一致性备份放到 `data/buddy2api.db`，配套的 `codebuddy_gateway.db.credentials.key` 复制为 `data/buddy2api.db.credentials.key`。若原来使用 `CB_GATEWAY_MASTER_KEY`，请沿用相同的值。不要提交 `.env`、数据库或密钥。
- 健康检查：`curl -fsS http://127.0.0.1:8787/health`。查看日志：`docker compose logs --tail=100 -f`。停止：`docker compose down`（保留 `./data`）。更新：`git pull --ff-only && docker compose up -d --build --wait`。

### 本机 Python 更新

```bash
git pull --ff-only && .venv/bin/pip install -r requirements.txt && .venv/bin/python -m buddy2api
```

### 第一次打开网页之后

本机 Python 默认自动授权；Docker 需要先按上面的步骤保存管理凭证。

1. 「账号」页选通道 → 重新检测 → 一键导入（未登录的通道会跳过）；点账号的「测试」能返回一句话就算通。
2. 「API Keys」页**先选同一个通道**再创建；给 Codex 用就把 Key 类型选 Codex（走 `/v1/responses`）。
3. 客户端里填 Base URL `http://127.0.0.1:8787/v1` + 复制的 Key + 模型 `auto`（也可填具体 id，如 `deepseek-v4.1-flash`、`glm-5.2`）。上游加了新模型时到「模型配置」点「一键读取供应模型」。

**只共享模型，不共享管理后台**：例如网关主机是 `192.168.2.100/24`，用 `python -m buddy2api --lan-api 192.168.2.0/24` 启动。其他设备的 Base URL 填 `http://192.168.2.100:8787/v1`，使用单独创建的客户端 API Key。请替换成实际网段和主机 IP，防火墙仅向该网段放行 TCP 8787。HTTP 不加密，只在可信网络使用。

该模式只向指定私有 IPv4 网段开放 `/v1/models`、`/v1/chat/completions`、`/v1/responses`，所有模型请求都要 Key。管理页仍从本机 `http://127.0.0.1:8787` 打开。Docker 使用此模式时需使用 `network_mode: host` 并移除端口映射，确保网关能识别真实来源地址。

要用管理 Token 验证管理请求时，启动示例：

```bash
CB_GATEWAY_ADMIN_TOKEN=cb-admin-请换成足够长的随机值 python -m buddy2api   # Windows: $env:CB_GATEWAY_ADMIN_TOKEN="..."
```

## 常见问题

- **账号页空 / 一个账号都没有**：还没导入。选对通道再检测；登录目录不对就设 `CB_AUTH_DIR` 等变量。
- **503 `channel_unavailable`**：这个 Key 绑定的通道没有可用账号；钉了具体账号时也可能是那个账号暂时不可用（停用 / 冷却 / 通道不符）。改绑或清成「不绑定」回到自动选号。
- **403 `key_channel_mismatch`**：模型带了别的通道前缀。**400 `unknown_model`**：模型不属于这把 Key 的通道。
- **创建 Key 失败**：没选通道。
- **`No module named ...`**：虚拟环境没激活，或没装 `requirements.txt`。**端口被占用**：`python -m buddy2api --port 8788`。
- WorkBuddy 聚合响应在缺少完成标记时返回上游错误，不再把部分正文当正常 `stop`；明确的 `finish_reason` 后直接 EOF 仍接受，仅收到 `[DONE]` 而没有结束原因不算正常完成。该校验不能判断模型主动 `stop` 是否过早，也不保证解决所有长会话停转。

### 账号很多时只打在一两个账号上？

选号看的是**最近一段时间内每个账号实际服务了多少请求**（默认 15 分钟窗口，`CB_GATEWAY_ROUTE_WINDOW_SECONDS` 可调），请求少的先用。所以短暂偏向某个账号是正常的，窗口滑过去就会自己纠回来。

账号表里的「请求」列是**终身累计**统计，只增不减，**不参与选路**。老账号的历史计数再高也不会让新账号被冷落。

完整顺序（每一层都是「收窄候选」，不会让请求无号可用）：

1. **排除不可用的**：停用/过期、冷却中、被上游标记不可用（14017/14018/11140…）、被隔离的账号；
2. **站点偏好**：这个模型在哪个站点免费/更便宜就先用那边 —— 这一层**高于优先级**（免费站点上的低优先级账号也胜过收费站点的高优先级账号）；
3. **供应商清单**：官方推荐清单命中优先（只调优先级、不排除，且排在站点偏好之后，否则会把请求拽回收费站点）；
4. **优先级 priority**：分档，只留最高档 —— 档位之间**不会**同时使用；
5. **积分到期紧急度**：同档里若有积分快到期的账号（1 天容差内算同样紧急），只留那批；
6. **权重 weight + 负载**：最后按 `窗口内请求数 / 权重` 摊平，权重 3 承担约 3 倍流量。

两个字段的区别：

- **优先级**是「档位」：设 5 的账号独占流量，设 0 的完全不参与（除非前者不可用或被重试排除）。适合「主力号 / 备用号」。
- **权重**是「同档内按比例」：权重 3 和权重 1 同时在用，按 3:1 分流。适合「积分多的号多分担」。

同档账号之间还带一层粘性（同一模型尽量回上次的账号，保住 prompt cache），只有在粘住的账号比同级最空闲的多干了超过 1 个权重单位时才让位。

### 账号被限额后，其它账号也用不了？

上游限额（HTTP 429，WorkBuddy `code 6004`「使用量已超出频率限制」）是**按模型**算的，不是按账号：同一个账号在 deepseek 上被限额时，它在 glm 上照样能用。网关按这个语义处理：

- 被限额的账号只会从**该模型**的候选里去掉（`CB_GATEWAY_RATE_LIMIT_COOLDOWN_SECONDS` 可调冷却，默认 900 秒），不影响它服务其它模型。冷却到点会自动再试一次，仍被限就重新计时。
- 换号重试的账号数上限是 8（`CB_GATEWAY_MAX_ACCOUNT_ATTEMPTS` 可调）。这是关键：以前固定试 3 个账号，账号多于 3 个时，前 3 次可能全撞在限额账号上，健康账号从头到尾没被选中——表现就是「明明还有能用的账号，却一直请求失败」。
- 被限流的账号在冷却期内不会走「过期账号刷新」那条回退路径。
- 把 Key 钉在某个具体账号上时，该账号正在这个模型上被限额会直接失败（绑定语义是「只用这个账号」，不会反复撞墙）。

### 国际站工具续聊报 `code 11155`

`code 11155`（`the reasoning content from the previous turn must be passed back in thinking mode`）在国际版（`www.workbuddy.ai`）有一个独立成因，**与 `reasoning_content` 无关**：国际站在思考模式下校验的字段名是 `reasoning`，而它自己在流式增量里下发的却是 `reasoning_content`——两者同名不同向。

触发条件是「思考模式 + 请求带 `tools` + 最后一条消息不是 `user`（即续接一次未完成的回合）」，且最后一条 `user` 之后的第一条纯文本 assistant 消息（不带 `tool_calls`）缺 `reasoning` 或为空。最常见的就是工具回合续聊：`文本 assistant → tool_calls assistant → tool`。此时整请求会被上游拒绝。

网关会自动为那一条消息补上 `reasoning`（有真实 `reasoning_content` 就镜像过去，否则用单个空格占位），其它消息一律不动。用 `CB_GATEWAY_REASONING_PASSTHROUGH=off` 可关闭这项改写。

### 同一个模型，国际号和国内号计费不一样

国内版与国际版分开计费，而**「免费」是「模型 × 站点」的属性，不是站点的属性**：

| 模型 | 国际版 | 国内版 |
| --- | --- | --- |
| `deepseek-v4.1-flash` | 免费（实测 1750 次全部 0 扣费） | 收费（实测 497 次里 485 次扣费） |
| `glm-5.3` | 收费 | — |

所以默认的站点偏好是 **`auto`**：从历史请求日志里统计每个模型在两个站点的实际扣费，自动优先「不花钱 / 单次更便宜」的那一边。判定顺序是「是否完全免费」优先，再比**平均单次扣费**；两边计费一样就不区分站点（免得白白损失负载均衡）；样本不足 5 次时也先不区分，等数据够了再定。

要手工指定，到「模型配置」→**站点偏好**，给模型选「国际版优先」「国内版优先」「自动」或「不区分」，也可以只设一个默认值给没单独配置的模型用。

这是纯优先级：偏好那一边没有可用账号、或者账号都试过了，会自动退回另一边，不会让请求无账号可用。

账号页每个账号名下方会标出它的站点（`国际版 · www.workbuddy.ai` / `国内版 · www.codebuddy.cn`），判定只看域名后缀。

#### 「官方余额」这个数字是怎么算的

口径与**官方桌面端自己**完全一致，不是我们另做一套：

| 用途 | 接口 |
| --- | --- |
| 总余额 | `POST /billing/meter/get-user-resource-summary` |
| 付费额度包明细 | `POST /billing/meter/get-user-resource-paid-packages` |
| 免费/赠送额度包明细 | `POST /billing/meter/get-user-resource-free-packages` |

三个路由都**不带** `/v2`（带 `/v2` 直接 404）。请求体照抄官方：`Status: [0, 3]`（有效 + 已用完）、按商品码分组、每页 200 条翻页；免费包那一路还要带当天 `SlicePeriodStartTime` / `SlicePeriodEndTime`。

两个容易算错的地方，都是以前的实现踩过的坑：

- **`get-user-resource` 的 `TotalDosage` 不能用。** 那是服务端另一种累加，官方客户端根本不用它。实测某国内账号 `TotalDosage=600`，官方界面 `100`。
- **体验版（`CapacityType=4`）是切片额度。** 真实可用量在 `SlicePeriodUsageDetails[0].SlicePeriodCapacityRemainPrecise`，而 `CycleCapacityRemainPrecise` 报的是整包上限 500 —— 按后者累加会让每个国内账号凭空多出 500 分。这是「显示的积分比实际多」最直接的原因。

所以「官方余额」列现在就是官方界面上的那个数，`明细` 里每个包的「剩余」也是当期余量而不是整包上限。

### 账号被封是怎么回事，网关做了什么防护？

先说清楚一件事：**封禁是上游的服务端行为，网关无法阻止，只能不去主动触发。**

2026-11-09 用户报「国际版账号全都被封」时逐个实测的结论：

- 6 个国际账号打 `POST /v2/chat/completions` 全部 `403 code=11140`；
- **同一个 token** 打 `get-user-resource-summary`（余额）仍 `200`，打模型目录也 `200`
  —— 账号没被注销、额度还在、`refresh_token` 也没失效，**是 chat 被限制**；
- 上游 `displayMsg` 写的是「Your account has been restricted due to unusual
  activity / 账号存在异常行为，已被限制使用」，`displayTips` 还给了申诉入口。

这是**账号行为**维度的处罚，不是内容审核。两者都用 `11140`，但文案完全不同，别搞混：
2026-09-26 那批 `11140` 的 `displayMsg` 是「内容未通过安全审核」，那是请求内容触发的。

那「异常行为」指什么？库里能直接量出来（同一批账号，对比国内账号正常使用的日子）：

| 指标 | 国际 6 个账号（10-28，封禁前一周高峰） | 国内 3 个账号（11-05，正常使用） |
| --- | --- | --- |
| 单账号当日请求数 | 1411 ~ 1424 | 350 ~ 612 |
| 单账号并发峰值 | **8 ~ 10** | **3 ~ 4** |
| 相邻请求间隔中位数 | **4 秒** | 53 ~ 95 秒 |
| 活跃时段跨度 | 02:00–23:00（连跑 19 小时） | 09:00–18:00 |

一个真实客户端同时只开一两个会话，不可能对同一个账号压出 8~10 并发、4 秒一条、连跑 19 小时。
而网关以前**完全没有**任何账号级节奏限制——用户的批量调用会原样打在单个账号上。

因此补了三层：

1. **单账号在途请求上限**（`account_pacing`，默认 3，`CB_GATEWAY_ACCOUNT_MAX_INFLIGHT` 可调，`0`/`off` 关闭）。
   超过就排队（有超时，超时放行），名额覆盖整个流式响应。默认值压在「国内账号正常使用峰值 3~4」上，
   所以日常使用不受影响，而 8~10 那种压测形态会被摊平。只限并发不限总量——总量是用量决策，
   并发才是「同一个人能开几个客户端」的代理指标。
2. **国内账号永不走代理**（`upstream_transport.transport_for`）。以前国内号建连失败会静默从系统代理重发，
   而本机那个代理的出口是**美国 Oracle 机房 IP**（`129.146.198.122`），国内账号平时是杭州电信住宅 IP
   （`125.122.2.115`）。一个「定位在国内、请求来自境外 VPS」的跳变正是风控画像的典型特征，而日志里国内账号
   确实出现过 `upstream_disconnect` —— 这条路径会被走到。现在国内站只直连，断网就是断网，客户端自己重试。
3. **长期不可用冷却落盘 + 巡检不再打已封的号**。`11140`/`14017`/`14018` 这类「账号不能用」的冷却原来只在
   进程内存里，重启即丢——于是已被封的号又以「零负载」身份回到候选池最前面，接着被派活、接着吃 `11140`
   （2026-09-26 那批账号就这样被反复重试了 925 次）。现在冷却随时间落盘、启动时恢复；健康巡检也跳过
   已在冷却里的账号（点名巡检除外，那时你要的正是「到底解封没有」）。

还有一条只观测、不改路由的：**单账号日用量软上限**（默认 800，`CB_GATEWAY_ACCOUNT_DAILY_SOFT_LIMIT`）。
超过就在 stderr 记一行，同一账号每天只报一次。分界取在「正常使用 350~612」与「被封当天 1400+」之间。

被封之后怎么恢复：账号页「官方余额」能看到余额 ⇒ 凭据和额度都在，问题只在 chat 限制。需要拿
`displayTips` 里的入口去官方申诉，网关侧做什么都恢复不了。管理页的「不可用」标记会显示原因和剩余时间，
连同上游业务码。

### 积分快过期了，怎么优先用掉？

账号的积分是**限时包**，过期作废。所以**在真的会消耗积分的调用上**，网关会优先选积分最快到期的账号——账号页「即将到期」列就是这个依据（`30 天内到期` 的积分数 + 最近一次到期时间）。

判定顺序是：

1. **先按站点偏好收窄**到便宜的那一边（免费 > 单价低）；
2. 再按**优先级**只留最高档；
3. 再在那一档里找**到期最早**的那批（1 天容差内算同样紧急，避免退化成「永远只用到期最早的那一个」）；
4. 最后用「窗口内请求数 / 权重」在同批里摊负载。

所以「到期」与「权重」的关系是：**到期先于权重**。快到期的账号哪怕权重只有 1，也会压过权重 10 但 25 天后才到期的账号；权重只在**同一批到期紧急的账号之间**才决定谁多谁少。这是刻意的——过期作废的积分是净损失，而多分担一点流量随时可以补回来。

两个前提缺一不可，都是刻意的：

- **只在「模型 × 站点」真的扣积分时才启用。** 免费组合（实测 `deepseek-v4.1-flash` 国际站 13254 次请求 0 次收费）上不消耗任何积分，优先到期账号毫无收益，反而白白放弃负载均衡、把到期晚的账号饿死。判定依据是实测计费画像；没有计费样本时也不启用，先不优化。
- **顺序不能反过来。** 先按到期挑账号会把请求赶到收费站点上去花真积分，只为了消耗本来就快作废的积分，净亏。

到期数据来自管理页「刷新官方额度」写下的本地缓存，**选路不会为此去打上游接口**。从没刷新过、或刷新失败的账号不参与这一步（不会因此被排除，仍按负载均衡参与），所以没刷新时的行为与以前完全一致。

### 国际站老是 502（ConnectTimeout）

现象是成串的 `502` + `[upstream_disconnect] ConnectTimeout`，而且**只有国际站账号中招**，同一时刻国内站账号一切正常。这不是账号失效，也不是上游封禁：等几分钟故障窗口过去，同一个账号、同一个模型自己就恢复了。

根因在**本机到国际站 IP 的 TCP 建连被间歇黑洞**（实测连续 60 次 SYN 全部超时，curl 直连返回 `000`，而同时段 DNS 正常、国内站 p50 0.02s、github 正常）。用户手动开 WorkBuddy 客户端时走的是系统代理，所以「客户端能用、网关不能用」。

因此**国际版账号现在默认一律走代理**，不再先试直连（直连那一次本身就是会失败的那一次）。代理地址按顺序取：

1. `CB_GATEWAY_UPSTREAM_PROXY`（显式配置）；
2. `CODEBUDDY_SERVICE_PROXY_URL`（WorkBuddy 桌面端自己写的服务代理）；
3. 系统代理（macOS 读 `scutil --proxy`，Clash 这类工具写在这里）。

三者都没有时行为与以前完全一致（照旧直连）。国内站账号不变，仍是**直连优先**，仅在直连建连失败时用代理把同一请求重发一次。兜底只在**建连**阶段生效：一旦上游已经回包就不再重发（流式正文可能已经下发给客户端，重发会重复执行工具调用）。兜底触发时 `stderr` 会打一行日志（每分钟最多一行，避免故障窗口刷屏）。

设 `CB_GATEWAY_INTL_PROXY=off` 可关掉国际站强制走代理，退回原来的直连优先。

### 上游的渠道校验（400 code 11128）

上游在 `/v2/chat/completions` 上会判断「这次请求是不是官方客户端发出的」，不通过就回 `400 {"code":11128,…}`，displayTips 的原话是「这次调用没通过渠道校验，可能不是官方客户端发出的」。2026-10-24 用逐个删头的方式实测，它今天只认三件事：

1. **首条消息必须是 system**。缺了是 `msg: first message is not system prompt`。客户端不一定带 system（比如标题生成请求），所以网关会自动补一条（`CB_GATEWAY_SYSTEM_PROMPT` 可改文案）。
2. **必须带 `X-Conversation-ID` / `X-Conversation-Request-ID` / `X-Conversation-Message-ID`**。删掉任意一个、哪怕别的头全在，都会变成 `msg: request illegal`。
3. **User-Agent 决定落到哪条后端流水线**：`WorkBuddy/<版本> …` 走桌面端会话流水线，`CLI/<版本> CodeBuddy/<版本>` 走 CLI 流水线。

判定之外还有一层「像不像官方客户端」的形态约束，网关按官方安装包里的真实实现逐项对齐（`app.asar` 的 `cli/dist/codebuddy-headless.js` + `main/*.js`，详见 `docs/design/fingerprint.md`）：头名**全小写**、不带 `Origin`/`Referer`、`Accept-Encoding` 恒为 axios 的 `gzip, compress, deflate`、`x-private-data` 用厂商默认的 `false`；chat 只发内置 CLI 在 chat 路径上真正写的那批头（`x-no-*` / `x-domain` / `acp-connection-id` / `x-device-id-list` 属于 `/auth/state` 与本地 ACP 通道，chat 一个都不带）；三个会话 id 都是 **uuid v7**，`X-Request-ID` 与 `X-Conversation-Message-ID` 同值、`X-Conversation-Request-ID` 一轮 prompt 一个；企业账号带 `X-Userinfo`（base64 JSON）。qimei36（设备级 id：国内版读客户端缓存，国际版客户端自己没配 appKey，网关用官方自带的 qimei SDK 现算，值与本机国内版缓存一致）保留在 billing/refresh 一侧使用。TLS 层也一并对齐：cipher 串与官方 Node 运行时（v22.23.4 / OpenSSL 3.5.9）一致、握手包不带 ALPN 也不带 OpenSSL 3.5+ 默认的 compress_certificate 扩展，带 SNI 的真实握手下 JA3 与官方客户端完全相同（3.5.6 容器实测 `2ac9eae9…`，启动横幅会自检并打印是否一致）；出站客户端共享 keep-alive 连接（相当于官方客户端的 `https.Agent({keepAlive:true})`）。默认身份是**桌面端 WorkBuddy**：UA 自称 `WorkBuddy/<桌面端版本> … CLI/<内置 CLI 版本>`，版本号从本机安装的客户端读取（macOS 的 `WorkBuddy AI.app` / `WorkBuddy.app`，或 Windows 的 `<安装目录>/versions/<ver>/resources/app.asar.unpacked`，两个站点各读各的），读不到才用内置回退值（当前 5.13.2 / 2.185.0）。`CB_GATEWAY_CHANNEL=cli` 可切回「命令行 CodeBuddy」身份。

会话 id 按「这段对话」派生（首条 system + 第一条 user 的哈希 → 稳定映射到同一个 uuid v7），多轮续聊稳定不变——官方客户端就是一个会话一个 id，每次请求都换新会话是它不会出现的形态；每条消息的 `X-Conversation-Message-ID` / `X-Request-ID` 仍逐次新生成。`CB_GATEWAY_CONVERSATION_ID=random` 可退回每次随机。

自检：`python scripts/fingerprint_probe.py`（本地自签 TLS 服务端抓自己发出的字节，算 JA3、打印原始请求头，与官方客户端基准逐项比对；`--json` 可直接进 CI）。

万一上游改严了校验规则，网关把 11128 当成**渠道问题**而不是账号问题：换另一套身份（桌面端 ↔ CLI）在**同一个账号**上重试一次，不给账号记失败、不占换号额度；两套身份都被拒才如实报错，日志类别记 `channel_verification`。

## 从 1.4.x 升级

启动时会自动改数据库。旧 Key 视为绑在 `workbuddy` 上，原来的 `auto` / `glm-5.2` 还能用。

和 1.4 不同的地方：启动不再自动导入账号；空仓是 503 而不是普通 `server_error`；新建 Key 必须选通道；官方余额只显示积分，不把各厂数字加在一起。

## 客户端接入

| 字段 | 值 |
|---|---|
| Base URL | `http://127.0.0.1:8787/v1` |
| API Key | 管理页创建，已绑定通道；可选再绑定到某个账号 |
| 模型 | WorkBuddy：`auto` / `glm-5.2`。QClaw：`auto` 或 `qclaw/default`。QwenWork：`auto` 或 `qwork-advanced`。TraeWork：`auto` 或 `qwen-3.7-plus` |
| Stream | 建议开 |

接口：`/v1/chat/completions`、`/v1/responses`、`/v1/models`。没加前缀的 `auto` 走这把 Key 绑定的通道。Codex 用 Responses 接口；管理页选 Codex 类型的 Key 会按 Codex 特征 prompt 做清洗（其它客户端借用这把 Key、但没有 Codex 特征时不改写）。

### 接入 DSH（DeepSeek Harness）

```
DSH ──(openai-completions, Bearer sk-cb-…)──▶ 127.0.0.1:8787/v1 ──▶ WorkBuddy 上游
```

前置：网关在跑、账号页有 **active** 账号（失效就用「无感登录」重新授权）、已建一把 `workbuddy` 通道的 Key。

**1. Key 放进 `~/.dsh/.credentials.yaml`**（provider 用环境变量名引用它）：

```yaml
refs:
  BUDDY2API_KEY: sk-cb-你的Key
```

**2. 两个 profile 都要加 provider**（`~/.dsh/profiles/web/cordis.patch.yml` **和** `headless/`；只加一个的话另一个 profile 里选不到模型）：

```yaml
- id: llm-pi-ai
  config:
    providers:
      workbuddy:
        apiKeyEnv: BUDDY2API_KEY
        api: openai-completions
        baseURL: http://127.0.0.1:8787/v1
        models:
          - id: deepseek-v4.1-flash     # 也可写 auto，或 /v1/models 里的任意 id
            name: DeepSeek V4.1 Flash (WorkBuddy)
            input: [text, image]
            contextWindow: 1000000      # 给 DSH 看的预算，按需调整
            maxTokens: 65536
            reasoningEfforts:           # 对应网关的思考档位，仅支持档位的模型需要
              off:
              low: low
              high: high
              max: max
```

**3. 验证**（换成你的 Key，返回 `choices` 即通）：

```bash
curl -s http://127.0.0.1:8787/v1/chat/completions \
  -H "Authorization: Bearer sk-cb-你的Key" -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"回复 ok"}],"max_tokens":20}'
```

**要固定用某个账号**：在「模型配置 → 模型别名」注册一个别名（如 `deepseek-v4.1-flash@acc-a` → `deepseek-v4.1-flash`），再建一把 `default_account` 指向该账号的 Key，然后在 DSH 里给这个别名单独配一个 provider、用那把 Key。
⚠️ **别名本身不绑定账号** —— 用通用 Key 调 `@别名` 仍会走负载均衡。真正决定账号的是 **Key 的 `default_account`**。

**要按国内版/国际版分流**：API Keys 列表里每把 Key 多一列「站点」，可选 `不限` / `只走国际版` / `只走国内版`（对应 `default_site` = `''` / `international` / `domestic`）。限定后这把 Key 的候选账号只剩该站点（国内 `*.cn`、国际 `*.workbuddy.ai`），该站点没有可用账号时直接返回无可用账号，**不会静默跨站点**——这正是「按 Key 分开消耗两边额度」需要的语义。不限定（默认）时行为不变，仍按模型的站点偏好自动挑免费/便宜的一边。
绑定账号与站点限定冲突（绑了国际版账号却限定国内版）会在写入时返回 400，不会留到调用时才失败。

### 模型容量与自动发现

「一键读取供应模型」会保存上游提供的输入/输出容量。`/v1/models` 返回 `context_window` 和 `max_output_tokens`；WorkBuddy 的 `maxInputTokens` / `maxOutputTokens` 会映射为这两个字段，不把官方客户端的 `contextWindow.defaultLength` 当成模型最大容量。

各通道缺失的容量字段分别默认显示 262,144 上下文 / 32,768 输出，`capacity_source` 标记每个字段来自 `catalog` 还是 `fallback`。默认值是配置兜底，不是上游保证；同名模型在不同通道的限制也可能不同。仅当目录中有已知输出限制时，网关会把显式的 `max_tokens` / `max_completion_tokens` 裁剪到该限制（Responses 的 `max_output_tokens` 经转换后同样适用）。未指定输出预算的请求不注入预算，未知容量不用于强制裁剪。达到输出上限仍可能以 `length` 结束，容量发现不能保证长任务永不截断。

目录里带思考档位的通道（目前只有 WorkBuddy）会把上游的 `supportsReasoning`、`reasoning.supportedEfforts`、默认档和 `canDisableThinking` 一并写进 `/v1/models`，裸 id 与 `workbuddy/` 前缀都带。上游没给档位列表就不编——QClaw、QwenWork、TraeWork 只按各自协议处理思考，不在模型列表里发明档位。部署后需要再点一次 WorkBuddy 的「一键读取供应模型」，旧目录里没有这些字段。

**思考档位不是统一的**：上游每个模型自己声明 `supportedEfforts`，实测并不一致——`deepseek-v4.1-flash` 是 `[low, high, max]`、`glm-5.2` 是 `[high, xhigh]`、`gpt-5.6-sol` 是 `[low, medium, high, xhigh, max]`。网关以前只对两个写死的模型 ID（`deepseek-v4-pro` / `-v4-flash`）做方言投影，其余模型的标准档位（`xhigh` / `medium` / `minimal`）是**原样透传**的；上游对不认识的值不报错，而是静默按默认档跑（实测 `deepseek-v4.1-flash` 的 `xhigh` 与 `low` 思考 token 数无法区分，21-27 vs 21-34），表现就是「调到最高但没变化」。现在建请求体时按目录里该模型的 `supportedEfforts` 吸附档位（向上取最近受支持档位，不悄悄降级），目录没声明时保持旧的透传语义；档位表带 60s 缓存，不在热路径上反复读目录。

客户端（pi / DSH 等）那一侧也要注意：pi 的 `/thinking` 只列出模型自己支持的档位，而 **`xhigh` 与 `max` 必须显式写在 `thinkingLevelMap` 里**（其余档位默认可用到 `high`，`xhigh`/`max` 未映射即视为不支持）。所以自定义 provider 里给推理模型补一行 `thinkingLevelMap`（如 `{"off": null, "minimal": null, "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}`），否则菜单最高只到 `high`——这并不是网关截断，而是客户端根本没把这两档发出来。

### 失败分类

请求日志的 `finish_reason` 对上游失败分为五类：`upstream_http`（上游返回了 HTTP 错误）、`upstream_disconnect`（连接被断开）、`incomplete_stream`（流提前结束，缺少 `[DONE]` 或 `finish_reason`）、`parse_error`（SSE 事件解析不了）、`channel_verification`（上游渠道校验不通过，见上一节；换过身份仍被拒才会落到这里）。`error_msg` 带 `[类别]` 前缀；空正文写成 `upstream HTTP 502, empty body`，httpx 异常没有文案时保留异常类型名。`/v1/responses` 的 `error.code` 同样用这些类别。换号重试仍记 `retry`，正文里带类别前缀。日志筛选里的「错误」按 `status_code` 判定，中间重试行照常能查到。

### 思考强度

Chat Completions 发顶层 `reasoning_effort`，Responses 发标准的 `reasoning: {"effort": "high"}`。网关也兼容 OpenCode / DSH / Cherry / Claude 风格的 `reasoning.effort`、`reasoningEffort`、`thinking.type`、`thinking.effort`、`output_config.effort`、`enable_thinking`。档位取 `none` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max` / `ultra`（`off` 等同 `none`）。

| 通道 | 实际能力 |
|---|---|
| WorkBuddy | DeepSeek V4 Pro/Flash 只有 `low` / `high` / `max`，标准档位投影到这三档；未指定默认 `high`（`CB_GATEWAY_DEFAULT_REASONING_EFFORT=off` 可关掉默认） |
| QClaw | 统一转成 `reasoning_effort` 透传，档位是否生效由上游模型决定，不注入默认值 |
| QwenWork | 协议只有 `is_reasoning` 开关：`none` 关闭、其它档位开启，分不出强度 |
| TraeWork | 会话协议没有可验证的思考控制字段，暂不支持调档 |

Chat 流保留 `reasoning_content`；Responses 流转换成标准 `response.reasoning_summary_*` 事件，只有推理、没有最终正文的有效响应也会正常完成。

### 接入 OpenCode

把网关加成 OpenCode 的 provider（`apiKey` 填自己那把 Key，`models` 里列要用的模型 id）：

```json
{
  "provider": {
    "workbuddy": {
      "npm": "@ai-sdk/openai-compatible",
      "options": {
        "baseURL": "http://127.0.0.1:8787/v1",
        "apiKey": "sk-cb-你的key"
      },
      "models": {
        "auto": { "name": "WorkBuddy Auto" },
        "glm-5.2": { "name": "GLM-5.2" }
      }
    }
  }
}
```

```bash
opencode run -m workbuddy/auto "你好"
```

QwenWork、QClaw、TraeWork 各用自己那把 Key，不要混用。

## 启动参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--host` | `127.0.0.1` | 监听地址，本机用保持这个值 |
| `--lan-api CIDR` | 关 | 允许指定私有 IPv4 网段调用模型，管理限本机；与 `--host` 互斥 |
| `--port` | `8787` | 端口 |
| `--admin-token` | 不设置 | 本机默认自动授权；`--host` 指定非回环地址时必须配置管理凭证 |
| `--no-admin-auth` | 关 | 显式启用本机自动授权，仍校验请求来源；不可与非回环 `--host` 合用 |
| `--no-browser` | 关 | 不自动打开浏览器，适合后台服务 |

## 环境变量

| 变量 | 说明 |
|---|---|
| `CB_GATEWAY_PROVIDERS` | 启用哪些通道，逗号分隔。默认 `workbuddy,qclaw,qwenwork,traework`。只想留一家时再改 |
| `CB_GATEWAY_AUTO_IMPORT` | 设 `1` 则启动时自动导入。默认 `0` |
| `CB_GATEWAY_CHECKIN_GAP_MS` | 一键领取间隔，默认 `800` |
| `CB_GATEWAY_MAX_BODY_BYTES` | 请求体上限，默认 `67108864`（64 MiB）。多图请求（图片以 base64 内联）很容易超过 10 MiB，嫌小就调大；超限返回 `413 Request body is too large` |
| `CB_GATEWAY_ROUTE_WINDOW_SECONDS` | 选路负载统计窗口，默认 `900`（15 分钟）。窗口内服务请求少的账号先用 |
| `CB_GATEWAY_RATE_LIMIT_COOLDOWN_SECONDS` | 账号被上游限额（429）后在该模型上的冷却时长，默认 `900`。按「账号 × 模型」记，不影响该账号服务其它模型 |
| `CB_GATEWAY_MAX_ACCOUNT_ATTEMPTS` | 一次请求最多换几个账号重试，默认 `8`。必须大于账号数，否则健康账号可能轮不到 |
| `CB_GATEWAY_REASONING_PASSTHROUGH` | 设为 `off` 可关闭对历史 assistant 消息的推理字段改写（`reasoning_content` 占位与 `reasoning` 补齐） |
| `CB_GATEWAY_DEFAULT_REASONING_EFFORT` | WorkBuddy DeepSeek V4 Pro/Flash 的默认思考强度，支持 `low` / `high` / `max`，默认 `high`；设为 `off` 可关闭默认值。Responses 的 `reasoning.effort` 或 Chat Completions 的 `reasoning_effort` 会覆盖它 |
| `CB_GATEWAY_UPSTREAM_PROXY` | 出站代理地址。不设时：国际版账号走系统代理，国内站账号直连优先、仅在**直连建连失败**时用代理兜底重发一次 |
| `CB_GATEWAY_INTL_PROXY` | 设为 `off` 可关掉「国际版账号一律走代理」，退回原来的直连优先 |
| `CB_GATEWAY_WB_AT_REST_KEY` | WorkBuddy AI 桌面端 `$wbEncrypted` 信封的 atRestSecretKey。不设时从运行中的客户端自动取（需客户端开着） |
| `CB_AUTH_DIR` | WorkBuddy 登录目录 |
| `CB_QCLAW_AUTH_DIR` | QClaw 登录目录 |
| `CB_QWENWORK_AUTH_DIR` | QwenWork 登录目录 |
| `CB_TRAEWORK_AUTH_DIR` | TraeWork `storage.json` 所在目录 |
| `CB_TRAEWORK_OS_INFO` | TraeWork 刷新时上报的 `OSInfo`。默认 Windows `windows`、macOS `mac`、Linux `linux` |
| `CB_TRAEWORK_DEVICE_NAME` | TraeWork 刷新时上报的设备名，默认取本机主机名/用户名 |
| `CB_HOST_AUTH_DIR` | Docker 脚本用的本机 WorkBuddy 目录 |
| `CB_GATEWAY_ADMIN_TOKEN` | 固定管理 Token |
| `CB_GATEWAY_DB_PATH` | 数据库路径 |
| `CB_GATEWAY_MASTER_KEY` | 跨系统搬数据库时的加密主密钥 |
| `CB_GATEWAY_LOG_RETENTION_DAYS` | 日志保留天数，默认 `90` |
| `CB_GATEWAY_CHANNEL` | WorkBuddy 出站身份：`app`（桌面端，默认）或 `cli`（命令行）。两者都是官方客户端，上游按 UA 分流到不同流水线 |
| `CB_GATEWAY_APP_VERSION` | 冒充的桌面端版本，默认从本机安装的客户端读取（国际版/国内版各读各的） |
| `CB_GATEWAY_CLI_VERSION` | 冒充的内置 CLI 版本，默认从客户端里读取（旧名 `CB_GATEWAY_IDE_VERSION` 仍认） |
| `CB_GATEWAY_CONVERSATION_ID` | 设为 `random` 则每次请求随机 `X-Conversation-ID`；默认按会话稳定派生 |
| `CB_GATEWAY_USER_AGENT` | 整体覆盖 WorkBuddy 出站 User-Agent，默认按当前身份自拼 |
| `CB_GATEWAY_QIMEI36` | 覆盖 billing/refresh 一侧使用的 qimei36；默认读客户端缓存文件，读不到就用官方自带的 qimei SDK 现算并落盘到 `.debug/qimei36.json`，`off` 可摘掉 |
| `CB_GATEWAY_PRIVATE_DATA` | `x-private-data` 的取值。厂商默认 `false`（= 客户端里「模型优化」开着）；只有把该设置关掉时真实客户端才发 `true`，需要模仿那种状态才设成 `true` |

## 账号被封怎么判断

上游的「这个号不能用」全部放在 `error.data.code` 里，HTTP status 只是粗包装（`14017`/`14018` 是 429、`11140` 是 403），所以**只看 status 会把「号废了」和「限流了」混成一件**：

| 业务码 | 含义 | 网关处理 |
| --- | --- | --- |
| `14017` | 试用未激活，需重新登录激活 | 账号级长冷却（默认 6h，连续命中翻倍，封顶 24h） |
| `14018` | 积分耗尽 | 同上 |
| `11140` / `11141` / `11142` | 账号级风控/授权封禁（官方客户端也归为「需重新登录」） | 同上 |
| `429` + `6004` | 真·限流（换模型还能用） | 只冷却「账号 × 模型」900s |
| `11102` | 该账号站点没有这个模型 | 记 `model_denied`，换号即可，不给账号记失败 |

账号级不可用会写进 `/admin/accounts` 的 `unavailable_reason` / `unavailable_code` / `unavailable_seconds_left`，管理页状态列直接显示，冷却期内不参与选路。刷新 token 成功或复核通过会自动清掉。

两个入口，功能等价：

- **管理页**：账号管理 → 工具栏「健康巡检」按钮 → 弹窗逐账号列出 `HTTP / 业务码 / 结论`，被判定不可用的账号当场打上长冷却（弹窗里会显示「已打长冷却 N 个」）。
- **命令行**：`python scripts/account_probe.py`（`--id 9` 只看某个号，`--json` 给监控用，`--mark` 顺手打冷却）。

两者都覆盖 inactive/expired 账号 —— 被封的号往往就是被停用的那个，只查 active 会让它从报告里消失。巡检是**手动触发**的真实请求（每账号一次、`stream`、`max_tokens=4`），不做定时轮询。

## 数据和安全

- 账号 Token 写入前会加密。Windows 用系统 DPAPI。
- WorkBuddy AI 桌面端的 `$wbEncrypted` 信封解密后得到的是**明文 Token**，与直接读 auth 文件同等敏感；密钥（`CB_GATEWAY_WB_AT_REST_KEY`）等同于那份 Token 的读权限，别外传。
- 不要把 `*.db`、登录目录、日志、带 Key 的截图发出去。
- 不要把服务暴露到公网。只在本机使用时保持 `127.0.0.1`；局域网共享模型时用 `--lan-api` 限定可信网段。

## License

MIT
