# 更新到 v1.0.4

直接复制下面这段给 AI。旧字体能复用就无需再发文件。更新后新开对话，按[两页图文手册](guide-19.pdf)继续。

```text
请从 https://github.com/pantoneray/long-video-resolve/releases/tag/v1.0.4 下载两个带版本号的 ZIP 和 SHA256SUMS，核验后按包内 AGENTS.md 备份并更新全局粗剪、精剪。保留项目、进度、自定义模板和制作助手，复用已有字体，缺什么再问我。用样例检查三种新增语速和两套新飞标，中文报告结果。不要动正式课程、切换达芬奇工程、上传或同步。
```

只在电脑上剪辑可以跳过调度平台。要同步进度，缺少制作助手时再到[调度平台](https://platform.nectarocean.com)的「设置 → 本地助手」下载。

<details>
<summary>给执行更新的 AI（使用者可跳过）</summary>

- 先确认两套 Skill 没有在运行，保留旧版和本地定制。按用户指定的来源更新。使用 [v1.0.4](https://github.com/pantoneray/long-video-resolve/releases/tag/v1.0.4) 时，按 AGENTS.md 校验同版附件并进入解压根目录。不要再拉分支覆盖。校验两个 ZIP 后，解压代码包，再把 `long-video-title-fonts-ur-bn-v1.0.4.zip` 解压到含 AGENTS.md 的根目录，让 release-fonts 和 tools 同级。安装器会自动核对并读取两款开源字体。源码安装也按此放置字体目录。检查两份剪辑 SKILL.md 末尾都有「调度平台进度同步（可选）」及共享的 scheduler_prompt.py。保留已安装的兼容更新版。已有修改请隔离更新，禁止强制重置。全局安装目标使用实际宿主加载的 skills 目录。
- 准备独立 Python 3.12 环境，按本分支 requirements.txt、Node.js 和 FFmpeg 要求安装。用户已提供合并字体包时，直接在仓库根目录执行 `python -B tools/install.py --skill-root "<实际加载的 skills 目录>" --font-resources "<字体 ZIP>" --title-fonts "<同一个字体 ZIP>"`。未提供时先核对旧版字体，齐全可复用，缺文件再索取 ZIP，无需另交校验文本。按[字体说明](../long-video-fine-edit-headless/references/native-19.md)用 `tools/native_fonts.py` 从同一包提取达芬奇所需字体，仅补齐缺项，同名异版先确认，禁止将整包安装到系统。基础字体通过不代表所有语种都已就绪。
- 公开仓库只含剪辑工具。先检查独立的制作助手，已有 1.2.2 或兼容新版就保留。需要同步且缺少时，从调度平台「设置 → 本地助手」获取独立包，暂缺不阻塞剪辑工具更新。拿到助手包后，核对 SKILL.md 版本和 scripts/sync.py、scripts/producer.py，先备份旧目录再安装为同级的 long-video-producer。使用 `python3 -B -S "<producer>/scripts/sync.py" --help` 离线检查。请勿将密钥写进安装目录。安装过程中不请求平台、不启动同步。
- 按根目录 AGENTS.md 的分项验收及[19 语种验收要求](../long-video-fine-edit-headless/references/native-19.md)检查安装。基础 11 语种用 `tools/verify.py` 对照 88 张，另 10 个语种检查 title_languages 的 verified（各 24 张），原有 8 个扩展正文检查 subtitle_languages 的 fonts-ready。确认 ur-PK、bn-BD 右下角标三行对齐。用已安装粗剪 scripts 中的 test_language_speech_units.py 验证波兰语 750、乌尔都语和孟加拉语各 650 有效字符/分钟。分开报告达芬奇原生字体、实机样片、真实听审、飞标和调度可用性。只在用户同意后用独立空白工程做原生渲染测试。
- 需要使用调度时，再按制作助手 SKILL.md 在本机登录并核对本人任务。1.2.2 支持 de、fr、he、id、it、mn、my、ta、tr、uk 中本单已绑定的语种。不要把其他语种映射到相近语言。绑定、同步与补发须分别核准。单独更新工具不改变任何课程的制作状态。
- 显示备份路径和实际解释器。更新后新开一次对话核对加载路径。回退前先停任务，成对恢复粗剪和精剪，助手单独恢复。保留课程、配置、绑定和待补发记录。

</details>

## 合并字幕和藏文字体

波兰语每分钟 750 个有效字符，乌尔都语（巴基斯坦）和孟加拉语（孟加拉国）各 650 个，计字母和数字，不计空格和标点。

更新时请让 AI 按根目录 requirements.txt 补齐日语和印地语的离线读音工具。合并字幕新增西班牙语和瑞典语每分钟 800 个字母或数字，阿语每分钟 700 字、粤语每分钟 400 字（这两种计入空格），均不计标点。印地语按每秒 5.8 个音节初估，日语按转为平假名后的每秒 7 字初估，忽略空格与标点。读音估算只用于计时，不改写译稿。人名和多音字请结合试读复核。

只有画面上的中文字幕出现藏文时，才需要 Microsoft Himalaya Regular 5.00。可以继续用原来的字体包，遇到藏文再补充已授权的 himalaya.ttf。详见[中藏混排](../long-video-fine-edit-headless/references/native-19.md#中文字幕中的藏文)。
