# CloudBase 云托管上线 · 精确执行清单（2026-12-06 核实版）

> 本文取代 `公网上线手册.md` §二A 的粗粒度描述。每条都来自当日官方原文或 CLI 3.9.5 源码只读审查。
> 标 `待实测` 的条目**没有**硬证据，不要当成已知。

## ✅ 已上线（2026-12-06 03:55 部署 radar-004，04:0x 公网验收）

| 项 | 值 |
|---|---|
| 公网地址 | **https://radar-360658-11-1436006948.sh.run.tcloudbase.com** |
| EnvId | `zippy-haddock-d7g98474ja983d18a`（上海 ap-shanghai，体验版 `baas_trial`，点数计费） |
| 环境到期 | **2027-06-06 23:59:59** —— 远晚于 12/19 决赛，无需续费 |
| 服务名 / 版本 | `radar` / **`radar-004`**（容器型，Dockerfile 云端构建；`cloudrun record list` 独立核对版本号 +1、流量 100%） |
| 规格 | **0.5 核 / 1 GiB**（默认建出来是 1 核 2 GiB，已用 `scripts/set_cloudrun_spec.py` 降档） |
| 实例数 | MinNum **0**（缩容到零）／ MaxNum **1**（SQLite 临时盘，多实例会分裂成多份库） |
| 注入环境变量 | `ENV=production`、`PORT=8000`、强随机 `JWT_SECRET`、`FORWARDED_ALLOW_IPS=*`；**LLM/知乎密钥现已注入主办方真实密钥**（03:55 首版曾故意留空，后已改）。2026-12-06 实测：`hot-topics` 返回 `zhihu_configured=true`，`copilot/ask` 200/14.4s、`opportunity-radar` 200/44.0s 且无 `demo` 降级标志 —— 评委无需自备任何 Key。**漂移核对请以「已注入」为准，按旧版「故意留空」核对会误判并清除线上密钥。** 改环境变量走 `scripts/set_cloudrun_env.py`（增量），**勿用 `deploy --env-params`（全量覆盖，会清空未列出的变量）** |
| 随包真实语料 | **2959 条**（8 空间，7 个满 375、chagee 334；≥1000 字 2800；真实链接 2959/2959） |
| 测试账号 | `judge+cafe0001@brandradar.demo` / `Radar2026Judge`（**登录时惰性预置** + 豁免沙盒清理；启动路径不建账号） |
| 验收 | `scripts/verify_public.py` → **16 项：14 PASS / 0 FAIL / 2 显式 SKIP**，证据 `docs/证据/公网验收实测.json`（逐条复算：PASS 14、SKIP 2；两条 SKIP 是「跨出口 IP 限流分桶」与「375px 零水平溢出」，后者另由浏览器实测覆盖）。**本行原写 13/0/3，与它自己引用的证据文件矛盾，已按证据更正。** |
| 平台侧流量证据 | `docs/证据/公网网关流量证据.json`（CLS 网关访问日志，**不是自测构造**）：5 小时窗口（12-06 00:49:56 → 05:49:56）**521 次真实到达请求**，**200×491 / 400×23 / 503×7**；网关侧耗时 **均 478.9 ms / 最大 30155 ms**。**7 次 503 全部是缩容到零后的冷启动首访**（`/api/health`×5、`/`×1、`real-login`×1），最大耗时 30155 ms 就是网关 30 s 超时；**剔除这 7 次冷启动后其余 514 次零 5xx、零 429**。23 次 400 全是**有意拒绝**：AI 无密钥降级（机会雷达 10 / 红蓝对抗 9）+ V17 真实空间虚构注入守卫（热榜雷达 2 / 监控运行 2）。其中 **20 次来自真实 Edge 浏览器**（人工打开页面走完整前端）。**无任何保活机器流量**——保活走平台定时扩缩容，不产生请求。复算脚本 `scripts/fetch_gateway_evidence.py`（需环境登录态）。 |

**服务默认域名直接可用，不需要 `tcb routes add`。** 实测首页/静态资源/API 全 200，
无中间页、无证书错误，首字节 0.16–0.23s。§二 里的 `routes add` 只在要绑自定义域名时才需要。

---

## 一、只有你本人能做的三步（其余我接手）

