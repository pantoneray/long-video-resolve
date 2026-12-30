> 此页仅供已经使用旧 ZIP 的设备维护。新安装按[内置拍屏说明](../../../references/alignment.md)操作，无需另取源码 ZIP。

# 在 Mac 上安装和使用 CTC

本页只负责安装、适配和样例验证，不连接 Resolve／HeyGen，不改课程工程。工具包 ZIP 路径、SHA256 和语言目录映射读取 `~/.config/resolve-fine/alignment-adapters.json` 的 `sources.team-ctc` 与 `languages`。无需重新下载源码仓库，也不修改随包源码。

## 环境与模型

使用 Python 3.11、PATH 中的 FFmpeg 和 ffprobe。按 ZIP 内 README 保留每种语言的完整目录。安装根目录为 `~/.local/share/resolve-fine/team-ctc/<ZIP校验值前16位>/`，源码在 `source/`，虚拟环境在 `envs/`，本机配置、日志、样例输出分别在 `configs/`、`logs/`、`runs/`。这些不放进 Skill 发布包或课程目录。

当前已核 ZIP 的 my、tr、ta、he、uk、it、mg、mn、de、fr 使用完全相同的依赖和固定模型，可共用 `omni-py311` 虚拟环境。id 使用不同版本的 Torch／Transformers 与模型，单独用 `indonesian-py311`。不要把两份 requirements 混装，也不要回退成已有蒙语 W2V-BERT、其它语言模型或相近语种。

| 组 | 固定模型 | 版本 |
|---|---|---|
| Omni，十种语言 | `EmreAkgul/omniASR-CTC-300M-v2-ONNX` | `6c1096d65763f1d268a7ed61fe8874596f0a4eb8` |
| 印尼语 | `cahya/wav2vec2-large-xlsr-indonesian` | `fe66c9f1114e958d0c08de5dcc7e82bb8001d4a1` |

先查现有 Hugging Face 缓存。缺模型时，用相应虚拟环境运行 `team_ctc_models.py omni|indonesian --receipt <本机模型回执.json>`；复用标准缓存，限制 HTTP 超时，并做三次指数退避重试和固定权重 SHA256 校验。此命令只下载模型，不读取或上传素材。常规适配器运行强制离线。

虚拟环境需分别按 ZIP 的 `ctc_languages/requirements.txt` 与 `indonesian/requirements.txt` 安装，再用 `team_ctc_setup.py` 生成绑定配置。该命令校验 ZIP、保留完整语言目录、检查 CLI 启动并登记 `pending`；不会把 CLI 启动或缓存完整当成精度通过，也不会覆盖已经 `verified-local` 的项目。安装顺序固定为 my、tr、ta、he、uk、it、id、mg，然后 mn、de、fr。

本机 id 的 Torch 2.1.2 旧 ARM64 wheel 内平台标签曾错误写成 x86_64。已核实际 Mach-O 为 ARM64，CPU 运算与指定模型严格加载通过，仅在该虚拟环境内修复 WHEEL／RECORD 元数据，未改版本、二进制、工具源码或共享 uv 缓存。原元数据和修复回执留在安装根目录；不能把其它机器上的任意平台错误套成同一问题。

## 原始声学时间和显示时间分开

默认显示版的短间隙采用中点交接，可能前移后一条开口。`team_ctc_adapter.py` 运行对应语种的对齐入口，读取其显示版并完整保留审计，逐条核对编号、正文、顺序与显示时间。只从同次审计的 `raw_start/raw_end` 重建声学 SRT，保留原字幕编号、正文和换行。缺原始字段、审计串号、显示文件与审计不一致、越界或重叠时拒绝采用，不猜原时间。

适配器报告绑定音频、输入字幕、声学输出、模型版本、运行配置和源码 ZIP 的哈希，保留原始审计记录、每条原始区间和首中尾检查。首中尾使用不受强制字幕约束的贪心识别诊断与 PCM 能量交叉检查；分数是机器诊断，不是已校准的精度概率，也不冒充人工核听或独立参考。

拍屏先保存同版原声学稿，再按[统一字幕短缝规则](subtitle-gaps.md)依次生成初步显示、完成静音及中插处理，并核准最终字幕轨。最终普通短缝闭合、受保护留白保留，后一条实际开口固定；模型精度仍按独立声学证据核验。

## 无课程样例测试

用原有短音视频和同版 SRT，不剪课程、不调用 SDK、不补造课程交接：

```sh
python3 scripts/fine_edit.py align \
  --sample-manifest /本机/某语种样例.json \
  --sample-output /本机/新的测试运行目录
```

样例清单：

```json
{
  "schema": 1,
  "language_code": "my",
  "media": {"path": "/本机/样例.wav", "sha256": "文件SHA256"},
  "srt": {"path": "/本机/原字幕.srt", "sha256": "文件SHA256"},
  "reference": {"path": "/本机/独立声学参考.srt", "sha256": "文件SHA256"},
  "reference_timing": "raw-acoustic",
  "reference_evidence": "对应实际发声的独立核对依据；不是模型输出或显示中点"
}
```

样例测试可读取 pending 的候选配置，正常课程入口仍只选 `verified-local`。没有 reference 时可以运行并保存诊断，但维持 pending。参考只在生成后比较，不参与推理或调时；编号、正文、顺序须相同，全部声学起止误差严格小于工具包 README 的 500 ms 标准，并通过本版首中尾检查，才写 `verified-local` 和带哈希的验证回执。旧的机器对齐稿不能冒充独立参考。样例通过不等于任意长讲座均已验收。

正常课程继续用原入口 `fine_edit.py align --handoff ...`，无需另选对齐脚本。缺环境、模型、同版样例或验证未过，仅暂停该语种，继续其它语言。
