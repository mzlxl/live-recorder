# 直播录制系统（自用）

定时检查主播主页是否开播，开播后自动进入直播间，通过**系统音**录制直播音频（不抓流，规避风控）。

## 特性

- 任务配置页：主播主页 + 检查频率下拉（5/10/15/20/30/45/60/90/120 分钟）+ 扫描时段（时分、可跨天，起止相同为全天），启用/停用
- 产物汇总：每个任务对应产物列表，在线试听、下载
- 平台抽象：当前支持抖音，可扩展 B站/快手等
- 系统音录制：macOS=BlackHole / 浏览器内采集，Windows=VB-Cable / WASAPI 回环 / 浏览器内采集，Linux=PulseAudio monitor / 浏览器内采集；纯浏览器自动化，不碰流

## 目录结构

```
live-recorder-system/
├── app/
│   ├── main.py          # FastAPI 入口 + REST API
│   ├── db.py            # SQLite 数据层（任务/产物）
│   ├── scheduler.py     # APScheduler 定时调度
│   ├── executor.py      # 录制执行器（核心流程）
│   ├── stealth.py       # 浏览器指纹隐藏
│   ├── platforms/       # 平台抽象层（douyin）
│   └── recorder/        # 系统音录制层（mac/windows）
├── web/                 # 前端管理页
├── config.py            # 全局配置
├── run.py               # 启动入口
└── storage/             # 运行时数据（db + 音频产物）
```

## 一键初始化（推荐）

三端通用，幂等：已装的步骤自动跳过。首次启动前需设置管理员账号。

```bash
macOS / Linux:   ./install.sh            # 或 python3 install.py
Windows:         install.bat             # 或 python install.py

./install.sh --check        # 只体检，不改动
./install.sh --no-drivers   # 跳过虚拟声卡步骤
./install.sh --force        # 强制重装 playwright 浏览器
```

脚本自动完成的：创建 .venv → 装 pip 依赖 → 装 playwright chromium（Linux 补系统库）
→ 装 ffmpeg → 虚拟声卡（mac: BlackHole / Linux: PulseAudio null-sink 包含持久化配置 /
Windows: 检测 VB-Cable 并给出手动安装指引）→ 冒烟测试。

跑完：

```bash
.venv/bin/python run.py --setup-auth  # 首次使用，Windows 将解释器换成 .venv\Scripts\python.exe
.venv/bin/python run.py              # Windows: .venv\Scripts\python.exe run.py
# 打开 http://127.0.0.1:8000
```

仍需人工的一次性配置：macOS「多输出设备」、Windows VB-Cable 驱动安装。脚本会打印具体步骤。

## 手动安装

```bash
# 1. Python 3.10+，创建虚拟环境
python3 -m venv .venv
source .venv/bin/activate

# 2. 安装依赖
pip install -r requirements.txt

# 3. 安装浏览器
python -m playwright install chromium

# 4. 安装系统音虚拟声卡（二选一，见下）
```

### macOS：BlackHole

```bash
brew install blackhole-2ch
# 重启 Mac 后，在「音频 MIDI 设置」新建「多输出设备」= 内置扬声器 + BlackHole 2ch，
# 把系统输出切到该多输出设备（这样你也能同时听到直播声音）
```

### Windows：声卡（可选）

未安装 VB-Cable 也能录制：系统会自动用 Windows WASAPI 回环采集默认扬声器的系统输出；
若回环不可用则退回浏览器内音频采集。已安装 VB-Audio Virtual Cable 时，把「播放」默认设备设为 CABLE Input 即自动切换为虚拟声卡采集。

macOS/Linux 未配置虚拟声卡时会自动使用浏览器内音频采集，无需额外驱动。
录制优先使用系统 Chrome/Edge（Playwright 自带 Chromium 缺少 H.264/AAC 解码器，直播画面会停在「加载中」）：
Windows 自动探测常见安装路径，macOS 探测 `/Applications`，Linux 通过 `PATH` 探测 `google-chrome`/`chromium` 等。
可用 `RECORDER_BROWSER` 指定浏览器路径或 PATH 中的命令名。

### Linux：PulseAudio/PipeWire（轻量部署，headless 无需显示器）

