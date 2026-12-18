# SliceStudio 独立审核台 · 开发演示

[返回项目首页](README.md)

本页演示与主工作台分开运行的审核台。**仅用于本机开发验证，不作为正式生产流程。** 两边不共用项目或数据库。

## 开始前

- 准备 Python 3.11、Node.js 20 或更新版、Git，以及可从命令行调用的 FFmpeg 和 FFprobe。渲染需要 libx264；带字幕时还需 libass 和中文字体。
- 不需要 GPU、Redis 或模型密钥即可测试基本流程。独立审核台当前的候选选择是模拟的，部分未配置引擎也会回退为模拟。**模拟标题、选段和评分不是实际分析。** 测试请用自有或获授权的小段视频。
- 没有真实投稿：独立审核台的发布排期是模拟，导出包需要人工查看。剪映草稿对接需单独启动 capcut-mate。

## 本机运行

打开两个终端。首次获取这个仓库：

```bash
git clone https://github.com/fanke52013141-cmd/live-clips.git
cd live-clips
```

**终端一：启动独立 API。** Windows PowerShell：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-studio.txt
.\.venv\Scripts\python.exe -m uvicorn studio.api.app:dev_app --factory --host 127.0.0.1 --port 26761
```

macOS / Linux：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-studio.txt
.venv/bin/python -m uvicorn studio.api.app:dev_app --factory --host 127.0.0.1 --port 26761
```

**终端二：从仓库根目录启动网页。** 以下命令适用于以上系统：

```bash
cd frontend
npm ci
npm run dev -- --host 127.0.0.1 --port 5173
```

打开 <http://127.0.0.1:5173/#/studio/review>，不要进默认的 3000 端口和主站首页。可访问 <http://127.0.0.1:26761/studio/projects> 检查 API。新建数据库返回空列表属于正常现象。

## 演练一次

1. 「新建项目」：输入后端能读取的视频绝对路径、项目名和直播类型。弹幕文件可选。
2. 「运行管线」：查看是否出现模拟引擎或降级提示。浏览候选，核对时间和内容后点「采纳」或「否决」。
3. 「渲染审阅」：选同一个项目、目标平台与字幕，使用演示渲染。完成后预览带演示水印的成片，确认画面和声音。
4. 「合规发布」：可查看授权、敏感词和 AI 标识检查结果，再对同一平台导出**演示包**。演示包不代表通过授权检查，不能发布，也不能作为正式发布包下载。

数据库位于 `.data-dev/studio.db`，关闭终端不会清除项目。请不要提交本地数据、素材、模型权重或密钥。主工作台另有 [源码启动指南](STARTUP_GUIDE.md)；现有上游桌面包和根目录 Docker 部署不会替代这里的独立 API。

## 开发索引

- [系统设计与流程](docs/04-详细开发方案.md)
- [历史装配验收](docs/07-端到端验收报告.md)：用模拟模型与合成素材验证装配，不代表真实直播、模型采购或平台投稿已验收。
- [承接与待办](docs/STUDIO_HANDOFF.md) · [上游改动](docs/UPSTREAM_PATCHES.md) · [第三方许可](docs/LICENSE_AUDIT.md)
