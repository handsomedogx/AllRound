# AllRound Windows 工作站

AllRound 复用相邻 MiniSkydive 仓库的 Windows 原生悬浮条和 Python 执行引擎。悬浮条负责下达任务、查看当前动作和停止。点击悬浮条的时钟图标可打开原生「会话与执行记录」窗口，网页仍可选用。第一阶段只接 Windows 主屏幕。无需官方 EXE、APK、ADB 或单独启动 8790 服务。

## 开始使用

此电脑已安装运行环境。双击启动脚本后，桌面底部会出现可拖动的置顶悬浮条。[网页会话记录](http://127.0.0.1:18790/) 可按需打开，关闭页面不影响任务执行。

| 入口 | 用途 |
| --- | --- |
| [start-live.bat](start-live.bat) | 启动桌面控制模式并打开悬浮条。自由文字任务会向模型发送主屏幕截图、指令与同会话近期摘要，可实际控制键盘、鼠标和应用。 |
| [start.bat](start.bat) | 本地模式，只能使用五条内置指令，不调用模型。 |
| [stop.bat](stop.bat) | 停止后台服务。只关闭浏览器时，服务仍继续执行。 |
| [backup.bat](backup.bat) | 在线备份两个模式的会话数据库，逐个校验，不上传到 Git。 |
| [configure.bat](configure.bat) | 在记事本中编辑本机的 `.env`。首次使用从 [.env.example](.env.example) 创建。更换配置后先停止，再重新启动桌面控制模式。 |
| [check.bat](check.bat) | 在隔离数据目录测试控制台、队列、模型适配和取消流程，不联网调用模型或操作桌面。 |
| [upstream.bat](upstream.bat) | 对比当前 MiniSkydive 与官方 `origin/main` 的提交号。默认只读。 |

在悬浮条输入 **测试视觉模型** 并回车，即可用合成图片验证模型能否识别红色圆形，执行器为模拟模式。**检查运行环境** 和 **查看屏幕尺寸** 读取本机信息。**打开计算器** 和 **打开记事本** 是固定的 Windows 操作，直接走上游执行器。本地模式将视觉测试换成 **测试任务链路**，使用脚本模型验证指令解析、模拟点击和复核。

### 悬浮条

- 右侧从左到右依次为新会话、最近会话、会话与执行记录、工作站设置。输入框获得焦点时，Ctrl+N 新建会话，Ctrl+H 打开当前会话的原生窗口。重启后默认选中最近的会话，开始无关工作前可新开会话。
- 看悬浮条左侧判断任务是否结束。执行时显示「执行中」，停止请求等待 Windows 收尾时显示「停止中」。仅单步成功时仍是执行中。全部任务结束后保留最近一次结果「已完成」「已失败」「已取消」或「已中断」，回复卡片消失后仍然可见。「未连接」表示暂时无法确认状态。
- 进度卡片显示任务、耗时和最近一个已执行的动作。点「详情」进入该任务的原生记录。短动作可能在两次刷新之间完成，可在会话记录中展开查看。设置中可以查看当前模式和模型。
- 模型在生成动作或复核结果时，若接口返回了思考文本，悬浮条上方会实时显示并自动滚动。可点「收起思考」临时收起，向上滚动可暂停跟随，点「回到最新」恢复。点齿轮可关闭「实时显示模型思考」，选择仅保存在本机，独立于历史记录开关。
- 左侧麦克风默认关闭。手动点击开始单次本地听写，再点一次结束，最长 20 秒。首次缺少语音模型会提示是否下载约 230 MB 的 SenseVoice，下载完成后需再次点击才开启录音。音频只在本机处理，识别结果填入输入框，回车后才发送。网页不申请麦克风权限。
- 设置中的「退出悬浮条」只退出 UI，使用原启动脚本即可重新打开。要一起停止后台服务，请运行 stop.bat。

桌面控制模式下，可输入“只描述当前窗口，不点击任何按钮”作为第一条自由文字任务。文字描述本身无法强制模型只读，测试时请使用非敏感桌面。按 **Esc** 或点击队列中的 **停止** 可中断当前任务。已发给系统的操作无法撤销，排队中的其他任务会继续。

## 任务历史

- 原生窗口左侧按关键词搜索标题、指令、结果或报错，右侧按时间查看指令、执行过程、状态、耗时和结果。点「展开过程」查看逐步记录，右键可复制消息。顶栏显示全局执行状态和结束时间，点「查看」可跳到对应会话。
- 在底部输入框按 Ctrl+Enter 续发，也可以点「在悬浮条继续」回到桌面。浏览历史本身不会提交任务。重试会新建一轮并保留原记录。重命名只改变会话标题。删除会话需要确认，会永久删除该会话的所有轮次和步骤，有任务在执行或排队时不可删除。
- WebUI 继续使用同一套本机接口和数据库，无需浏览器即可使用原生窗口。尚未开启远程管理。
- 两个模式各自使用 `data/local/tasks.sqlite3` 和 `data/live/tasks.sqlite3`。切换模式后不会在桌面控制模式执行离线测试队列。重新切回原模式可见原记录。旧版 MiniSkydive EXE 的历史不会自动导入。
- 桌面一次只执行一个任务。队列最多等待 50 条，每个任务最长 5 分钟，模型任务最多 24 步。重启后恢复排队任务，执行中断的任务标为“已中断”，需核对后手动重试。
- 旧版 AllRound 的单条任务会迁移成独立会话，保留已有结果。升级前没有采集的过程不会补造。续发时只使用同会话最近 8 轮中最多 4800 字的请求、结果和已确认操作摘要，结合最新画面继续。合成图测试与真实任务隔离。
- 数据库保存任务文字、结果、操作步骤和下述模型调用记录。操作事件不包含键入的原文或屏幕录像。用户在指令和结果中包含的信息仍会保留。模型任务结束时清理临时截图，异常断电可能留下 `data/<模式>/run-*`。

### 查看模型调用

在悬浮条按 **Ctrl+H**，选择会话，点击「展开过程」。每次成功的动作生成和结果复核都有单独的模型记录，显示本次请求耗时、接口报告的输入、输出和思考 Token 数。思考 Token 通常包含在输出 Token 中。点击「展开思考」才会加载历史正文，网页也支持相同操作。

- 只读取模型接口明确返回的 `reasoning_content`、`reasoning` 或 `thinking` 文本字段。悬浮条预览使用本机专用事件流，最多展示当前调用最近 4096 字符。停止、断线或切换任务时会清空。思考内容不作为桌面动作执行，也不加入后续对话摘要。模型输出可能包含敏感信息，实际执行情况以操作回执和任务状态为准。
- 结果复核优先请求流式 JSON。若接口明确拒绝流式参数，程序会尝试原来的普通请求。普通响应需要等模型整段返回才可用。极短的响应可能一闪而过，可在历史里查看。
- 如果接口只返回用量或不提供文本，记录仍会标明已知信息。固定快捷指令和离线模拟测试不调用外部模型，以前的任务不会补生成思考内容。
- 详情默认保存在本机 SQLite，最多取每次调用前 32768 个字符，过滤配置的 Token、常见密钥格式和链接。仍可能涉及屏幕或业务中的敏感信息。删除会话会一并删除对应的详情。
- 如只需耗时和用量，在 AllRound 的 `.env` 中设置 `ALLROUND_RECORD_REASONING=0`，重启工作站后同时关闭预览和后续思考正文存储。这不改变模型思考参数，也不会清除已有记录。

## 模型与运行边界

在 `.env` 填写 `SKYDIVE_API_BASE_URL`、`SKYDIVE_MODEL`、`SKYDIVE_API_TOKEN`。基础地址填到 `/v1`，接口支持 OpenAI 格式的图片输入、流式输出和 JSON 复核。同名进程环境变量优先。配置和运行数据已被 Git 忽略，请勿把含密钥的窗口留在待截图的桌面上。无任务时不主动截屏或轮询模型。

服务只绑定 `127.0.0.1`，检查请求来源、Host 和写入标记。它没有多用户登录，限可信电脑本机使用，不要将端口对外转发。桌面控制模式可操作当前已登录且未锁定的 Windows 桌面。暂不支持桌面悬浮标注、独立按住鼠标、Android 控制、开机自启和定时调度。内部慢思考命令行工具已关闭。任务执行的业务结果仍应由使用者复核。

## 项目结构

```text
all-round/
├─ MiniSkydive/               独立的上游仓库
└─ AllRound/                  独立的本地仓库
   ├─ run.py                  启动、状态查询、停止和端口占用检查
   ├─ upstream.py             上游检查和可选的快进更新
   ├─ src/allround/
   │  ├─ api.py               Starlette 本机 API 和静态页面
   │  ├─ config.py            模型配置、数据隔离
   │  ├─ worker.py            串行调度、取消和超时
   │  ├─ tasks.py             SQLite 队列与历史查询
   │  ├─ engine.py            Windows 执行适配、事件摘要和同会话上下文
   │  ├─ model_calls.py       模型调用统计和可选的接口思考文本记录
   │  ├─ preview.py           按任务隔离的本机 SSE 预览
   │  ├─ preview_client.py    后台读取、断线和重连
   │  ├─ live_preview.py      悬浮条的实时文本和显示开关
   │  ├─ companion.py         复用 MiniSkydiveWindowsClient 的原生悬浮条和卡片
   │  ├─ history.py           原生会话列表、检索、续发与管理
   │  ├─ transcript.py        逐轮消息和可展开的执行时间线
   │  ├─ status.py            悬浮条和会话窗口共用的任务状态
   │  ├─ dictation.py         可选单次本地语音听写
   │  └─ dashboard/           会话记录网页，无前端构建步骤
   ├─ tests/                  自动化测试
   └─ data/                   本机数据库和 server.log
```

运行时将相邻的 `MiniSkydive/src` 加入 Python 导入路径，禁写字节码。AllRound 的 `.venv` 和配置独立于上游。引擎直接实例化上游的 `SkyDiveRuntime`，每次任务配置专属执行器和截图来源。以后增加手机执行时可在调度层选择执行器，避免切换上游全局控制目标。

## 开发和同步

新机器准备 Windows、Git 和 uv 后，在空的工作目录执行以下 PowerShell 命令。首次安装依赖需要网络，当前锁文件按 Windows x64 和 Python 3.12 生成。

```powershell
git clone git@github.com:handsomedogx/AllRound.git
Set-Location .\AllRound
.\setup.bat
.\check.bat
.\start.bat
```

首次安装会在 AllRound 旁边下载官方 MiniSkydive，检出 [miniskydive.lock](miniskydive.lock) 记录的完整提交号。已有源码会保留，不自动切换分支或覆盖改动。新电脑的模型密钥需要单独配置，运行 `configure.bat` 后再用 `start-live.bat`。如需调试服务，先停止正在运行的实例。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 run.py status
.\.venv\Scripts\python.exe -B -X utf8 run.py serve
```

最后一条为前台调试，按 Ctrl+C 退出。调试前请停掉后台实例。前台调试桌面控制模式可以追加 `--live`。单独拉起原生界面可执行 `run.py bar`。启动失败时查 `data/server.log` 和 `data/bar.log`。

只查看版本可双击 `upstream.bat`。需要更新时，先核对队列与桌面状态，然后在 PowerShell 中运行以下命令。

```powershell
.\stop.bat
.\upstream.bat --apply
.\check.bat
```

更新只允许干净的 `main` 进行快进，不会强制重置、切换分支或推送。更新后运行兼容性测试，通过后才刷新版本锁。请将新版 `miniskydive.lock` 提交到 AllRound。失败时上游工作区可能已前移，原锁不变，修复后重新运行 `upstream.bat --apply`。若更新引入新依赖，检查两个项目的 `pyproject.toml` 后再刷新锁文件、验证并重启。

```powershell
uv pip compile --extra dev --no-header --no-annotate -o requirements.lock pyproject.toml ../MiniSkydive/pyproject.toml
.\setup.bat
.\check.bat
```

## 备份历史

在 AllRound 目录运行 `backup.bat`，可在服务运行时使用。每次生成独立的 `data/backups/<时间与编号>/` 目录，只有含 `COMPLETE` 标记的目录才通过了校验。备份包含已提交的任务、结果和模型记录，可能有敏感信息。它在本机同一磁盘上，不含 `.env`，换机前请单独保管。

恢复前运行 `stop.bat`，保存好现有的 `data/live` 和 `data/local` 整个目录，再将备份中对应模式的 `tasks.sqlite3` 放入新建的空目录，避免混用旧 WAL 文件。重启后排队任务会继续执行，请先核对待办。

## 本机 API

读取 `GET /api/status` 的 `active_task.events` 获取当前进度。会话使用 `GET /api/conversations?q=关键词&page=1`、`GET /api/conversations/{id}`，查询较早的消息可传 `?before=当前最早任务ID`。单任务接口是 `GET /api/tasks/{id}`。写请求必须使用 JSON 和当前模式。提交时带 `conversation_id` 续接现有会话，不传则新建。下例提交无副作用的环境检查。

```powershell
$base = 'http://127.0.0.1:18790'
$mode = (Invoke-RestMethod "$base/api/status").mode
$headers = @{ 'X-AllRound'='1'; 'X-AllRound-Mode'=$mode }
$body = [Text.Encoding]::UTF8.GetBytes('{"text":"检查运行环境"}')
$job = Invoke-RestMethod -Method Post -Uri "$base/api/tasks" -Headers $headers -ContentType 'application/json' -Body $body
Invoke-RestMethod "$base/api/tasks/$($job.id)"
```

取消和手动重试用 `POST /api/tasks/{id}/cancel` 和 `POST /api/tasks/{id}/retry`，请求体为 `{}`。重试会生成新任务，保留原始记录。
