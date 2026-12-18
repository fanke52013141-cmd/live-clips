# SliceStudio · 直播切片工作台

把直播回放或长视频做成可复核的短视频：导入素材、生成候选、确认片段与文案，再渲染和导出。

## 从哪里开始

| 入口 | 用途 | 怎么启动 |
| --- | --- | --- |
| **主工作台** | 导入链接或本地视频，查看项目进度，编辑与导出成片。 | 按[源码启动指南](STARTUP_GUIDE.md)启动 Web、API 和任务队列，打开 <http://localhost:3000>。 |
| **独立直播审核台（演示）** | 试走转写、候选采纳、渲染、合规与打包；与主工作台不共用项目。 | 按[演示启动指南](README.studio.md)启动后，打开 <http://127.0.0.1:5173/#/studio/review>。 |

现阶段用源码验证，**不要把上游 AutoClip 安装包当成本仓的发行版**。独立审核台的选段为模拟实现，不用于判断真实素材的内容质量。主站默认只导出，不提交新投稿；历史的平台排期不会被自动撤销。发布前应先核对素材授权、成片、字幕和平台要求。

[文档索引](docs/README.md) · [AutoClip 上游文档与八语归档](docs/upstream/autoclip/README.md) · [本项目问题反馈](https://github.com/fanke52013141-cmd/live-clips/issues)

## 来源与许可

本项目基于 [AutoClip](https://github.com/zhouxiaoka/autoclip) 二次开发。Copyright (c) 2024 AutoClip Team。分发源代码时请随附 [完整 MIT 许可](LICENSE)。

[内置字体](backend/assets/fonts/)、[中文词典](backend/assets/lexicon/zh_words-LICENSE.txt)、[YuNet 模型](backend/assets/models/face_detection_yunet-LICENSE.txt)及第三方素材各有许可条件。参见[第三方许可记录](docs/LICENSE_AUDIT.md)。