| # | 动作 | 入口 | 说明 |
|---|---|---|---|
| 1 | 开通云开发 + 完成服务角色授权 | https://tcb.cloud.tencent.com/dev | 勾服务条款、授权 `TCB_QcsRole` / `QcloudAccessForTCBRoleInAccessCloudBaseRun`。CLI 代替不了 |
| 2 | **领一次性兑换码**并创建**上海**免费体验环境，记下 **EnvId** | 购买页 https://buy.cloud.tencent.com/lowcode?buyType=tcb | 2026-01-16 起免费体验环境**必须凭兑换码创建**，每账号 1 个，**不是自动发货**。云托管**仅支持上海 ap-shanghai** |
| 3 | 让 CLI 拿到登录态 | 二选一，见下 | 推荐 A，不用把密钥贴进聊天 |

**第 3 步二选一：**
- **A（推荐，密钥不落聊天）**：我装好 CLI 后，你在终端跑一次 `tcb login`，浏览器扫码授权即可。之后我用同一登录态操作。
- **B（纯自动化）**：你在 https://console.cloud.tencent.com/cam/capi 创建云 API 密钥，把 SecretId/SecretKey **写进本机环境变量**（不要贴聊天）：
  `TENCENTCLOUD_SECRETID` / `TENCENTCLOUD_SECRETKEY`。CLI 3.9.5 支持从这两个环境变量取凭证，**不落盘**。
  （注意：`CLOUDBASE_API_KEY` 那条路径在 3.9.5 里是**死代码**，无调用点，别用。）

---

## 二、我接手后执行的命令（已逐条对过 CLI 3.9.5 源码与官方文档）

```powershell
npm i -g @cloudbase/cli --registry=https://registry.npmmirror.com
```

```powershell
tcb -v
```

```powershell
tcb env list --json
```

```powershell
tcb cloudrun deploy -e <EnvId> -s radar --source deploy_staging --port 8000 --min-num 0 --max-num 1 --open-access-types PUBLIC --force --wait --env-params "{\"ENV\":\"production\",\"PORT\":\"8000\",\"JWT_SECRET\":\"<强随机>\",\"FORWARDED_ALLOW_IPS\":\"*\"}"
```

> ⚠️ **这是首次部署的裸模板，不要拿它做重部署。** `--env-params` 是**全量覆盖**：
> 上面只列了 4 个变量，照抄重部署会把线上已注入的 `LLM_API_KEY` / `ZHIHU_ACCESS_SECRET` **一并清空**，
> 评委的 AI 与在线采集当场失效。重部署请走 `scripts/deploy_cloudrun.py`（读回现网 EnvParams 再透传），
> 单独改变量走 `scripts/set_cloudrun_env.py`（增量）。
>
> 2026-12-06 实跑修正：`--yes` **不是** `cloudrun deploy` 的合法参数（`--help` 里没有），跳过确认用 `--force`。
> `--open-access-types PUBLIC` 必须显式给，否则默认访问类型不含公网。
> **服务已存在时**还会弹交互式灰度询问，`--force` 不管它；非 TTY 下会静默吞掉整次部署（见坑 6）。
> PowerShell 里改用 `` echo "" | tcb cloudrun deploy ... ``；Git Bash 里用 `printf '\n' | CI=true tcb cloudrun deploy ...`。

```powershell
tcb routes add -e <EnvId> --data "{\"domain\":\"<默认域名>\",\"routes\":[{\"path\":\"/\",\"upstreamResourceType\":\"CBR\",\"upstreamResourceName\":\"radar\",\"enablePathTransmission\":true}]}"
```

```powershell
tcb domains ls -e <EnvId> --filter "DomainType=HTTPSERVICE" --json
```

```powershell
tcb cloudrun record list -e <EnvId> -s radar --json
```

### 三个必须知道的坑（都不是猜的）