```bash
# 1. 安装依赖
sudo apt install -y ffmpeg pulseaudio
python -m playwright install --with-deps chromium

# 2. 创建虚拟 sink（虚拟声卡）
pactl load-module module-null-sink sink_name=recording

# 3. 启动（自动 headless 模式）
export PULSE_SOURCE=recording.monitor
python run.py --setup-auth  # 首次使用
python run.py
```

## 启动

首次使用时，在项目根目录运行设置命令，按提示输入用户名和至少 10 个字符的密码。默认用户名是 `admin`。工作台使用这个管理员账号登录，页面提供退出操作。项目根目录的 `.auth.json` 只保存用户名、盐和密码哈希，由 Git 忽略。登录有效期为 12 小时，退出或重启服务后需要重新登录。

```bash
python run.py --setup-auth  # 首次使用或重置密码
python run.py
# 打开 http://127.0.0.1:8000
```

## 使用

1. 在工作台点击「新建任务」：填主播主页（抖音主页形如 `https://www.douyin.com/user/MS4w...`）、检查频率（5~120 分钟下拉）、扫描时段（仅时分，结束早于开始即跨至次日；起止填同一时间即全天）
2. 系统用单个全局扫描任务每分钟巡检，按各任务自己的检查频率和扫描时段判断是否触发检查（异步执行，不阻塞扫描）；开播即进入直播间录制，下播自动停止
   - 浏览器录制会检测实际音量。持续无声时在录音详情提示，并尝试恢复播放器音量和可用音轨。开头一直无声且达到音频超时（默认 300 秒）时结束本次并保留原始分片。已经采到声音的录音遇到静场时会继续录制。
3. 在工作台左栏选择任务，右侧切换录音并回听、读稿。「录音库」支持按任务筛选、下载和管理文件，「总览」汇总录制状态。

录音库和录音详情显示时长、音频大小、文稿字数及存储大小。字数包含标点，忽略空白字符。文稿大小为 SQLite 中保存的 UTF-8 JSON 字节数，包含时间戳。总览的累计录制时长和音频大小包含升级后删除的录制，升级前已删除的数据无法回填。剩余音频占用按录音目录内现存的音频文件计算，音频与文稿合计表示这两类产物的逻辑字节数。

## 录音与文稿

点停止后，任务和录音会先显示「正在停止录制」，采集结束后显示「正在保存」。浏览器收尾有超时保护，转码与音轨校验通过后才发布 M4A。保存失败且原始分片还在时，可从录音详情重试保存。

任务和录音库的录音详情都显示保存、转写和知识沉淀状态，以及失败原因和处理记录。只在失败且输入仍可用的阶段显示重试。仅删除音频后，列表会同时显示归档和沉淀状态。已关联知识库的完整文稿仍可继续沉淀，失败后可在录音详情中重试。已归档的录音不能重新保存或转写。

北京时间每天 02:00 扫描前三个自然日结束的录音，截止当天 00:00。失败且具备输入的阶段会独立异步补偿，每阶段每天最多一次、累计最多三次，超过窗口或次数后仍可手动重试。后台巡检会在执行超过 5 分钟无心跳时记录失败。Whisper 分块模式另外检查进度，连续 20 分钟不推进会结束本次尝试。旧执行不能覆盖新的尝试结果。

录制中每满 `RECORDER_PART_SECONDS`（默认 1 小时）会封存一段独立音频并立即入队转写，无需等任务停止；各段合并后的完整录音仍可正常回听。任务录音列表按「开始 / 已录制」与「大小 / 字数」两行展示，已录制时长按开始时间实时计算并扣除暂停时段。在工作台的任务录音、总览的最近录音或录音库里，可查看排队、正在转写和完成状态。新转写和历史文稿都使用 OpenCC 离线转换为简体中文，历史录音无需重新识别。文稿每页加载 30 段，点击「复制全文」时才读取全文。点播和逐句回听使用浏览器的 HTTP Range 请求，打开详情时不预下载音频。失败详情提供重试；升级前的录音可以手动生成文稿。录音默认与关联文稿一起删除。

直接使用 Python 的已有部署，更新代码后在项目虚拟环境执行 `python -m pip install -r requirements.txt`，再启动服务。Docker 部署重新构建镜像即可。OpenCC 随 Python 包附带词典，无需额外的系统组件。

**转录引擎**（录音库工具栏的「转写」按钮配置，全局生效）：

