# codex/pipeline-v2 Codex 会话上下文

归档日期：2026-12-05。本文是本次 Codex 会话的脱敏交接摘要，配套实施计划见同目录 `PLAN.md`。原始会话日志未直接入库，原因见文末“上下文归档说明”。

## 工作区与分支

- 实现工作区：`/Users/ananiu/Documents/bili-remote-pipeline-v2`
- 分支：`codex/pipeline-v2`
- 基线：`main` 的 `1036d04`
- 本次提交：`b6cd4f3`（`feat: 自动流水线工作台、PWA 分享与删除流程`）
- 远程：`origin https://github.com/189078561/bili-remote.git`
- 状态：已推送远程分支，未合并 `main`，未创建 PR。后续按用户要求部署到独立项目 `/opt/bili-remote-pipeline-v2`（端口 8111），保留原项目 `/opt/bili-remote` 与数据

## 后续轮次（2026-12-05，本分支继续开发）

### 浏览器通知与纯自动发种

- 页面重构保持“首页和之前一样”：首页仍是自动流水线工作台，追加“发布与做种”卡片；解析、下载、制种后的流程信息集中展示，其余配置全部收进设置页（新增“下载器”“账号与发布”“自动流水线”分组）。
- 发种流程变为纯自动：用户确认发布资料后，后台自动上传 HDV、解析官方种子并加入 qBittorrent 做种，无需人工提交 PT 页面。状态机覆盖 `queued → uploading → uploaded → seeding` 及 `failed / auth_required / seed_failed / needs_review`。
- CookieCloud：新增独立页面与 API，读取远端加密 Cookie 用于自动发种；仅展示配置、凭据、最近同步时间与结果，不返回 Cookie/密钥。同步失败时保留上次成功凭据。账号设置可从工作台一键跳转设置页“账号与发布”。
- 下载器配置：新增 qBittorrent 下载器 CRUD、默认下载器、连接测试与 multipart 添加种子；设置页新增独立卡片，含离开前未保存提示。
- 发布资料与种子：同名种子冲突使用唯一文件名；重新解析会清空旧官方种子；`seed_failed` 仅允许重试做种；发布 API 不返回 Cookie、密钥或本地种子路径。
- 已发布种子：迁移 v10 为 `pt_publications` 增加 `site/site_name`，新增 `pt_seed_records` 保存官方种子参数、下载器快照和做种结果；高级工具新增“已发布种子”页面，支持站点/状态筛选、搜索、复制 Info Hash 和打开发布页，不展示 Cookie、密钥或本地种子路径。
- 前端上下文传递改用浏览器历史状态（`history.state.pipelineId`），不再使用 `sessionStorage`，首屏“打开发种工作台”流程保持不变，满足前端无持久化契约。

### 本轮验证

- `tests/test_downloaders.py`、`tests/test_migrations.py`、`tests/test_settings_center.py`、`tests/v2/pipeline/test_publications.py`：25 passed，1 failed（基线 `test_busy_pointer_and_hover_regressions`，断言的是已随旧 UI 重构移除的 `setBusy(button, false)`，与本轮无关）。
- `tests/v2/pipeline` + `tests/v2/workbench`：51 passed，5 failed（Playwright/Chromium 与 ffmpeg 缺 `libx265.215.dylib` 的环境问题；前端持久化契约测试通过）。
- `node --check` 与 `build_frontend.py --check`：通过。
- 本分支仍未合并、未创建 PR；部署按用户最新要求取消自动部署，改为直接修改服务器文件。

## 需求演进

1. 拉取仓库并启动项目。
2. 重构页面：不改变既有功能，简化操作，改为浏览器推送；后台自动完成解析、下载、发种；首页工作台展示流程关键信息，其余配置收进设置页。
3. 根据反馈继续调整首页与工作台交互。
4. 使用开发账号 `dev` 完成登录与端到端验证（仅本地 `.dev` 环境）。
5. 增加删除流程功能。
6. 推送 `codex/pipeline-v2` 到远程，不合并分支。
7. 将本次改动与 Codex 上下文一并归档推送。

