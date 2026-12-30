# `long-video-headless` 业务红线手册（RC19 无头版）

> 本文档收敛原 12 份 Resolve 历史参考文档的全部有效 RC19 业务标准（含最新 `7d96c0f` 零黑三档提速、四色中文锚点、P0 剪辑硬门禁与四轴交付规范），去除已废弃的 Resolve GUI 按钮与历史补丁噪音。原历史参考文档已归档于仓库根 `legacy/upstream-rc19-references/`。

---

片尾无字幕尾段至少 2 秒时，固定分窗核查全部尾段，不以亮度推断是否包装。只删经声画确认的后期尾卡；硬编码回向/心咒文字不能单凭词语正则变成现场念诵，真实藏文念诵、笑声、掌声与互动仍保留。

## 1. 课程建档与命名红线

- **源帧率**：支持正整数恒定帧率及标准 NTSC 恒定帧率（23.976 / 29.97 / 47.952 / 59.94），仍严格拒绝变帧率 VFR 和非标分数帧率。JSON、帧映射、字幕与 FFmpeg 保留精确有理数；仅 Resolve 设置使用其小数显示字符串。无需预转码或改写原片。

- **先问用户项目存放位置**：Skill 与脚本不写死任何个人电脑路径。新建课程前，若用户未说明项目根目录（或已有课程目录位置），**Agent 必须先向用户确认本次课程存放在哪里**，经 `--root` / `intake.json` 传入后在用户指定路径下建档，严禁私自往桌面或默认猜测目录写入。
- **完整项目名**：`YYYY.MM.DD. 地点 机构【课程标题】-目标语言`（日期后英文点+空格；日期来源必填）。
- **六个一级目录**（由 `course_plan.initialize()` 自动生成，`workspace_guard.py` 强制守护）：`xx资料`、`xx视频素材`、`xx音频素材`、`xx模版文件`、`xx经堂场景`、`临时`。严禁擅自删除其中任何默认目录，严禁在课程根目录或临时输出之外散落自建文件夹或临时文件；正式 MOV 底板、导出 SRT 与 HeyGen 上传文件名及校对项目标题一律严格遵循 `delivery_name()`，严禁使用 `-段01` 或裸 `merged.srt`。
- **三条核心时间线命名**：
  - `01`：`【场景编辑检测·<内容>】<地点> <机构>【<标题>】`（保留完整原片 V1 与原声字幕，PySceneDetect 逐镜头真实切分，禁止整段不切）。
  - `02`：`【粗剪·<内容>】<地点> <机构>【<标题>】_<目标语言>`（同一源帧映射剪切并重算逐条字幕 `edited.srt`，严禁改动原片）。
  - `03`：`【观众及中插·<内容>】<地点> <机构>【<标题>】`（收进观众镜头与确认口译交集（V2）、独立中插（V1）及无字幕念咒原声保护素材（V3 `念咒保护`）；无素材时仅落盘 `03.receipt.json`，不空建 `03.otio`）。

---

## 1.1 三类八子类与唯一锁