1. **绝不能对仓库根 deploy。** `codeToZip` 只忽略 `logs`/`.git`/`node_modules`，
   **不读 `.dockerignore` 也不读 `.gitignore`**。直接 `--source .` 会上传实测 **356 MB**，
   **并把 `backend/.env` 明文传到腾讯云**。
   → 已生成干净暂存目录 `deploy_staging/`：**现构 36 个文件 / 22.49 MiB**（随语料重建而变，以本脚本现构为准，别照抄旧数），无 `.env`、无 `.db`，
   且已用生产模式冒烟验证过它能独立跑起来（首页 + 5 个静态资源 200、demo-login free 档、real-login 2959 条）。
   重建命令：`.\.venv\Scripts\python.exe scripts/build_deploy_staging.py --zip`

2. **网关路由必须 `enablePathTransmission: true`。** 默认 `false` 会**剥掉匹配前缀**，
   前端同源 `fetch("/api/v1/...")` 会全部 404。路径**不支持通配符**，用 `path: "/"`。

3. **`--port` 必须与容器真实监听端口一致。** 容器端口页原文：不一致会导致服务启动失败。
   本作 `CMD` 读 `${PORT}`，所以 `--port 8000` 与 `--env-params` 里的 `PORT=8000` 必须同值。

### 2026-12-06 实跑新发现的两个拦路坑（均已定位到源码/接口级）

**坑 4：`tcb login` 显示 `✔ login succeeded.`，但随后所有命令报 `AUTH_FAILED`。**
CLI 3.9.5 打包进去的写文件模块用「先写 `.~auth.json` 临时文件 → `fs.rename` 覆盖 `auth.json`」，
而 **rename 的回调把 `err` 丢掉了**（`fs.rename(tmp, file, function (err) { ...; cb() })`，`cb` 不带 err）。
Windows 上 rename 覆盖已存在文件失败时，**CLI 完全静默**，登录态看似成功实则没落盘。
现场证据：`~/.config/.cloudbase/auth.json` 只有 2 字节 `{}`，同目录 `.~auth.json` 有 1545 字节完整凭证。
处置：把 `.~auth.json` 的字节**直接覆盖写**回 `auth.json`（绕开 rename），`tcb env list` 立刻恢复。
不需要重新扫码，也不要为此去生成云 API 密钥。

**坑 5：新建环境首次部署报 `[CreateCloudRunServer] 云托管资源未开通`。**
体验版环境刚建好时**云托管模块尚未初始化**（`DescribeCloudRunEnvs` 里该环境 `Status: UNAVAILABLE`），
而 **CLI 3.9.5 没有暴露开通动作**（`tcb cloudrun` 只有 init/list/detail/download/delete/deploy/run/traffic/version/record/logs）。
开通接口在 **`tcbr` 服务、版本 `2022-02-17`**（注意不是 `tcb` / `2018-06-08`，用错版本报 `InvalidAction`）：

```powershell
tcb api tcbr InitializeCloudRunResource --api-version 2022-02-17 --body "{\"EnvId\":\"<EnvId>\",\"EnvType\":\"baas\"}"
```

`EnvType` 必填（体验版环境取 `DescribeCloudRunEnvs` 返回的 `EnvType`，本例 `baas`），缺它报 `MissingParameter`。
该接口**异步、幂等**，返回 `RequestId` 后需轮询 `DescribeCloudRunEnvs` 到 `Status: NORMAL` 再部署。
这一步**不需要**去控制台点授权，纯 API 可完成。

**顺带核实：CLI 不暴露规格与定时扩缩容，但 API 暴露 —— 而且要分两个接口，混用会静默失效。**

> **⚠ 2026-12-06 04:50 更正（此前这段是错的）**：旧稿写「`ServerBaseConfig` 支持 …/`TimerScale`」，
> 并给了 `CycleType`(none/daily/weekly/monthly) 的取值 —— **两点都站不住**。
> 实测把 `OperationMode` / `TimerScale` 塞进 `ServerBaseConfig`，接口**返回 RequestId 但一个字段都不落库**，
> 读回仍是 `alwaysScale` / `[]`。原因：官方 `UpdateCloudRunServer` 文档已把入参 `ServerConfig` 标为**「已废弃」**。
> `CycleType` 的那组取值来自非官方推断，官方数据结构页 `1243/75713` **只列字段不给枚举**。

