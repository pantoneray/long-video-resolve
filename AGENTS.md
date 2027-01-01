# Agent 执行入口

先识别当前任务是首次安装、一次性模板接入、日常制作还是更新。只做用户要求的部分。用户只需要提供语种、素材位置和业务判断，不要求她自己操作终端。中文回复，每次说明当前结果和需要她确认的一个动作。

## v1.0.4 公开测试版

先读[更新指令](docs/update.md)。用户指定 Release 时只使用该版安装包，禁止转到分支或默认仓库。v1.0.4 提供 21 种飞标、20 种合并语速、19 种原生字幕。沿用[原生字幕安装说明](long-video-fine-edit-headless/references/native-19.md)。保留兼容的制作助手。禁止切换正在使用的达芬奇工程。

## 首次安装与更新

1. 使用 `pantoneray/long-video-resolve` 的正式测试 Release。由 Agent 自行从同一 Release 下载 `long-video-resolve-<版本>.zip` 与 `SHA256SUMS`。v1.0.4 同时下载 `long-video-title-fonts-ur-bn-v1.0.4.zip`。忽略 Source code。按 SHA256SUMS 核对两个 ZIP 的文件名和 SHA-256，全部匹配后把代码包解压到新目录，再把字体附件解压到含 AGENTS.md 的根目录，确保存在 `release-fonts/ur` 和 `release-fonts/bn`，与 tools 同级。使用短路径，Windows 避开过深路径。下载或核对失败时重新获取同版发布附件，仍失败则报告具体原因。不要向用户索要校验文件。保留原版本和环境。不要直接运行开发分支的旧安装命令。检查磁盘、Python 3.12、Node ≥18、FFmpeg/FFprobe 7–9（ass、libx264、ffv1、aac）和可用的达芬奇。macOS 可用 ffmpeg-full。原始媒体只读。
2. 在源码和 Skill 目录外建立独立环境与工作目录。下文 `PY` 指新环境的解释器完整路径，`ROOT` 指目标 skills 父目录，Codex 默认 ~/.codex/skills，其他宿主采用其实际目录。`WORK` 是可写的本次测试目录。路径用引号。命令写成占位符供 Agent 代入，不要求人照抄。
3. 在解压根目录执行下列命令。macOS 用 python3.12，Windows 可用 py -3.12 建环境。安装器先组装两套 Skill，核对清单及共享文件，成功后备份已有安装再替换。记录实际解释器、安装目录和备份位置。运行期继续使用这个解释器。

```sh
python3.12 -m venv "<环境目录>"
"<PY>" -m pip install -r requirements.txt
"<PY>" -B -X utf8 tools/install.py --skill-root "<ROOT>" --font-resources "<本机授权基础字体 ZIP 或目录>"
```

升级时先省略整个 `--font-resources` 参数，复用旧安装中匹配的字体。首次安装或旧字体不全时，优先使用现有授权合并字体包，同时传给 `--font-resources` 和 `--title-fonts`。直接把 ZIP 路径交给安装器，已解压的目录也可用。安装器在临时目录中按精剪 PACKAGE.json 逐一核验 24 个字体，全部匹配才替换。无需手动解压或另找 SHA256SUMS.txt。Release 的 SHA256SUMS 只用于公开安装包。不要上传字体或从公开渠道寻找授权字体包。安装器自动下载并校验官方 @ffmpeg/core 0.12.10，离线可追加 `--engine "<core-0.12.10.tgz>"`。渲染器解压后与原版的 JS 和 Wasm 分别核验。缺字或版本不合就报告，不用系统近似字体替换。

已收录的新语种如需额外字体，在安装命令后加 `--title-fonts "<本机额外字体 ZIP 或目录>"`，多个来源可重复传。额外字体独立于原有 24 份基础字体，不替代 `--font-resources`。升级自动复用上次安装的同语种同版本字体。查看安装和精剪自检的 `title_languages`，逐项告知哪些已通过 24 张复核，哪些缺少字体。仅缺某个新语种的额外字体时，该语种暂不可用，其他已通过的语种照常使用。补齐后按原步骤重装。

4. 分项验收。以下命令从同一解压目录运行，WORK 先创建，smoke 与 titles 子目录必须是新的。某项阻塞时继续其他独立检查。首次缺模型，确认可下载后运行 `"<PY>" "<ROOT>/long-video-headless/scripts/setup_env.py" install` 再重查。详见[粗剪命令卡](long-video-headless/references/headless-commands.md)。

```sh
"<PY>" -B -X utf8 "<ROOT>/long-video-headless/scripts/bootstrap.py" check --workdir "<WORK>" --report-path "<WORK>/rough.json"
"<PY>" -B -X utf8 "<ROOT>/long-video-fine-edit-headless/scripts/environment_check.py"
"<PY>" -B -X utf8 "<ROOT>/long-video-fine-edit-headless/scripts/fine_workflow.py" smoke --output "<WORK>/smoke"
"<PY>" -B -X utf8 tools/verify.py --skill "<ROOT>/long-video-fine-edit-headless" --out "<WORK>/titles"
```

报告四项结果。① 两套 Skill、解释器、字体 24/24。② 粗剪 ready 和真实 WAV 听审能力，音频不可用看 rough.json 的 doctor，禁止假报通过。③ 精剪 smoke 合成测试和达芬奇可用性分别说明。④ 基础 11 语种 33 组 88 张飞标的 result.json，mismatched 须为空，把 overview.png 给用户看。另核对 10 种扩展飞标各 24 张，包含 ur 和 bn。只对原 8 种扩展正文检查 fonts-ready。发现差异先停用相关版本，保留报告。测试只验证本机样例。课程级识别、真实听审、回片、5.5 和出片另验。不要在首次试跑上传任何文件或消耗付费服务。

## 仅一次的模板接入

先读 [CONTRIBUTING.md](CONTRIBUTING.md)。本地读已有设计，生成可运行的单语种模板，实测后向用户展示预览。严禁修改已采用语种、公共代码、中文行、正文字幕、粗剪及音频。新语种的字体若不在基础清单，先用 `tools/titles.py fonts` 在本机登记，再给 preview 和 check 传入同一个 `--title-fonts` ZIP 或目录。不得改公共清单、借用近似字体或把字体文件加入 Git。新语种只交本语种 template.json 和机器生成的 proof.json。以用户明确同意公开提交为准。

## 日常制作

拍屏先读[拍屏工具](long-video-fine-edit-headless/references/alignment.md)，根据每份交接选择语种。更新时从安装后的精剪目录运行 `python scripts/alignment_tools.py list` 核对 19 个精剪语种及额外的葡语。分别报告代码、模型、短样、人工复核。不要索要旧版源码 ZIP。

打开实际安装目录下两份 SKILL.md，确认版本、语种和项目阶段。按[业务操作图](docs/use.md)判断入口。以粗剪 handoff.json 绑定同版回片和审定文本。已有进度先查记录，沿用原有类别和续跑指令。不同课、演讲与问答独立。禁止替用户填人工审核或伪造证据。缺正文样式、声学适配、翻译或飞标时指出缺项，不能借用其他语种顶替。达芬奇正式渲染由人完成。