- `canonical_category()` 只解析正式分类字段及明确编号别名（`演讲2`、`问答1`、`第N课`）；标题由独立 `classify_filename_category()` 初判。
- 标题问答词 → `qa`；演讲词 → `speech`；两者同时出现 → `ambiguous_mixed`；其余 → `course`。`开示`、`A001`、`第33届国际论坛`、`课题研究`、`IraqArchive` 都不会误命中演讲/问答。`QA` 使用独立词边界。
- 八子类合同表在 `scripts/content_contract.py`，JSON 策略须与代码表逐字段一致。`content_route` 为权威，四字段任何矛盾立即拒绝；CLI 不覆盖既有锁。生产 `--config` 仅接受环境/调度参数，阶段图由代码生成。
- 既有探针复用 SRT 与 3–4 段 10s 抽样，不增加媒体遍历。正常一致零停顿；混合名称、默认课程却检出交传/大量口译空档、缺 ASR 等证据不足输出时码冲突，只暂停该片。草稿 `confirmed` 一律为 `false`。
- 无口译子类禁止口译删区、确认口译范围与 Stage 3（含 gate/recut）；三号只抽中插。有口译子类交付必须有本版残译回执，不能靠省略 `--require-residual` 绕过。
- 课程独立喝茶、喝水镜头须看到主讲杯沿贴唇饮用。Stage 1 记 `class=insert`、`insert_kind=tea_drinking`，Stage 4 核实 `keep` 和视频、音频两项。02 原位保留，03 V1 收录。桌上放杯、举杯展示、持杯讲话、杯响均不足以确认。连续讲课中短暂饮用仍属主讲镜头，在已有声画窗口仅给对应停顿加 `tea_drinking` 标签，防止误清理。
- 有字幕念诵跨多条字幕时，至少一条被覆盖一半，才检查两侧邻句。重叠同时小于该句一半和 0.5 秒时，只将合并工作副本的句尾或句首收至保护区边界。独立锚点、逐句互动及说话人切换继续约束合并。单条或无明确主覆盖字幕时保留原隔离。
- `course.ppt_heavy` 浏览抽样为 10s，其余 15s；零锚点必须绑定本轮策略摘要、真实观察文件哈希与完整观察窗口，禁止自动编造理由。
- 问答包括同一人念卡与单题；缺分类的历史只读审阅不自动套问答。粗精 handoff、OTIO、搬迁保留锁与摘要；精剪明确采用 `speech → lecture`。

## 2. 粗剪删留、口译清理与 P0 剪辑硬门禁

1. **片头片尾与包装清理**：完整切除静默片头黑屏/字幕卡/版权卡与片尾无字幕静止卡；开头第一句有效人声必须保留完整起音（不切字头）。
   - 后期制作的莲师心咒尾版归为片尾包装。核实现场内容结束帧后，从 02 移除包装范围，03 和原声恢复交接均不收录该尾版。精剪使用已有模板添加。现场念诵和正文教学播放沿用原声保护规则。
2. **口译删除与残留复查**：
   - `interpretation == "present"`：逐段核实交传口译边界，优先保留主讲完整声画并干净切除口译段；`residual_review` 复听可疑残译并按需触发 `stage3-recut`。
   - `interpretation == "absent"`：保留主讲连续讲解，仅按证据清理无字幕空段、暗场与异常包装。