- 硅基流动使用 OpenAI 兼容的 `/v1/audio/transcriptions` 接口和 `FunAudioLLM/SenseVoiceSmall` 模型。录音封存后，云端转写按最多 5 分钟的音频片上传。长音频使用临时压缩副本，每片成功后写入断点。没有可立即切换的备用时，云端临时断连会有限次重试。分段失败后可从断点续跑。云端不返回时间戳，逐句回听采用每片内按字数分配的近似时间。
- 配置 Key：在部署目录 `.env` 设置 `RECORDER_SILICONFLOW_API_KEY`，或在 `.model-settings.json` 中把 `base_url` 指向硅基流动并填写 `api_key`。专用环境变量优先；仅当 `.model-settings.json` 的 `base_url` 含 `siliconflow` 时复用其 Key，避免用错其他服务的凭证。可选 `RECORDER_SILICONFLOW_MODEL` 改模型，`RECORDER_PART_SECONDS` 改分片秒数（默认 3600）。
- Groq 使用官方转写接口和 `whisper-large-v3-turbo`，复用最多 5 分钟的音频分片和转写断点。将专用 Key 写入部署目录 `.env` 的 `RECORDER_GROQ_API_KEY` 并重建容器，随后可在「转写」设置中选择 Groq。免费档单次上传小于 25 MB，并受账号的音频时长和调用速率限制。
- Cloudflare 使用 Workers AI 的 Whisper Large v3 Turbo。创建 Workers AI API Token 后，在部署目录 `.env` 中设置 `RECORDER_CLOUDFLARE_ACCOUNT_ID` 和 `RECORDER_CLOUDFLARE_API_TOKEN`，重建容器后即可在「转写」设置中选择。Cloudflare 使用最长 1 分钟的 MP3 分片，优先使用服务返回的时间戳。
- 初始默认引擎为硅基流动，备用为自研本地。默认必须选择，备用可设为「无备用」，两者必须不同。默认引擎失败后在本次处理内尝试备用。Linux 本地转写优先让录制使用资源，资源释放后直接跑备用。两路均失败时进入原有定时补偿。
- 分片随录音一并删除（含「仅保留文稿」归档）；分片生成失败时云端转录会自动回退到整体文件现切。

桌面默认复用本地 `whisper` 命令和多语言 `small` 模型。如果尚未安装，可在 Python 虚拟环境中运行 `python -m pip install openai-whisper`，并确保 ffmpeg 可执行。首次使用时 Whisper 会下载模型；已有缓存可离线使用。可用 `RECORDER_WHISPER` 指定命令的绝对路径，用 `RECORDER_WHISPER_MODEL` 选择模型。默认单任务、双 CPU 线程，服务重启后自动重新领取任务。

### 录音库清理

在「录音库 → 批量管理」勾选录音，或全选当前筛选结果，再点击「删除所选」。单条录音在详情中点击「删除录音」。确认时可改选「仅删除音频」；文稿及原有时间戳保留下来，可以继续阅读、复制，也可手动删除文稿。

