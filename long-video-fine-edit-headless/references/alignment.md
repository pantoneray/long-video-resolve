# 拍屏 · 让字幕跟上回片里的声音

把这句话发给 AI 即可。

> 帮我给这批回片做拍屏。按每份交接文件的语种选工具，复用已验证的配置。缺什么先告诉我，做完给我看哪些要听审。不要改字幕原文。

工具源码在精剪 Skill 的 `alignment/`，正常安装时一起复制。无需另找拍屏源码 ZIP 或登录其他代码仓库。模型、词典和拍屏运行环境另行准备，不随代码分发。字幕样式、飞标和拍屏是三项独立检查。

## AI 执行顺序

1. 从每份已核验交接的 `language_code` 读取语种，按语种分组。同一台电脑可以处理多个语种。冲突或缺失才问用户。保留已验证的配置和正在进行的课程。
2. 在精剪目录运行 `python scripts/alignment_tools.py list`。只列出仓库提供的工具，不能据此报告模型已装或拍屏准确。按下表建独立环境，复用同组模型。不要改动剪辑主环境。下载大模型前说明缺项并确认，首选已有缓存。
3. 用拍屏环境的 Python 运行下面的准备命令。默认只读本地模型，允许下载时再加 `--download`。配置放在 Skill 与课程之外，按版本、语种分别保存。示例中的法语可替换为任一支持的语言代码。

```sh
python scripts/alignment_tools.py prepare --lang fr --config "<配置目录>/fr.json"
```

| 语种代码 | 所需环境和模型 |
| --- | --- |
| de fr he it mg mn my ta tr uk ja ru pt | Python 3.11，安装 `alignment/ctc_languages/requirements.txt`，共用 OmniASR。日语、俄语为新增试用，须先听审。葡萄牙语仅提供拍屏。 |
| sv | 同一套 CTC 环境，瑞典语使用独立 VoxRex 权重。 |
| ar id pl | 另建 Python 3.11 环境，可共用 `alignment/polish/requirements.txt`，三个语种各用自己的 XLSR 权重。 |
| es | 激活含 Montreal Forced Aligner 和 FFmpeg 的 Python 3.11 环境，安装 `alignment/spanish/requirements.txt`。加 `--model-dir` 指向含 `spanish_mfa.dict` 和 `spanish_mfa.zip` 的目录。可通过 MFA 的 `mfa model download dictionary spanish_mfa` 和 `mfa model download acoustic spanish_mfa` 分别获取，再将两份资源放在同一模型目录。 |
| hi | MFA 环境安装 `alignment/hindi/requirements.txt`。加 `--model-dir` 指向含 IndicMFA 的 `Hindi_All_Acoustic.zip` 的目录。缺授权资源时只暂停该语种。 |
| yue | 独立 MFA 环境安装 `alignment/cantonese/requirements.txt`，本机 Qwen 粗定位、HKCantonese MFA 精对齐。准备时加 `--download` 获取模型与词典。正式运行不启用远程助手。 |

各环境都要能调用 FFmpeg。按 `python -m pip install -r <上表对应文件>` 安装依赖。MFA 环境可用 `conda create -n lvr-mfa -c conda-forge python=3.11 montreal-forced-aligner ffmpeg` 后激活。运行精剪时也要能找到相应的 MFA 可执行文件。葡萄牙语另保留独立 MFA 工具 `alignment/portuguese/align_srt.py --help`，精剪的葡语拍屏配置默认走 CTC。

4. 先用同语种短样和目标语单语 SRT 核对。精剪会从双语稿中取目标语，单独测样时由 AI 先提取目标语，尤其不要把日语汉字误删或混入中文翻译。输入必须保留编号、顺序、分行。用剪辑环境在精剪根目录执行下列命令，样例目录须为新目录。

```sh
python vendor/long-video-resolve-fine-edit/scripts/fine_edit.py align --sample-manifest "<样例清单>" --sample-output "<新目录>" --config "<配置目录>/fr.json"
```

样例清单由 AI 生成，为 JSON 对象。填 `schema` 为 1、`language_code` 为实际代码、`media` 和 `srt` 各为含绝对路径 `path`、实测 `sha256` 的对象。可另附同版独立听审稿 `reference`（相同对象结构）、`reference_timing` 为 `raw-acoustic` 和真实 `reference_evidence`。不可拿本次输出或已延时的显示版作参考。无独立参考时只报告试跑和待复核。显式配置试跑不写注册表。

5. 通过对应验收后单课给精剪命令加 `--config "<配置目录>/fr.json"`。批量清单按每个任务的 `config` 分配，不共用一个语种。沿用原有首、中、尾检查与人工复核。MFA 没有独立识别结果，必须听审对应片段，按现有复核流程确认。异常、低置信度或无证据时停下，禁止自动批准。工具返回原始时间，字幕显示留白由精剪单独处理一次。

## 来源

按授权摘取 Firelotus 多语种工具 9ea13188 和粤语工具 951ef865 的运行代码。合并重复的共用引擎，西语和葡语 MFA 改为命令行，保留葡语 CTC。日语和俄语是本仓库对共用引擎的扩展。未包含原项目历史、课程样本、模型权重或私有配置。