## 实现结果

### 自动流水线

- 新增 `bili_remote/v2/pipeline/`：`coordinator.py` 负责任务编排、状态投影、幂等入队与恢复；`repository.py` 负责运行/条目/产物/快照持久化；`router.py` 提供登录与 CSRF 保护的 API。
- 流程为：解析 → 下载 → 资料匹配 → 截图/拼图 → 媒体报告 → 制种 → 只读发布资料快照。
- 复用既有 `DownloadManager`、`ProcessingTaskManager`、`ReleaseInfoService`、`TorrentService` 与 V2 内容生成服务，不新增常驻队列。
- 单条下载失败不阻塞其他条目；资料、截图、报告失败仅告警；`ready` 仅在快照成功写入后设置。
- 取消后迟到的失败回调不将状态改回 `needs_action`。

### 工作台与 PWA

- 首页改为工作台：链接粘贴、活跃流程时间线、条目进度、失败项重试、取消与删除、产物入口、待发布资料。
- 最近流程列表支持逐条删除，当前流程卡片提供“删除流程”按钮，均有二次确认。
- `/share` 支持浏览器分享目标并自动提取 B 站链接；未登录时保留目标并在登录后安全回跳启动。
- 主导航精简为“首页 + 设置”，旧工具统一收进“高级工具”；设置页新增自动流水线默认项。
- 新增 `manifest.webmanifest`、应用图标与最小 Service Worker；动态内容不缓存。

### 删除流程

- 新增 `DELETE /api/v2/pipelines/{id}`（登录 + CSRF）。
- 删除前尽力取消未完成的下载与制作任务，级联删除 run、items、artifacts 与 release snapshot。
- 已下载文件保留，不执行隐式文件删除或移动。
- 端到端验证：创建 → DELETE 返回 `{"ok": true}` → 列表清除 → 再查返回 404。

## 关键决策

- PT 站点提交与 qBittorrent 添加仍需人工确认，流水线只准备种子与发布资料。
- 不自动改名、移动或覆盖文件；发布快照只写一次，工作台临时编辑不回写。
- 同一规范化 URL、线路和范围存在活跃流程时复用；进入终态后再次推送创建新运行。
- 删除流程保留已下载媒体，只清理流程记录与关联元数据。
- 所有测试使用临时目录或本工作区 `.dev/`，不连接生产数据库、Cookie、密钥或真实外部服务。

## 验证结果

解释器：`/Users/ananiu/Documents/bili-remote/.venv/bin/python`

| 检查 | 结果 |
| --- | --- |
| `python3 scripts/dev_test.py pipeline` | 25 passed，1 skipped（缺 Playwright 浏览器） |
| `python3 scripts/dev_test.py smoke` | 25 passed |
| 全量测试 | 427 passed，55 failed，106 skipped |
| `git diff --check` / `compileall` / `node --check` | 通过 |

全量失败项与基线一致，均为环境问题：缺少 Chromium、ffmpeg 缺少 `libx265.215.dylib`、缺少中文字体、macOS 大小写不敏感文件系统，以及 2 个基线已有失败。

## 已知限制

- 浏览器端到端用例在缺少 Playwright 浏览器时跳过，未在本机完成完整真实浏览器回归。
- 全量测试的 55 个失败为环境依赖问题，未通过修改断言掩盖。
- 分支仅推送，未合并、未创建 PR；后续部署与生产变更见下节。

## 后续修复（2026-12-05）