顶部「新建任务」左侧的「定时清理」可从工作台、录音库和总览打开，也可直接访问 [定时清理设置](http://127.0.0.1:8000/?settings=cleanup#recordings)。该设置保存全局策略，默认开启，每天北京时间 03:00 删除结束超过 30 天的录音与文稿。可更改保留天数、执行时分、删除内容或关闭任务。服务需要在执行时间运行；保存设置后从下一次计划时间生效。自动清理会跳过正在录制、排队转写、正在转写及已仅保留文稿的记录。选择保留文稿时，尚无完整文稿的录音也会跳过。最近一次执行结果可在设置中查看。

## 知识库

在工作台的「知识库」页建库，再在新建或编辑录制任务时选择目标库。录音开始时记录归属，改绑只影响后续录音。关联录音的已转写段落会在录制中增量入库，无需等整场结束，可按任务及日期搜索原文、提问和查看场次纪要。点击引用可定位原文，有音频时可跳转回听。

全文检索无需模型服务。要启用 AI，在**部署目录根目录**（与 `compose.yaml` 同级）创建 `.model-settings.json`。在 Linux 上建议先执行 `umask 077`，已有文件用 `chmod 600 .model-settings.json` 收紧权限。

```json
{
  "base_url": "https://provider.example/v1",
  "api_key": "替换为服务商 API Key",
  "chat_model": "替换为服务商的聊天模型 ID",
  "embedding_model": ""
}
```

- `base_url` 是服务商的 OpenAI 兼容 API 基础地址，例如以 `/v1` 结尾的地址。`api_key` 用于服务端鉴权。
- `chat_model` 用于对话、纪要和候选知识条目。`embedding_model` 留空则使用关键词检索，填写后启用语义搜索。
- 可选的 `"tool_calling": false` 可关闭模型工具判断。默认只在意图不明确时，使用 OpenAI 兼容的 `tools` 接口让模型提出检索词。工具不受支持或返回无效参数时，回退到现有检索。更换支持 Chat Completions 的服务商时可直接修改 `base_url`、`api_key` 和模型名称。
- Docker Compose 部署执行 `docker compose -f compose.yaml -f compose.model.yaml up -d --build --wait recorder`，把配置文件**只读挂载**到容器。Linux 部署也可在宿主机的 `.env` 设定 `COMPOSE_FILE=compose.yaml:compose.model.yaml`，后续沿用普通的 `docker compose up`。如果通过编辑器替换了宿主机文件，请重新创建容器以重新挂载。
- 直接运行 Python 时自动读取根目录文件。读取优先级是根目录文件、旧版 `storage/.model-settings.json`、下表的环境变量。没有配置时，标准 Compose 部署和知识库全文检索仍可用。

配置只在服务端管理，工作台只显示启用状态。`.model-settings.json`、`.auth.json` 和 `.env` 均已加入 Git 忽略规则，请按敏感信息管理这些文件和备份。

| 环境变量 | 用途 |
| --- | --- |
| `RECORDER_AI_BASE_URL` | 服务商的 OpenAI 兼容 API 基础地址，如 `https://provider.example/v1` |
| `RECORDER_AI_API_KEY` | 有对应模型权限的 API Key，仅在服务端使用 |
| `RECORDER_AI_CHAT_MODEL` | 聊天模型名称，启用纪要、候选知识条目和问答 |
| `RECORDER_AI_EMBEDDING_MODEL` | 可选的向量模型名称，启用关键词与语义混合搜索 |

配置模型后，相关文稿片段、最近对话和检索查询会发送给模型服务商，实际额度和费用以服务商为准。明确的问候和致谢直接回答，明确的直播问题直接查当前库，模糊问题最多另发一次模型请求决定是否检索并改写关键词。检索范围由页面选择和后端校验决定。对话中的「昨晚的直播」「昨天的录音」等会按服务时区的录音开始时间筛选。「昨晚」为昨天 18:00 至今天 06:00，不含 06:00。识别出的时间与页面筛选取交集，文稿中谈论的时间仍由模型理解。页面显示判断、检索和生成进度，流式模型的正文逐段显示，结束后生成可点击的原文引用。聊天成功后，问题、完整回答和引用会保存在服务器的 SQLite 数据库，按知识库和会话分别存放。刷新页面会打开当前所选知识库的最近会话，也可从「历史会话」打开旧会话和加载更早消息。新会话保留原来的对话，续问只使用当前会话最近 4 轮。模型失败、中断造成的不完整回答和单独搜索原文不会写入一轮对话。向量失败时仍可做全文搜索。聊天模型不可用时，问答会返回找到的原文。后台模型失败可在归档场次列表中重试。

知识库引用随原文稿保留。要长期积累，请将「定时清理」设为仅删音频、保留文稿，或延长保留期。删除录音及文稿也会清除该场次的纪要、片段和索引。已经保存的历史回答及引用摘录会保留，原录音被删除后无法从引用跳回原文。

## 定时任务与 AI 直播日报

「定时任务」里的 AI 直播日报默认运行时间为北京时间 10:00，在页面勾选「每天运行」并保存后生效。日报复用知识库聊天模型，按文稿片段的实际时间选取前一天的内容。跨午夜的直播将片段归入对应的日期。直播精选最多 10 条，每条有标题、50 字以内的摘要、300 字以内的明细，以及主播或任务名、北京时间和录音编号。尚未转写的场次计入报告的覆盖提示。

同一份 HTML 另有「AI 外部精选」，从 Hacker News、OpenAI、GitHub Changelog、Simon Willison、Product Hunt 和 Startups for the Rest of Us 的公共搜索和订阅源中选取前一天发布的条目。每期最多 10 条，按实际内容归入核心新闻、AI 玩法、热点与新品、创业与变现，每条附原文链接和北京时间。部分来源失败时会在报告标明，有外部精选的日期即使没有直播文稿也会生成日报。没有可发内容时在面板记录状态。

面板可以按日期手动运行、查看 HTML 和重试上传。HTML 保存在 `storage/digests`。发布失败时保留本地报告，重试复用这份 HTML。同日同名文件会先回读校验，确认内容一致后复用链接。

钉钉发布使用 [钉钉 Workspace CLI](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli) 的独立可执行文件。Compose 在 `storage/.digest-dws` 下放置对应平台的可执行文件和凭证目录，服务端 `.env` 配置如下：

```dotenv
RECORDER_DIGEST_FOLDER_URL=https://alidocs.dingtalk.com/i/nodes/实际目录节点ID
RECORDER_DIGEST_WORKSPACE=实际文档空间ID
RECORDER_DIGEST_DWS=/opt/recorder/storage/.digest-dws/dws
RECORDER_DIGEST_DWS_HOME=/opt/recorder/storage/.digest-dws/home
```

在运行日报的环境用 `dws auth login --device` 授权能写入目标目录的账号。Compose 环境请在容器内以与日报相同的 `HOME`、`XDG_CONFIG_HOME`、`XDG_DATA_HOME` 和 `DWS_DISABLE_KEYCHAIN=1` 登录，凭证目录只对运行账号开放。直接运行 Python 时可以使用系统 `PATH` 上的 `dws` 和当前登录态。只需本地报告时，目录和文档空间变量留空。钉钉保存的是原始 HTML，桌面和手机端的打开方式取决于钉钉客户端。

## 部署

### 一键部署

在项目根目录运行 `deploy.py`。本地开发机上会提交改动 → `git pull --rebase` → `git push` → 通过 `ssh tc` 连接服务器的 `~/live-recorder-system` → `git pull --ff-only` 与 `docker compose up -d --build --wait` → 检查健康状态并打印日志。

如果脚本本身就在服务器上运行，会自动识别为服务器模式：跳过提交、推送和 `ssh`，直接在当前目录 `git pull --ff-only` 并重新部署，然后检查健康状态和日志。识别依次看三条线索：脚本所在目录是否为 `--remote-dir`（默认 `~/live-recorder-system`）、`ssh tc hostname` 是否与本机主机名一致、当前目录是否正运行着 `recorder` 容器；任一命中即按服务器处理。`ssh tc` 不通时会自动跳过主机名比对，不依赖 IP 或密钥。也可用 `--on-server` / `--local` 强制指定。服务器模式下若工作区有未提交改动会直接报错，不会覆盖。

```bash
python deploy.py                     # Windows；macOS/Linux 用 python3 deploy.py
python deploy.py -m "修复录制状态"    # 指定提交说明，不交互
python deploy.py --dry-run           # 只打印会执行的命令，不改动任何东西
python deploy.py --on-server         # 明确按服务器模式运行
python deploy.py -f                  # 强制部署：跳过部署前停录与保存等待
```

真实部署前会调用服务 API 停止所有正在检查/录制的任务，并等到对应的录音全部保存完成后才执行重新部署，避免容器重启时丢文件。守卫在服务器上运行，需要管理员密码：用 `--password`、`RECORDER_DEPLOY_PASSWORD` 环境变量或交互输入提供；用户名默认从部署目录的 `.auth.json` 读取，也可用 `--username` 指定。`.auth.json` 只存密码哈希，无法还原密码。默认最多等待 900 秒（`--stop-timeout`），保存失败或超时会中止部署；确认可以接受丢文件时加 `-f` / `--force` 跳过守卫。dry-run 与 `--force` 都不需要凭据。

本地模式需要已配置 `ssh tc` 别名；脚本只使用这个别名，不保存 IP 或密钥。它使用 `git add -A` 提交所有未忽略的改动；无改动时跳过提交，变基冲突会停下并提示如何处理。可用 `--host`、`--remote-dir`、`--remote-branch`、`--deploy-command`、`--health-url`、`--skip-health`、`--logs-command`、`--skip-logs` 调整行为，也支持对应的 `RECORDER_DEPLOY_*` 环境变量。默认部署命令带 `--build`，但 Docker 只重建变化的层，并非每次全量重建；服务器若不用 Compose，用 `--deploy-command` 换成实际的重新部署命令即可。

服务器拉取使用 HTTP/1.1 并对低速连接设上限，遇到 `GnuTLS recv error (-110)` 等瞬时网络中断会自动重试（默认 3 次、间隔 3 秒，可用 `--git-retries` / `--git-retry-delay` 或 `RECORDER_GIT_RETRIES` / `RECORDER_GIT_RETRY_DELAY` 调整）。所有远程命令都有硬超时：整体部署默认 1800 秒（`--cmd-timeout` / `RECORDER_CMD_TIMEOUT`）、本地 git 操作默认 300 秒（`--git-timeout` / `RECORDER_GIT_TIMEOUT`），防止半开连接或 `compose --wait` 无限挂起；超时会中止部署并明确报错，不会静默卡死。若服务器长期无法访问 GitHub，可在服务器上把 remote 改为 SSH（`git remote set-url origin git@github.com:mzlxl/live-recorder.git`，需先配置部署密钥），从根本上避开 HTTPS/TLS 问题。

### 小内存 Linux 的 Docker Compose 部署

服务器需要 Git、Docker 和 Docker Compose v2 或更新版本。Compose 默认限制为 2 核、1792 MiB 内存（内存加交换上限 2304 MiB），给同机服务留出资源；`.env` 中的 `RECORDER_CPUS` 不能超过服务器实际核数，否则 Docker 会拒绝启动。内存紧张时可下调 `RECORDER_MEMORY`，或把 `RECORDER_MAX_CONCURRENT` 设为 2 减少并发浏览器实例。镜像内置 Chromium、ffmpeg、sherpa-onnx 和 whisper.cpp，使用浏览器采集。转录默认优先 SenseVoice int8，模型文件不齐时自动回退 whisper.cpp。

在服务器执行：

```sh
git clone https://github.com/mzlxl/live-recorder.git live-recorder-system
cd live-recorder-system
python3 run.py --setup-auth
mkdir -p models storage
curl -fL --retry 2 -o models/ggml-small-q5_1.bin.part https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small-q5_1.bin
echo 'ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb  models/ggml-small-q5_1.bin.part' | sha256sum -c - &&
  mv models/ggml-small-q5_1.bin.part models/ggml-small-q5_1.bin
mkdir -p models/sensevoice
curl -fL --retry 2 -o models/sensevoice/model.int8.onnx \
  "https://modelscope.cn/api/v1/models/poloniumrock/SenseVoiceSmallOnnx/repo?Revision=master&FilePath=model.int8.onnx"
curl -fL --retry 2 -o models/sensevoice/tokens.txt \
  "https://modelscope.cn/api/v1/models/poloniumrock/SenseVoiceSmallOnnx/repo?Revision=master&FilePath=tokens.txt"
echo 'c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51  models/sensevoice/model.int8.onnx' | sha256sum -c -
docker compose up -d --build --wait
docker compose ps
```

服务器只有 Docker 时，可以先运行 `docker compose build`，再在项目根目录用镜像设置账号：

```sh
docker run --rm -it --user "$(id -u):$(id -g)" \
  --mount "type=bind,source=$PWD,target=/setup" \
  -e RECORDER_AUTH_FILE=/setup/.auth.json live-recorder:local python run.py --setup-auth
```

### 维护管理员账号

在宿主机的部署目录运行以下命令，确认替换后输入用户名和新密码。使用原用户名即可只改密码。密码至少 10 个字符。

```sh
cd ~/live-recorder-system
python3 run.py --setup-auth
docker compose up -d --force-recreate --wait recorder
```

`.auth.json` 位于部署目录，包含用户名和密码哈希，容器只读挂载。设置命令会原子替换文件，上面的重建命令会挂载新文件并使旧会话失效。请在没有录制或转写任务运行时重建服务。

如果服务器无法下载模型，可从已下载的机器用 SCP 传入 `models/`，核对同一 SHA-256 后启动。国内需要构建镜像时，可为构建命令设置 `DEBIAN_MIRROR=https://mirrors.tuna.tsinghua.edu.cn` 和 `PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`。

容器在内部监听 8000，Compose 默认将其发布到服务器的 `127.0.0.1:8888`。该地址只接受服务器本机的连接。即使云安全组放行 8888，公网 IP 上的同一端口也无法访问。远程访问可在客户端建立 SSH 隧道，将 `tc` 换成实际的 SSH 主机名或别名。

```sh
ssh -N -L 8888:127.0.0.1:8888 tc
```

浏览器打开 [录制工作台](http://127.0.0.1:8888)。已有部署可通过仓库根目录的 `.env` 中的 `RECORDER_PUBLISHED_PORT` 覆盖默认端口。修改后执行 `docker compose up -d --wait`，并同步修改隧道的远端端口。镜像源以及 `RECORDER_CPUS`、`RECORDER_MEMORY` 和 `RECORDER_MEMORY_SWAP` 也可写入 `.env`，最后一项是内存与交换空间的合计上限；三项默认按服务器 2 核调整为 2 核 / 1792m / 2304m。

公网访问请保留默认回环绑定，由 HTTPS 反向代理将所有路径转发至 `http://127.0.0.1:8888`，并保留原始 `Host` 请求头。在 Compose 的 `.env` 设置 `RECORDER_AUTH_SECURE_COOKIE=1`，执行 `docker compose up -d --wait`，随后通过 HTTPS 域名登录。普通本机访问和 SSH 隧道使用默认值。

Chromium、ffmpeg、OpenCC、sherpa-onnx 和 whisper.cpp 依赖均随镜像安装。SenseVoice 的 `model.int8.onnx`、`tokens.txt` 与 whisper.cpp 的量化模型都保存在宿主机 `models/`，整个目录以只读方式挂载进容器。可用 `docker compose ps` 或 `curl -fsS http://127.0.0.1:8888/healthz` 查看服务健康状态，登录工作台后可查看采集组件状态。

从同一目录更新和查看日志：

```sh
git pull --ff-only
docker compose up -d --build --wait
docker compose logs --tail 100 recorder
```

### 数据持久化与旧卷迁移

宿主机部署目录的 `storage/` 挂载到容器的 `/opt/recorder/storage`。SQLite 位于 `storage/recorder.db`，文稿在 SQLite 内，音频位于 `storage/recordings/`。容器重启、重新构建或重新创建后会继续读取这两个宿主机挂载。迁移到新机器时，保留同一个 `.auth.json`，并复制整个 `storage/`。备份前应等待录制和转写结束并停止容器。

从旧版 `recorder-data` 命名卷升级时，先更新代码和设置管理员账号，保留旧容器以查到原卷名。确认没有录制或转写运行，且宿主机 `storage/` 为空后，在部署目录用同一个 Shell 执行以下命令：

```sh
set -e
old_container=$(docker compose ps -q recorder)
test -n "$old_container"
old_volume=$(docker inspect --format '{{range .Mounts}}{{if and (eq .Destination "/opt/recorder/storage") (eq .Type "volume")}}{{.Name}}{{end}}{{end}}' "$old_container")
test -n "$old_volume"
mkdir -p storage
test -z "$(find storage -mindepth 1 -print -quit)"
docker compose build recorder
docker compose stop recorder
docker run --rm \
  --mount "type=volume,source=$old_volume,target=/old,readonly" \
  --mount "type=bind,source=$PWD/storage,target=/new" \
  --entrypoint sh live-recorder:local -ec 'test -s /old/recorder.db; cp -a /old/. /new/'
docker compose up -d --wait recorder
```

登录后核对原有任务、文稿和录音，再决定何时清理旧卷。旧卷可作为迁移前的备份。

Linux 轻量模式优先使用 sherpa-onnx 的 SenseVoice int8：将 `RECORDER_SENSEVOICE_DIR` 指向包含 `model.int8.onnx` 和 `tokens.txt` 的目录（Docker 默认 `/models/sensevoice`），CPU 双线程，按 30 秒分块、块尾低能量切分，开启 ITN 并使用 `language=zh`。模型文件不齐时自动回退 whisper.cpp；在 `.env` 中设 `RECORDER_SENSEVOICE_DIR=` 可强制回退。直接运行 Python 时也可安装 `pywhispercpp==1.5.1` 并把 `RECORDER_WHISPER_CPP_MODEL` 设为量化模型完整路径。macOS 和 Windows 使用本地 Whisper 命令。轻量模式在独立进程中转写，优先检查和录制直播，浏览器和识别模型轮流占用资源；每块的文稿及进度一起写入 SQLite，重启从已保存的位置继续。长时间连续直播的吞吐量取决于 CPU 和发言密度，应按实机处理耗时判断队列能否追上录制。

## 自动化验证

```bash
python -m unittest test_processing    # 夜间窗口、限次补偿、失联防覆盖、归档和真实音频重封装
python -m unittest test_concurrency   # 并发槽位上限、超限拒绝、事件清理与轻量模式资源门
python -m unittest test_transcription # 检查排队、恢复、失败重试和语句时间戳
python -m unittest test_cleanup       # 检查清理期限、文稿保留和删除失败后的数据
python test_library_ui.py             # 在三个浏览器引擎验收单条、批量删除和策略设置
python test_knowledge.py              # 用临时录音和模型替身验收混合检索、问答和引用回听
python test_e2e.py                  # 使用独立临时库，要求测试主播正在开播
python verify_recording.py            # 两种采集模式：采集 → 转码 → 解码/音量/播放检查
python verify_recording.py --file 路径 # 只验证某个产物能否正常打开播放
```

## 关键配置（config.py / 环境变量）

| 变量 | 默认 | 说明 |
|------|------|------|
| RECORDER_PORT | 8000 | 服务端口 |
| RECORDER_MAX_DURATION | 43200(12h) | 单次录制时长上限（秒） |
| RECORDER_POLL_INTERVAL | 30 | 下播轮询间隔（秒） |
| RECORDER_MAX_CONCURRENT | 3 | 最大并发录制数；超出时手动触发返回 409，定时扫描跳过本次 |
| RECORDER_HEADLESS | Linux=1 其他=0 | 是否 headless（无头）运行浏览器 |
| RECORDER_FFMPEG | 自动探测 | ffmpeg 路径，PATH 中找不到时手动指定 |
| RECORDER_BROWSER | 自动探测 | 浏览器可执行文件路径或 PATH 中的命令名（系统 Chrome/Edge 优先） |
| VBCABLE_DEVICE | 自动探测 | Windows 采集设备名，如 `CABLE Output (VB-Audio Virtual Cable)`，自动匹配失败时手动指定 |
| BLACKHOLE_DEVICE | none:BlackHole 2ch | macOS 采集设备名（avfoundation 格式） |
| PULSE_SOURCE | recording.monitor | Linux 录制源（PulseAudio monitor） |
| RECORDER_SENSEVOICE_DIR | Docker=`/models/sensevoice` | SenseVoice 模型目录；置空或文件不齐时回退 whisper.cpp |
| RECORDER_WHISPER_CPP_MODEL | Docker=`/models/ggml-small-q5_1.bin` | whisper.cpp 量化模型完整路径（回退用） |

## 架构说明（轻量）

单进程架构：`python run.py` 一个 uvicorn 进程同时提供 REST API、前端静态页、定时调度与录制执行，无需前后端分离、无需数据库服务（SQLite 单文件）、无需消息队列。最多 3 路并发录制（可由 `RECORDER_MAX_CONCURRENT` 调整），每路独立浏览器实例与采集器；第 4 路直接拒绝：手动触发返回 409，定时扫描跳过本次等待下个周期。为避免共享虚拟声卡/系统回环串音，只要已有其他任务在录，新任务就强制使用浏览器内采集（Web Audio/MediaRecorder）；单路时仍按原逻辑优先系统声卡。Linux whisper.cpp 轻量模式下，并发录制作为整体与转写/保存 worker 互斥。部署需 Python + ffmpeg + chromium；虚拟声卡驱动仅单路系统音模式需要。Compose 默认资源按服务器 2 核调整为 2 核 / 1792m，可通过 `.env` 中的 `RECORDER_CPUS`、`RECORDER_MEMORY` 覆盖，且 CPU 值不得超过服务器实际核数。

## 说明与风险

- 本系统为**自用**录制工具，仅录直播音频，不抓流、不绕过平台防盗链
- 录制他人直播内容仍涉及著作权，请勿传播或商用
- 浏览器自动化仍可能有残余风控风险，已做指纹隐藏 + 低频调度；建议检查频率 ≥10 分钟