| 要改什么 | 走哪个接口 | 入参 | 实测 |
|---|---|---|---|
| `Cpu` / `Mem` / `MinNum` / `MaxNum` / `InitialDelaySeconds` | `UpdateCloudRunServerConfig` | `ServerBaseConfig` | ✅ 生效 |
| **`OperationMode` / `TimerScale`** | **`SubmitServerConfigChangeDiff`** | **`Items`（`DiffConfigItem[]`）** | ✅ 生效，读回一致 |

`Items` 每项形如 `{"Key":"OperationMode","Value":"custom"}` 或
`{"Key":"TimerScale","TimerScale":[{"CycleType":"day","StartDate":"2026-12-07","EndDate":"2026-12-07","StartTime":"08:00:00","EndTime":"21:00:00","ReplicaNum":1}]}`。
`TimerScale` 六字段（`CycleType`/`StartDate`/`EndDate`/`StartTime`/`EndTime`/`ReplicaNum`）皆可选，
**枚举官方未给**；本作实际用 `"day"` 并把 `StartDate` = `EndDate` 收成单日，平台接受且读回一致。

官方两条配套约束（运行模式文档逐字）：**定时扩容只在「自定义」模式生效**；
「定时扩容的实例数需**大于**自动扩缩容的最小实例数」。本作 `MinNum=0` + 定时 `ReplicaNum=1` 满足。

另两条实测行为：
- 配置变更会**滚出新版本**（radar-004 → radar-005），但**复用同一镜像**，不重新构建、代码不变。
- 发布任务进行中再提交配置被拒：`ResourceInUse / 当前已有部署发布任务运行中`。

已封装成 `scripts/set_cloudrun_spec.py`：两个接口各管一段，本地先校验官方约束
（`Mem` 必须 = 2×`Cpu`、`MaxNum>1` 直接拒绝、定时副本数必须 > `MinNum` 且 ≤ `MaxNum`），
**写完强制读回核验，不一致非零退出**。契约由 `tests/test_v18_deploy_scaling.py` 钉死。
发布本身封装成 `scripts/deploy_cloudrun.py`（干净暂存 → 透传线上 EnvParams → 发布后核验版本号与扩缩容配置）。

**坑 6：对**已存在**的服务再 deploy 会弹交互式「Enable gray deployment?」，`--force` 不跳过它。**
非 TTY 下该提示会**静默吞掉整次部署**：进程退出码仍是 0、日志停在选项行，
但 `cloudrun record list` 里根本没有新版本 —— 只看 exit code 会误判「部署成功」。
处置：`printf '\n' | CI=true tcb cloudrun deploy ...`（回车选中默认的 No = 发布后自动切流量）。
**每次部署后必须用 `tcb cloudrun record list` 核对版本号真的多了一个**，别信退出码。

**坑 7：`tcb api` 默认服务/版本是 `tcb` / `2018-06-08`，云托管接口在 `tcbr` / `2022-02-17`。**
用错版本一律 `InvalidAction`，看起来像「接口不存在」，实际是版本没对上。
另：`DescribeCloudRunEnvs` 里体验版环境的 `Status` 长期是 `UNAVAILABLE`，
**它不代表云托管没开通** —— 开通成功的判据是 `CreateCloudRunServer` 能过，不是这个字段。
（我据此白等了 5 分钟轮询，实际早就开通好了。）

---

## 三、免费额度能撑多久（2026-12-06 按当日官方单价实算）

官方单价（当日价格页原文）：云托管 CPU **55 点/(核·时)**、内存 **32 点/(GiB·时)**、外网出流量 **800 点/GB**、
日志存储 **11.5 点/GB/天**、HTTP 调用 **30 点/万次**；**1000 点 = 1 元**，免费环境**每月 3,000 点**。

| 规格 | 每小时点数 | 3000 点可**常驻** |
|---|---:|---|
| 0.25 核 / 0.5 GiB | 29.75 | **100.8 小时 ≈ 4.2 天** |
| 0.5 核 / 1 GiB | 59.50 | 50.4 小时 ≈ 2.1 天 |
| 1 核 / 2 GiB（默认） | 119.00 | 25.2 小时 ≈ 1.05 天 |

12/6 → 决赛 12/19 共 **13 天 = 312 小时**，24/7 常驻需 **9,282 点** → **常驻撑不到决赛，4 天就烧完**。

**缩容到零（`--min-num 0`）才撑得到。**

