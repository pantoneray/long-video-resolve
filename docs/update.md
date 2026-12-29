# 更新到 19 语种调度版

[图文使用手册（PDF）](./guide-19.pdf) · [调度平台](https://platform.nectarocean.com) · [19 语种安装与字体核验](../long-video-fine-edit-headless/references/native-19.md)

## 把下面这段发给电脑上的 AI

先填好语种和电脑类型。拿到三合一包的用户，可把包的位置一起告诉 AI。

> 请帮我更新长视频剪辑工具。我负责【填写语种】，电脑是【Mac / Windows】。请在我的电脑上直接操作，需要我做决定时用中文说明。
>
> 请打开 https://github.com/pantoneray/long-video-resolve/tree/integration/native-19-languages ，先读 AGENTS.md 和 docs/update.md。用该分支的 19 语种调度版（剪辑提交 04cfd2c），不要用首页旧版 v1.0.2。若我提供了同版三合一 ZIP，可直接从本地解压安装。
>
> 1. 先检查我的 AI 实际使用的全局 Skill 目录、旧版本、正在运行的任务及未备份的自定义内容。先备份再更新，保留已有项目、模板、配置和进度，不覆盖我的原片或未提交的修改。
> 2. 按 19 语种安装说明配好环境，使用根目录安装器更新粗剪 long-video-headless 和精剪 long-video-fine-edit-headless。先复用同版字体，缺少时再问我要授权合并字体 ZIP 的本机位置，不要向我要校验文本或擅自替换字体。
> 3. 并排安装独立的制作助手 long-video-producer 1.2.2 或兼容新版，保留已有更新版。先找本地安装包，缺少时告诉我去 https://platform.nectarocean.com 的「设置 → 本地助手」下载。助手暂缺也请先完成其他检查。
> 4. 用样例自检，给我看负责语种的飞标和字幕核验结果。分别告诉我三项工具装在哪里、能否真实听音、精剪样例是否通过、我的语种能否同步、还有什么需要我做、如何恢复旧版。只验证安装，先不处理正式课程，不切换达芬奇工程，不登录、上传、启动生成或同步平台，不索要聊天中的密钥。

## 给执行更新的 Agent

- 使用 `integration/native-19-languages`，本次剪辑基线为 `04cfd2c14ba06ff704c4b9256e66a02759a7eb13`。检查两份剪辑 SKILL.md 末尾都有「调度平台进度同步（可选）」及共享的 scheduler_prompt.py。保留已安装的兼容更新版。已有修改请隔离更新，禁止强制重置。全局安装目标使用实际宿主加载的 skills 目录。
- 准备独立 Python 3.12 环境，按本分支 requirements.txt、Node.js 和 FFmpeg 要求安装。旧机先在仓库根目录执行 `python -B tools/install.py --skill-root "<skills目录>"`。缺基础或扩展字体时按 19 语种说明，将同一份授权合并 ZIP 同时传给 `--font-resources`、`--title-fonts`，核查实际缺项。基础字体通过不代表所有语种都已就绪。
- 公开仓库只含剪辑工具。制作助手取自单独的授权安装包，核对 SKILL.md 版本和 scripts/sync.py、scripts/producer.py，先备份旧目录再安装为同级的 long-video-producer。使用 `python3 -B -S "<producer>/scripts/sync.py" --help` 离线检查。请勿将密钥写进安装目录。安装过程中不请求平台、不启动同步。
- 按根目录 AGENTS.md 的分项验收及[19 语种验收要求](../long-video-fine-edit-headless/references/native-19.md)检查安装。基础 11 语种用 `tools/verify.py` 对照 88 张，另 8 个语种逐一检查 title_languages 的 verified（各 24 张）和 subtitle_languages 的 fonts-ready。分开报告达芬奇原生字体、实机样片、真实听审、飞标和调度可用性。只在用户同意后用独立空白工程做原生渲染测试。
- 需要使用调度时，再按制作助手 SKILL.md 在本机登录并核对本人任务。1.2.2 支持 de、fr、he、id、it、mn、my、ta、tr、uk 中本单已绑定的语种。不要把其他语种映射到相近语言。绑定、同步与补发须分别核准。单独更新工具不改变任何课程的制作状态。
- 显示备份路径和实际解释器。更新后新开一次对话核对加载路径。回退前先停任务，成对恢复粗剪和精剪，助手单独恢复。保留课程、配置、绑定和待补发记录。
