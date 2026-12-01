# 下载后封装：模块交付和整合接入

只涉及新创建任务的完工文件。不读取、回写历史文件，也不修改 MediaInfo 报告生成、画质、字幕和媒体文件名。下载页采用「仅使用全局设置」样式，显示默认制作组及设置入口。

## 下载模块实现

- `release_metadata.py` 识别 MP4、M4V、M4A 容器，精确匹配常用描述、注释或摘要字段中单独出现的 `Packed by Bilibili XCoder` 标记，并用独立的 `Release group` 标签记录配置的非空制作组。无须修改时不重封装。
- `finalize.py` 只处理任务私有暂存目录的完工文件，复用原有成品发布及同名防覆盖逻辑。用 FFmpeg stream copy 写临时文件，比较流结构、关键媒体属性、章节、标签和总时长，通过后原子替换暂存文件，再发布。处理失败保留原件并写现有任务警告，继续交付下载。未支持的容器保持原样；若任务配置非空制作组，会提示该格式不能写入。
- 下载页通过现有 `GET /api/settings` 的 `values.download_release_group` 读取组名，没有该字段就不显示新行，不新增 API 或轮询。
- 现有合并结束后才检查实际标签。需要更改时多做一次流复制封装，需约一份成品临时空间；本阶段不改下载引擎或现有音视频合并命令。

## 尚待公共接入

1. `bili_remote/settings_registry.py`：在 `DOWNLOAD_GROUP` 增加「下载后封装」小节，用既有 text 设置控件注册 `download_release_group`、默认空字符串。通过 `normalize_group` 做最多 48 字符及控制符校验，将 `ValueError` 转成现有设置校验错误。不要增设清理平台标记的开关。既有 settings API 自动开放该字段。
2. `bili_remote/database.py`：在 `create_jobs` 批量建任务时读一次存储的组名，从下载模块导入 `snapshot_plan`，在原有插入处用返回值持久化在现有 `download_naming.plan_json`。Smart 命名、解析助手媒体描述和手工选档沿用原计划，原名模式无命名计划时添加 `preserve_source_name`。无需迁移，不回填已排队的任务；创建后修改全局设置不影响已提交任务。调度重试继续沿用原计划。
3. 接入时验证普通单集、批量、解析助手直推、原名模式和配置保存；使用 fake 下载调度或合成媒体，检查普通输出路径及关联仍和未加封装时一致。不使用真实线上文件。

任务快照样例：

```json
{"preserve_source_name": true, "release_metadata": {"group": "HDVWEB"}}
```

`group: ""` 仍清理已知平台标签；此前生成且没有 `release_metadata` 的计划不处理。

## 已验证

`scripts/dev_test.py download` 筛选封装、暂存路径保护、现有命名交付和前端工作台交互，共 9 项通过。合成 MP4 用 MediaInfo 验证独立标签；处理前后音轨及视频轨 SHA-256 一致，原有注释与外挂字幕保留。另验证组名留空、既有任务无快照、未知描述无变化、FFmpeg 失败保留原件，以及下载页读取组名。没有使用真实下载、生产配置或生产媒体。