> **⚠ 2026-12-06 02:00 更正：闲置观测期是「半小时」，不是 10 分钟。前面按 10 分钟算的会话数全部偏高 2 倍。**
> 官方两处口径不一致，取证后以**半小时**为准：
> - `cloud.tencent.com/document/product/1243/49177`（版本配置说明）逐字：
>   「连续半个小时无流量才将实例缩容到 0（避免流量偶然波动带来的误判）。再次冷启动时，可能有 30 秒服务延迟。」
> - `cloud.tencent.com/document/product/1243/77197`（服务设置）逐字：
>   「副本个数最小值为 0，当连续半小时没有通过域名调用服务时，版本将缩容到 0，不保留任何实例，不产生资源消耗。」
> - `docs.cloudbase.net/run/faq/server` 亦写「三十分钟无流量」。
> - 只有 `docs.cloudbase.net/run/deploy/configuring/autoscaling/about-instance-autoscaling` 写「闲置 10 分钟」。
> **实测站在半小时这边**：Pod `radar-002-66cdfb9fdd-q556z` 创建于 01:24:55，
> 末次域名访问 01:37，到 01:56（闲置 19 分钟）`DescribeCloudRunPodList` 仍返回 `TotalCount=1`、同一个 PodId。
>
> 另两条同页硬约束：
> - **是否有流量按「是否通过域名访问」判断**。容器内 `HEALTHCHECK` 打的是 `127.0.0.1`，**不算流量**，不会重置观测期（本作正好如此）。
> - **最小副本 0 只在「低成本」副本模式可设**；「高可用」模式最小副本不能为 0，会常驻计费。
> - `OperationMode="alwaysScale"` **不是**阻止缩容的原因：官方 `CreateCloudRunServer` 示例本身就是
>   `OperationMode="alwaysScale"` + `MinNum=0` + `MaxNum=5`（`cloud.tencent.com/document/product/1243/75712`）。
>   枚举取值 `noScale | condScale | alwaysScale | custom | manualScale`（数据结构页 1243/75713），
>   `noScale`=持续运行才是永不缩容的那个。**本作配置正确，无需改动。**

扣掉流量/日志/网关约 700 点后，留给实例存活约 **2,319 分钟**（0.5 核 / 1 GiB，59.5 点/时）：

| 每次浏览时长 | 每次占用实例（浏览 + **30 分钟**尾巴） | 可支撑访问会话 | 13 天平均每天 |
|---|---:|---:|---:|
| 5 分钟 | 35 分钟 | **66 次** | 5.1 次 |
| 10 分钟 | 40 分钟 | **57 次** | 4.4 次 |
| 20 分钟 | 50 分钟 | **46 次** | 3.5 次 |

降到 0.25 核 / 0.5 GiB（29.75 点/时）则翻倍：**132 / 115 / 93 次**。
初审 5 天里十几位评委各看 10 分钟 ≈ 15 次会话 ≈ 600 分钟 ≈ **595 点**，两种规格都够；
但**余量比按 10 分钟算时薄得多**，所以「不挂保活 ping」这条从建议升级为硬红线。

**「初审白天常驻」在 0.5 核下会超预算，不要照抄旧结论。**
旧稿按 0.25 核算的「5 天 × 8 小时 = 1,190 点」在 0.5 核下是 **2,380 点**，
加决赛当天 8 小时 476 点 + 流量日志 700 点 = **3,556 点 > 3,000**，会把环境烧停。
0.5 核下可行的窗口是 **每天 4 小时**：5 × 4 × 59.5 = 1,190，+ 476 + 700 ≈ **2,366 点**，留约 600 点余量。

**当前决策（2026-12-06 05:47 更新，推翻本节旧结论）：`MinNum=0` + `OperationMode=custom` + 一条定时扩缩容。**

