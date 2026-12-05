# Bili Remote 浏览器推送自动流水线重构

## 摘要
- 在 `/Users/ananiu/Documents/bili-remote-pipeline-v2` 新建 worktree，分支 `codex/pipeline-v2`，基线为当前 `main` HEAD `1036d04`。
- 主导航精简为“首页 + 设置”。文件管理、手动下载、发种工作台、任务中心和旧媒体工具保留，统一进入“高级工具”菜单或详情抽屉。
- 浏览器安装版提供 PWA 分享目标；首页保留粘贴框。推送后自动执行：解析 → 下载 → 资料匹配 → 截图/拼图 → 媒体报告 → 制种 → 发布资料快照。
- PT 站提交和 qBittorrent 添加在用户确认发布资料后自动执行（自动上传 HDV、解析官方种子并加入 qBittorrent 做种）；流水线同时准备种子和发布内容。
- 不删除旧 API、旧数据语义或旧功能，不执行生产部署、重启、迁移生产库。

## 页面与 PWA
- `/share` 实现 GET 分享入口，接收 `title`、`text`、`url`，从文本中提取首个合法 B 站链接；无链接时回到首页粘贴框并提示，不创建运行。
- 未登录访问 `/share` 时保留完整目标地址，登录成功后安全回跳并自动启动。`next` 仅接受单斜杠开头的同源站内路径，拒绝外部地址、`//`、反斜杠和控制字符。
- 首页改为工作台：顶部为链接粘贴与“开始处理”；中部显示活跃流水线的封面、标题、阶段轨道、下载进度、集数进度、失败项及重试/取消；下部显示最近完成项。
- 流水线详情使用右侧抽屉，展示各集/P、解析线路、收集范围、输出目录、截图、拼图、报告、种子和只读发布资料；失败项可单独重试。
- 完成卡片操作包括打开目录、下载种子、查看发布资料、带入发种工作台临时编辑；临时编辑不回写快照，qBittorrent 添加仍走现有确认流程。
- 设置页新增“自动流水线”组：`pipeline_default_scope=auto|current|season`（默认 `auto`）和 `pipeline_default_api_mode=auto|web|tv`（默认 `auto`）；现有截图“生成后上传”等配置继续生效。
- 默认 `auto` 范围规则：`ep` 链接取当前集，`ss` 取全部正片，多 P 链接取当前 P；`current` 强制单项，`season` 仅在解析出正片列表时生效。
- 新增 `manifest.webmanifest`、192/512 PNG 图标和最小 Service Worker，注册于应用主页。Service Worker 对 HTML、API、图片和发布数据仅走网络，不缓存敏感或动态内容。
- 390、768、1440 宽度下保持无横向溢出、键盘可操作；分享目标不可用时，首页粘贴流程必须可用。

## 流水线实现
- 新增整合会话所有的 `bili_remote/v2/pipeline/`，其中 `PipelineCoordinator` 只负责状态投影、阶段推进、幂等入队和恢复，不创建第三套队列或常驻重任务 worker。
- 解析、元数据准备、截图、拼图、报告、制种和快照均复用现有 `ProcessingTaskManager`；下载复用现有 `DownloadManager` 和 `/api/jobs` 创建逻辑。
- 状态机为 `queued → parsing → downloading → finalizing → ready`，异常分支为 `needs_action / failed / cancelled`。`ready` 只能在只读发布快照成功写入后设置。
- 每次运行创建独立输出目录和一套产物：整季一个种子、一份代表媒体报告、一套代表截图/拼图、一份发布标题/副标题及完整内容快照。代表视频固定取运行内集数/P 顺序最靠前的成功项。
- 下载任务按集/P 记录到 `pipeline_items`。任一项失败不取消其他已排队下载，但流水线不进入制种，状态转为 `needs_action`；重试只重跑失败项，全部成功后继续。
- 下载完成回调和新增的 `ProcessingTaskManager` 完成回调只做短时数据库更新、幂等检查和唤醒协调器，不执行长任务；继续保持在现有下载回调 30 秒限制内。
- 下载完成回调、任务完成回调和启动恢复均必须幂等；重启后依据数据库中的运行、下载任务和处理任务状态恢复，不把不完整状态直接标记为完成。
- 资料匹配失败时继续使用 B 站标题生成资料，并标记“资料待确认”；截图上传失败只记录告警，不阻断种子和快照生成。
- 同一规范化 URL、请求线路和范围仍有活跃流水线时复用并返回已有运行；进入 `ready/failed/cancelled` 后再次推送创建新运行。
- 取消操作尽力取消排队/运行中的下载和处理任务，保留已完成产物并标记 `cancelled`。不自动改名、不覆盖源文件；所有路径和指纹继续通过 `FileService`、`ResourceRef` 校验。
- 截图复用现有会话和 `screenshot`/`screenshot_collage` 流程；报告复用 `ReleaseInfoService`；种子复用 `TorrentService`；标题、副标题和 BBCode/Markdown/HTML 复用现有 V2 服务。