- 种子制作：重试前优先复用运行产物、已完成 `torrent_build` 任务结果或同源同文件的 `torrent_builds` 记录，并通过 `TorrentService.file_path()` 校验文件与源快照；若同名 `.torrent` 已存在但没有可复用记录，则改用带运行 ID 的唯一文件名，保留孤儿文件并避免覆盖失败。
- 截图告警：仅在 `auto_upload=true` 时为未获得图床链接的已完成截图告警；上传失败显示真实错误。关闭自动上传时不再出现“截图已生成，但图床上传未完成”误报。
- 时间线：`stage=finalizing` 时按 `state.steps` 定位当前步骤，显示“自动制作”，失败时标记真实步骤（如“制种”），不再把“解析”标红。
- 回归测试：新增种子复用、同名种子唯一命名、自动上传开关/真实错误、finalizing 时间线浏览器用例。
- 部署验证：同步两个修改文件到 `/opt/bili-remote-pipeline-v2`，重建 `bili-remote-pipeline-v2` 后容器 healthy；使用真实记录 #7 验证复用成功，`auto_upload=false` 的真实截图会话不再产生告警。
- 已知既有测试问题：本机安装 Chromium 后，原 390px 首页无横向溢出断言仍失败（`.pipeline-current-card` 最小内容宽度约 596px），该问题与本次修复无关，未改动全局 CSS。

## 上下文归档说明

本目录保留实施计划与脱敏会话摘要。原始 Codex 会话日志约 23 MB，且可能包含本地开发凭据、命令输出与内部推理；当前远程仓库为公开仓库，因此未直接提交原始 JSONL。如确需完整会话存档，应先生成脱敏版本，并确认仓库可见性与凭据范围后再推送。

## 部署与 CookieCloud 多站点迭代（2026-12-06）

- 问题定位：此前改动只写入本地工作区，服务器 `/opt/bili-remote-pipeline-v2` 仍运行旧提交，且自动部署已按用户要求取消，因此页面一直显示旧版（HDV 单站点）。
- 参考 PTNexus：CookieCloud 是**一份全局连接配置**（地址、KEY、端到端密码），同步时遍历 CookieCloud 返回的全部站点域名，自动匹配已有站点或创建新站点，不要求逐个手动添加。
- 本次实现：同步改为自动发现模式；`hdvideo.top` 自动映射为站点 `hdv`，其余域名以域名作为站点标识自动建档；同步返回更新数、新建数、跳过数；站点页文案改为“已同步站点”。
- 迁移：v11 重建 `pt_site_credentials`（增加 nickname/base_url/created_at），从旧 v9 表用 `updated_at` 兜底迁移，兼容没有 `created_at` 的旧库；同时把旧 `hdv_sync_*` 配置自动复制到 `cookiecloud_*`。
- 部署方式：服务器代码构建进镜像，不是挂载；更新文件后需执行 `docker compose build bili-remote && docker compose up -d bili-remote`，端口 8111。仅重启容器不会加载新代码。
- 验证：生产库迁移到 v11，容器 healthy，`/healthz` 200，容器内与静态资源均包含多站点新代码；本地 `tests/test_migrations.py` 与 `tests/v2/pipeline/test_publications.py` 全部通过。
- 后续约定：默认直接修改服务器文件并重建容器；如需本地编辑后自动同步，可再恢复定时拉取部署。

### 服务器文件自动重建

- 脚本：`scripts/redeploy.sh` 负责 `docker compose build bili-remote`、`up -d` 并等待 healthy；`scripts/auto_redeploy.sh` 负责对 `Dockerfile`、compose 文件、依赖清单与 `bili_remote/` 做哈希对比。
- 触发：服务器 crontab 每分钟运行一次；连续两次检测到同一新哈希才构建，避免编辑中途重建；构建失败保留旧容器并每分钟重试。
- 日志：`deploy/redeploy.log`；状态文件：`.deploy-state`、`.deploy-pending`、`.deploy.lock`（均不入库）。
- 使用：直接修改 `/opt/bili-remote-pipeline-v2` 下的源码即可，通常 1～2 分钟内完成重建并恢复 healthy。