3. **受保护原声中插（含无字幕与有字幕藏文念诵）**：笑声、掌声、藏文念诵/仪轨/咒语、皈依、赠礼、原声播放视频中插均须保留原声画随底板上传，并在 `aux_media` / `protected-inserts.json` 以 `['video', 'audio']` 交付供精剪恢复。其中**无字幕藏文念诵**严禁在粗剪一刀删掉，必须保留在 `02` 原版时间线并打 `Cyan` 不配音区（`mode: "replace"`、`restore_mode: "restore_av_no_dub"`），同时提取至 `03.otio` V3、`protected-inserts.json` 与 `handoff.json`；**有字幕藏文念诵**以成对 `insert_boundaries` 隔离并保留字幕，在 `handoff.json` 标记 `restore_mode: "replace_av_keep_subtitle"`，精剪原样替换原声画并保留字幕显示。
4. **粗剪 → 精剪 Handoff 资产复用（`rough_cut_reuse`）**：`heygen_return.py` 在 `handoff.json` 中透传 `rough_cut_reuse`（各段底板映射镜头表、已核准原声保护事件含无字幕/有字幕念咒、内容大类与片尾掌声、说话人换人帧点），精剪通过 `fine_rough_reuse.py` 直接读取复用，免去重复全片场检与重听，效果保持一致。
5. **HeyGen 初次使用与 Excel 单次下载红线**：初次下载用户须先按 [heygen-onboarding-and-upload.md](heygen-onboarding-and-upload.md) 完成 OAuth 登录与工作区核对；建好校对项目后强制停在 `await-manual-track-speaker-setup`，待人工在 HeyGen 选好 Track/Speaker 并保存后，同视频段**仅下载 1 次** `master-proofread.xlsx`，其余所有语种共享复用该表，不再每语种重复下载。
6. **P0 剪辑硬门禁（`editorial_qc.py` + `edit_finish.py` + `headless_timeline.py`）**：
   - 开头纯净门禁：切净包装及无声黑场，淡入与首音重叠时只切首音/首字幕之前，保留原声完整并记录真实稳定亮帧，严禁为去淡入截字；
   - 左右剪口 `< 1s` 闪帧残片门禁（`cut_flash_sliver`，严禁无字幕覆盖的跳切残片）；
   - V1/A1 输出时间线零断帧/空隙/错位（`output_timeline_gap_or_overlap`）与剪口异常纯黑/断帧画面门禁（`join_black_frame_leak`，仅放行已核准暗景列表）；
   - 结尾静止卡门禁（`outro_static_card`）；
   - 实际拼接 6 秒 WAV + 12 帧接点图实听实看复核（Stage 6）；`finish_check`、`rough_delivery`、`delivery_plan.context()` 与达芬奇导入均强制校验实际听审、`editorial-qc.json` 与接点连续性，未过关禁止交付或导入。

---

## 3. 四色中文语义锚点与三号素材

- **锚点定位原则**：只在真正的内容关键点打标（主讲切换、关键手势/指向/展示、语态切换、受保护笑声/掌声同步点），严禁把普通换镜或日常手势泛打为锚点。
- **四色语义标记分离**：统一使用可读中文标签并按语义分色（Blue / Cyan / Pink / Purple），导入达芬奇审阅时完整保留 `note` 与 `customData`。
- **三号素材**：通过 `aux_media.py plan/export`（及问答片 `aux_media.py export-protected`）导出独立中插与观众素材，严禁自造下游无法识别的临时 JSON。

---

## 4. 多语种分组调时、协议 B 与 RC19 双底板组

合并字幕新增西班牙语和瑞典语每分钟 800 个字母或数字，阿语每分钟 700 字、粤语每分钟 400 字（这两种计入空格），均不计标点。印地语按每秒 5.8 个音节初估，日语按转为平假名后的每秒 7 字初估，忽略空格与标点。读音估算只用于计时，不改写译稿。人名和多音字请结合试读复核。

1. **确认语速、120s 合并上限与重译校验**：严格使用 `assets/language-rates.json`（17 语种统一 **`check_duration_ms = 120000`**，含泰米尔语 **`ta = 450`** 有效字符/分钟）与 `assets/merge-groups.json`，支持跨平台文件锁下的多语种分组并发合并（`delivery_plan.py merge-jobs-*`）。非硬边界 `no-dub-*` 微锚点与 `Purple` 视觉标记不得额外切碎连续字幕块；若个别语种重译，须先执行 `delivery_plan.py verify-retranslation` 核验新 SRT 满足目标语速并重新完成 `merge` 生成同版 `merge.json` 回执后，才允许导入达芬奇 `04` 轴。
2. **主动汇报停点与自动续跑纪律**：字幕合并前（粗剪交付后）及导入达芬奇 `04` 轴后，所有入口均输出 `human_review_prompt`（`must_notify_user: true`）提醒 Agent 主动向用户汇报成果与 6 大卡点/04 轴复看；粗剪内部及多语种流水线中的普通可恢复失败标为 `auto_continue: true` / `requires_user_input: false`，Agent 必须自主修复复检并继续，不反复反问用户“是否继续”。
3. **声学锚点协议 B（`acoustic_anchor_bindings`）**：仅允许 `exact` / `early_onset` / `late_onset_preroll` / `prev_tail_overlap` 四类显式证据绑定，严禁无证漂移。
4. **零黑三档提速与 RC19 双底板组（`original` / `padded`）**：
   - 优先在安全语速档位内通过完整句边界借时消化缺时，避免不必要的补黑；
   - 仍缺时时严格采用 **RC19 双底板组**：合格语种固定走 `original` 原版组（结果绝不迁移）；仅缺时语种共用一条 `padded` 补黑组（复用单份校验纯黑母片，仅在已核完整句末插黑，派生只读 `shared-base-*.otio` 与红色 `补黑###` 标记，**永不改写已验收 `02.otio`**）。已彻底废除旧减速与同镜头补画。