## 数据与接口
- 数据库迁移使用 **v7**，仅新增非破坏式表，旧表和旧 API 不变：
  - `pipeline_runs`：来源、规范化 URL、线路、范围、标题、封面、状态、阶段、活跃去重键、输出目录、非敏感配置、警告/错误和时间戳。
  - `pipeline_items`：运行 ID、`job_id`、集/P 标识、顺序、状态、错误和时间戳。
  - `pipeline_artifacts`：运行 ID、类型、真实 `ResourceRef`、下载 URL、关联任务/种子 ID。
  - `pipeline_release_snapshots`：运行 ID 唯一、`release_title`、`subtitle`、`overview`、`bbcode`、`markdown`、`html`、`warnings_json`、创建时间。
- 活跃去重键为规范化 URL + 线路 + 范围；数据库部分唯一索引与事务检查共同保证并发推送只生成一个活跃运行。
- 新增接口，全部要求登录；写入接口要求 CSRF，继续使用 4 MiB 请求上限和 `Cache-Control: no-store`：
  - `POST /api/v2/pipelines`：`{url, scope?, api_mode?, title?}`，返回 `{pipeline, reused}`。
  - `GET /api/v2/pipelines?view=active|all&limit=...`：工作台摘要。
  - `GET /api/v2/pipelines/{id}`：运行、条目、真实产物和只读快照。
  - `POST /api/v2/pipelines/{id}/retry`：可选 `{item_id}`。
  - `POST /api/v2/pipelines/{id}/cancel`。
- 公共类型新增 `PipelineSummary`、`PipelineDetail`、`PipelineItem`、`PipelineArtifact`、`PipelineReleaseSnapshot`；产物只引用真实文件结果。
- 发布快照只在流水线最终完成时写入一次，不提供更新、草稿恢复或自动发布接口。该快照是验收第 15 项“无草稿”的唯一明确例外；同步更新 `architecture.md`、`data-model.md`、`api-contract.md`、`acceptance.md` 和 `file-ownership.md`，明确快照只读且工作台编辑不落库。
- 设置注册增加“自动流水线”组及图标映射；首页不再承载下载模板、线路、截图、图床、种子等技术配置，现有配置统一留在设置页。

## 测试与验收
- 单元测试：URL 规范化与分享文本提取、范围默认值、线路选择、活跃运行复用、状态机非法跃迁、取消和重试幂等。
- API 测试：未登录 401、CSRF 403、详情越权、重复推送返回同一运行、完成后再次推送创建新运行、快照无写入接口。
- 登录测试：`/share` 未登录回跳、合法 `next` 保留查询参数、外部 URL 和 `//host` 回退首页。
- 集成测试：使用合成媒体和 fake 外部服务跑完整 `parse → download → metadata fallback → screenshot/collage/report/torrent → snapshot → ready`；断言整套真实产物引用。
- 失败测试：单集下载失败暂停最终阶段但其他下载继续；重试后恢复；截图上传失败仅告警；资料匹配失败仍生成 B 站标题快照；文件指纹漂移拒绝继续。
- 恢复测试：模拟 30 秒回调和处理任务完成回调重复触发、服务重启、队列中/运行中任务状态恢复，不得重复下载、重复制种或提前完成。
- 迁移测试：在合成 v1..v6 数据库上备份并升级到 v7，重复初始化成功，旧数据保留；测试只使用临时目录。
- 浏览器验收：390/768/1440 首页与设置页；主导航仅“首页/设置”；高级工具仍可访问全部旧功能；分享目标支持时自动开始，不支持时粘贴框可完成同一流程。
- 回归运行 `python3 scripts/dev_test.py all`，并验证旧 210 项基线、旧路由和旧返回结构无回退；不请求真实 B 站、TMDB、PT-Gen、图床或 qBittorrent。

## 假设与边界
- PWA 分享目标以 Android Chrome 等支持 Web Share Target 的浏览器为主要场景；iOS 等不支持环境使用首页粘贴框。
- 本轮不接入系统通知、邮件、Telegram 或其他机器人通知。
- 自动流程止于发布资料快照和种子文件；PT 发布、qBittorrent 添加、文件改名均不自动执行。
- 流水线状态通过现有页面轮询和任务事件更新，不新增 WebSocket 服务。
- 所有实现和测试在独立 worktree 和临时/`.dev` 数据中完成；不操作生产 `.env`、Cookie、密钥、数据库，不占用 8111，不推送、不部署。