> 旧稿写「保持 MinNum=0，**不配定时扩缩容**」，理由是点数撑不住。那条结论对**无界常驻**成立，
> 对**有界窗口**不成立，两者不是一回事。04:38 真冷态复测 **54.6 秒**才拿到第一个 200
> （其间网关返回 503），意味着评委久未访问后第一次点开看到的是错误页——这个代价必须买掉一部分。
>
> 已落库并读回核验的排期：
> ```
> TimerScale = [{CycleType: day, StartDate: 2026-12-06, EndDate: 2026-12-08,
>                StartTime: 07:30:00, EndTime: 20:00:00, ReplicaNum: 1}]
> ```
> 12.5h/天 × 3 天 = **37.5h × 59.5 = 2231 点**；07:48 实测已用 **302.51/3000**，
> 按剩余 37.2 小时暖机推算总耗约 **2515**，**留约 450–500 点**给 12/9–12/11 与决赛当天。
> 12/8 拿到真实用量后再决定是否延长（用量上报有 ≤2 天延迟，07:48 那个数还在补此前的滞后数据）。
>
> **实测坐实（不是「配上了」就算数）**：末次域名访问 05:00:27，到 **05:45:53**（45 分 26 秒零访问）
> 仍是同一个 PodId；CLS 聚合同窗口 `last_req=05:00:27` 交叉验证。
> 同时确认**历史版本不会被一起常驻**（004 于 05:11、005 于 05:21 各自按 30 分钟闲置回收）——
> 若按版本保活就是三倍烧点，预算根本不成立。
> **上下沿也验了**：撤掉覆盖当前时刻的窗口后 **101 秒缩容到零**（05:49:06），
> 窗口外持续为零；**07:30:00 整点在零域名访问下自动创建新 Pod**，07:32 Running，
> 07:48 窗口内首访 `GET /` **0.14–0.30 秒**。原始观测随包 `docs/证据/定时扩缩容保活实测.json`。
>
> 平台约束（实跑撞出来的）：多条定时的**时段不得重叠，跨日期也算重叠**，
> 连续多天同一时段必须合并成一条 `StartDate→EndDate` + 单个 `StartTime/EndTime`。

理由是下面这条硬约束——

**`EnableOverrun: false`（实测 `DescribeBillingInfo` 返回值）：免费点数用尽不会自动转付费，而是停服/隔离。**
字段官方定义就是「是否开启超过套餐额度部分转按量付费」（`document/api/876/34822`），
且计费概述明确**免费体验版不支持开启按量付费、不支持加购资源包**。
也就是说额度烧穿的后果不是扣钱，是**评委打开链接看到服务不可用**。
（「用尽即停服」没有单一逐字原文，是由字段定义 + 体验版不支持按量 + `Status` 含 `ISOLATE` 态推得，标为推断。）

### 怎么查真实用量与真实实例数（都是实测跑通的）

```powershell
tcb env usage -e <EnvId>
```
输出「当前计费周期 / 套餐内已用点数 / 各模块明细」。**注意口径**：它走 `DescribeCreditsUsage`（账单口径，合计封顶到套餐额度）；
把 `DescribeCreditsUsageDetail` 各模块相加会略低，配额打满时会显示「还剩几十点」而其实已用尽。

```powershell
tcb api tcbr DescribeCloudRunPodList --api-version 2022-02-17 --body "{\"EnvId\":\"<EnvId>\",\"ServerName\":\"radar\",\"PageSize\":50,\"PageNum\":1}"
```
**这是唯一能读到「当前实际运行实例数」的接口**：返回 `TotalCount` 与 `PodList[].PodId/Status/CreateTime`。
`MinNum/MaxNum` 只是**期望配置**，`DescribeCloudRunServerDetail` / `DescribeVersionDetail` 都没有实时副本数字段——
**读配置永远判不出是否真缩到 0**。判断冷启动就看 `PodId`/`CreateTime` 有没有换。
（该接口在官方 Node/Python SDK 里存在，但公开 API 文档中心没有独立文档页，属「SDK 有、文档未收录」。）

**用量统计延迟不超过 2 天，且统计完成后才扣点**（计费概述原文）。
实测 01:56 时 Pod 已连续运行 32 分钟，`tcb env usage` 里 **Cloud hosting 仍显示 0 点**、总用量只有 0.06 点（环境调用）。
**这不代表云托管免费**，只代表还没上报。**绝不能据此判断烧点速度。**

