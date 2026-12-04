# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

在桌面或手机上操作自托管 Bili Remote 的用户。主要任务是下载 B 站视频、管理文件、生成媒体报告和截图，以及在发种工作台准备发布内容。

## Product Purpose

把解析、逐集选档、下载、文件整理和发布准备串起来。用户应能确认选了哪份资源、正在执行什么、完成后去哪，以及失败后如何恢复。

## Operating Context

同一个应用有首页、文件管理、发种工作台、B 站下载和设置五个一级入口。真实文件名可能很长；剧集很多；任务可能长时间运行或在后台等待。界面必须能处理无数据、未知进度和真实失败。

## Capabilities and Constraints

- 下载、音视频合并、元数据封装和工作台处理是不同阶段。没有可靠阶段或进度时，只展示已知信息，不用下载 100% 代替任务成功。
- 命名预览不改文件。删除、覆盖风险、批量修改和重命名遵循既有确认、权限和冲突保护。
- 保留已有人工编辑、设置、API 和操作流程。设计工具属于开发环境，不是应用运行依赖。
- 用本地测试数据评估界面，不接入生产凭据、数据库或媒体。

## Brand Commitments

保留 Bili Remote 的绿色强调色、五个一级入口、浅色与深色主题。界面重在操作清晰；本项目的 [DESIGN.md](DESIGN.md) 基于当前产品，不套用任何第三方品牌样式。

## Evidence on Hand

- 当前共享样式：`bili_remote/static/v2/shared/product.css`、`bili_remote/static/v2/shared/workspace-theme.css`。
- 已确认设计基线与视觉验收：`docs/v2/final-ui/design-baseline.md`、`docs/v2/final-ui/visual-acceptance.md`。这些是历史参考，后来已经确认的模块行为不能被旧稿覆盖。

## Product Principles

1. 先让用户找到下一步，再处理视觉细节。
2. 任务状态、进度、错误和产物只来自实际数据；区分「排队」「执行」「完成」。
3. 常用操作就近呈现，低频设置按需展开；不要因为美化而增加操作步骤。
4. 保持改动在本次批准的范围内，兼顾键盘、触屏和长内容。