4. **交付与 HeyGen 交接红线**：
   - 导出底板与 HeyGen 上传的视频文件名、来源纯中文 SRT 文件名及校对项目标题均按 `delivery_name()` 生成并由 `workspace_guard.py` 强制校验（禁止 `-段01` 或直接上传 `merged.srt`）；
   - 平台上传、建校对项目及保存回读**必须逐项核验下方全部固定配置**；
   - `insert_actions` 及 `protected_audio_actions` 必须保留 `protected_audio_kind`、`has_subtitle` 与 `restore_mode` 供精剪恢复原声画；
   - 导出、上传须获用户当次明确授权；最终生成由人工点击。
   - 达芬奇四轴审阅交付规范详见 [resolve-delivery-spec.md](resolve-delivery-spec.md)。

## 5. HeyGen 固定配置红线（网页、API 与交接合同一致）

**网页默认常为 Speed，必须在提交/建项目前手动切换 Precision。** 首段及后续加语种均核验，不能凭历史设置推断继承成功。

| 网页中文 / 英文选项 | 必选值与字段 |
| --- | --- |
| 翻译引擎 / Translation Engine | **Precision**，严禁 Speed；`mode: "precision"` |
| 动态时长 / Dynamic Duration / Video Stretching | **关闭**；`enable_video_stretching: false` |
| 语音优化 / Speech Enhancement | **关闭**；`enable_speech_enhancement: false` |
| 保留原音乐 / 背景声 / Keep Background Sound / Music Track | **关闭**；`disable_music_track: true` / `keep_background_sound: false` |
| 保留原始质量与格式 / Keep Same Quality & Format | **开启**；`keep_the_same_format: true` |
| 校对后再翻译 / Proofread before translate | **选择**；`proofread_before_translate: true`，来源逐字稿为同段合并纯中文 SRT |
| 生成 / Generate / Translate | **永不自动点击**；`generation_allowed: false`，最终由人工亲自点击 |

语种映射固定为：`mn` 蒙古语/蒙语 → **Mongolian (Mongolia)**，`uk` 乌克兰语 → Ukrainian，`it` 意大利语 → Italian，`mg` 马达加斯加语 → Malagasy，`he` 希伯来语 → Hebrew，`fr` 法语 → French，`my` 缅甸语 → Burmese，`tr` 土耳其语 → Turkish，`de` 德语 → German，`ta` 泰米尔语 → Tamil，`id` 印尼语 → Indonesian。

唯一代码来源为 `heygen_upload.py::REQUIRED_HEYGEN_PROOFREAD_SETTINGS`，交接在顶层与 `proofread_settings` 同时保存。新建、登记与网页提交须带齐设置；任何显式 Speed 或违规开关均报错。旧账本缺新增字段只允许只读核对，不能自动补称已验证；继续写入前重新观察并完整登记，不能重传视频或新建重复项目。API 用 `disable_music_track` 关闭音乐，用 `/v3/video-translations/proofreads` 实现校对后再翻译，`keep_background_sound`、`proofread_before_translate`、`generation_allowed` 为本地合同字段，不额外发送未支持的 API 参数。逐步网页核对表见 [初次使用指南](heygen-onboarding-and-upload.md)。
