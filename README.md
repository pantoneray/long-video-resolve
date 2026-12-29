# 长视频粗剪与精剪 · 17 语种整合分支

本分支在 v1.0.2 基础上增加阿拉伯语、印地语、粤语、瑞典语、日语和波兰语飞标及正文样式。下方的 v1.0.2 发布包仍是原版。

使用本分支时，在分支根目录用 Python 3.12 安装 `requirements.txt` 中的依赖，再运行 `python tools/install.py --skill-root "<独立的 skills 目录>" --font-resources "<授权合并字体 ZIP>" --title-fonts "<同一个授权合并字体 ZIP>"`。安装器会组装粗剪和精剪。已有正式任务时请使用独立目录。字体不随仓库分发。

安装后查看 `title_languages` 和 `subtitle_languages`，分别核对新增语种飞标及正文字体。原有 11 语种正文仅修改行距。详见[字幕与飞标说明](long-video-fine-edit-headless/references/1229.md)。原生字幕分区仍需在达芬奇中核验。

## v1.0.2 公开测试版

把这个页面的链接和下面一句话发给你电脑上的 Agent。它需要能读文件、运行程序。把【】里的内容换成你的实际情况即可。

[下载安装包](https://github.com/pantoneray/long-video-resolve/releases/download/v1.0.2/long-video-resolve-v1.0.2.zip)　[版本说明](https://github.com/pantoneray/long-video-resolve/releases/tag/v1.0.2)　[Agent 从这里开始](AGENTS.md)

### 1　第一次使用，先安装再试跑

> 请打开 https://github.com/pantoneray/long-video-resolve ，按仓库根目录 AGENTS.md 安装公开测试版的粗剪和精剪。我负责【语种】，授权基础字体 ZIP 放在【位置】。请备份旧版，配置环境，用样例试跑，给我看飞标对比图。分开告诉我哪些可以用、哪些还缺条件。先别动正式课程，别上传。

首次安装只需告诉 Agent 授权基础字体 ZIP 在哪里。无需手动解压或提供校验文件。更新时先复用已安装的同版字体。没有字体包可以先检查环境。首次试跑不需要提供私人课程或账号密码。

### 2　只做一次，把你一直用的飞标接进来

> 我负责【语种】。请阅读 https://github.com/pantoneray/long-video-resolve 的 AGENTS.md 和 CONTRIBUTING.md。在本机从【我原来的工程或模板位置】提取现有设计，按仓库规范制成能换文案的飞标模板。只改我的语种，保留公共规则和中文，别碰正文字幕。遇到未登记的字体，请从【本机原字体 ZIP 或目录】提取版本和校验值，按贡献指南验证。字体文件留在本机。给我看原设计与长短文案的对照。等我说“通过，可以提交 PR”再提交，给我审核链接。

原设计的额外字体 ZIP 可直接使用。只用基础字体可省略这一步。新语种可以[独立登记飞标字体](CONTRIBUTING.md#本语种使用额外字体时)。

**飞标**是画面左侧的主题、地点、日期、讲者，以及右下角的 AI 说明。随声音逐句变化的正文字幕单独处理。PR 就是把你的模板交给维护者审核，一次只交一个语种。

已经内置德、法、意、乌克兰、土耳其、希伯来、印尼、泰米尔、蒙古、缅甸、马达加斯加语。已有模板先核对，同款不用重复交。新增模板通过后，等待维护者发布，再更新一次。新语种的正文和听音支持需另行确认。

[查看内置 11 语种](docs/baseline.png) · [西班牙语接入演示](docs/example.png) · [提交方法](CONTRIBUTING.md)

### 3　日常剪辑，每堂课只换素材和文案

> 请按 https://github.com/pantoneray/long-video-resolve 的 AGENTS.md 使用已安装的 Skill。我的语种是【语种】，素材在【文件夹】，视频属于【演讲／现场问答／课程】。先检查现有进度，告诉我还缺什么。用已确认的飞标模板，只替换本课文案。到了需要我听、看或选择的地方，请打开相应内容并停下来说明。未经确认不要上传、付费生成或正式导出。

| 你提供 | Agent 处理 | 你确认 |
| --- | --- | --- |
| 原片、原中文字幕 | 粗剪，准备底板和交接文件 | 片段取舍、底板及上传范围 |
| 同版本回片、审定译文和飞标文案 | 精剪、对齐、生成飞标和双语字幕 | 在达芬奇看静音剪口，最后审片和渲染 |

[图文操作与排错](docs/use.md) · [反馈问题](https://github.com/pantoneray/long-video-resolve/issues/new) · [维护者审核](docs/maintain.md) · [更新记录](CHANGELOG.md)

公开仓库和 PR 任何人都能看到。请勿提交真实课程、项目、字体、密钥和未脱敏的日志。软件运行依赖见[第三方组件](THIRD-PARTY-NOTICES.md)。