### 三条会让额度提前烧光的坑
1. **绝对不要挂无界的保活 ping / uptime 监控。** 那等于 24/7 常驻，4.2 天耗尽。
   **有界的平台定时扩缩容是另一回事**（见 §三 当前决策）：它按窗口保活、窗口外照常缩容到零，
   而且不产生任何机器流量，不污染「平台侧真实到达请求」这条证据。
   应用内自请求公网的保活方案写过又删了——它会掺进网关流量证据，且缩容到零后叫不醒自己。
2. **不要发布小程序。** 官方原文：免费体验版环境在小程序发布后，**到期时间变更为上线后第 15 天**，
   到期进停服隔离期，未转付费即销毁。我们只做 Web，不碰这条。
3. **用量统计延迟不超过 2 天**（官方原文），看到剩余点数时已经滞后，必须留余量、别卡着上限跑。

### 与额度无关、但可能让你到不了决赛的一条
免费体验环境的**初始有效期**当日文档未给数字（只写「手动续费每次 6 个月、仅到期前 1 个月内可操作」）。
**建环境后必须在控制台确认到期日晚于 12/19**；若不足，立刻手动续费 6 个月。

---

## 四、实测结论更新（2026-12-06 上线后逐条销账）

**已证实，不再是未知：**
- ✅ 云端构建**能**拉到 Docker Hub 的 `python:3.11-slim`，两次构建均成功（pip 走腾讯云内网镜像）。
- ✅ **11.97 MiB / 34 文件**的代码包上传无问题（官方未给上限数字，这是实测通过点，不是上限）。
- ✅ 云托管**服务自有默认域名不带中间页**：直连 200，首页 0.16–0.23s，静态资源 0.2s 级。
  （环境默认域名带中间页那条仍成立，两者不是一回事。）
- ✅ Node v25.9.0 + CLI 3.9.5 可用（登录、env、cloudrun、api 全部跑通）。

**仍未实测，别当已知：**
- 冷启动首访延迟的具体数值（缩容到零后第一次打开）。官方只说「取决于应用启动速度」。
  **第一次测量作废，原因值得记**：01:37 打出的 0.18s 看着像「冷启动很快」，
  但网关访问日志显示 **01:36:55 有一个真实 Edge 浏览器刚打开过页面**（`X-Org-Id: 38`，同出口 IP）——
  实例根本没闲置，那次测的是热态。**「我以为没人访问」不等于「真的没人访问」**；
  判断冷启动必须先用网关日志确认静默窗口，不能只看自己脚本的发起时间。
  **2026-12-06 03:06 第二次测量（这次是真的冷态，控制面 `TotalCount=0` 先确认）**：
  首访 t+30.3s → 503、t+63.5s → 503、t+72.8s → 503、**t+76.1s → 200**；
  Pod `CreateTime` 03:06:25（首访后 24 秒才被创建）。
  结论：**把固定评委账号预置改成后台线程 + `InitialDelaySeconds` 15→2 并没有解决冷启动 503** ——
  76 秒里大头是平台侧调度与容器拉起，不是应用启动。评委久未访问后第一次打开会连吃三个 503。
  这条从「未实测」升级为**已实测的已知风险**，处置见下方「冷启动对策」。
- ~~**`MinNum=0` 是否真的缩容到零**：`OperationMode="alwaysScale"` 含义未拿到官方原文~~
  **已销账（2026-12-06）**：§三 已逐字引用官方文档「连续半个小时无流量才将实例缩容到 0」，
  官方 `CreateCloudRunServer` 示例本身就是 `alwaysScale` + `MinNum=0`；
  且 03:06 控制面 `DescribeCloudRunPodList` 实测 `TotalCount=0`，**缩容到零已亲眼确认**。
  仍未坐实的只剩「体验版免费点数的实际扣费节奏」（用量上报有 ≤2 天延迟）。
- 跨出口 IP 的限流分桶：单机无法造第二个公网 IP，需手机流量复验。
  （网关日志已确认 `xff` 与 `sourceIp` 一致且等于真实客户端 IP，说明边缘**确实**透传了真实 IP；
   但「不同评委落到不同限流桶」仍需第二个出口 IP 才能坐实。）
- 免费点数在真实评委流量下的消耗曲线（官方用量统计延迟不超过 2 天，只能事后看）。

---

## 五、上线后我会逐条验的 8 项

见 `公网上线手册.md` §三。任何一条不过，不提交链接。