# 本地审查及交付契约

入口从 `handoff.json` 开始。运行目录 `headless-rc19/` 的 `state.json` 记录当前进度和需要补齐的证据。每个已通过节点的 `result.snapshot` 指向只读时间线，保留 V1/V2/V3、A1/A2、字幕、标记及源帧映射。所有区间使用从正片第 0 帧起的半开帧坐标。

## 局部取证与审查

需要本机真实素材时，从相应节点的 `result.snapshot.path` 提取：

```powershell
python -X utf8 scripts/fine_evidence.py --snapshot "<snapshot.json>" --range 100 160 --output "<run>/evidence/100-160"
```

输出实际可见 V1/V3 纯画面 MP4、独立 A1/A2 WAV 和哈希回执。试听淡化时取证范围须包含整段带淡化的音频。场景候选按原生回片源帧定位。

Agent 审查文件默认位于 `headless-rc19/reviews/`。组装前使用 [RC19 原画对应](../vendor/long-video-resolve-fine-edit/references/source-return-reference.md) 的结构填写 `source-reference.json`，或复用交接旁已核准的同版 `source-reference.json` 回执。其余审查使用本次真实 `handoff_id` 与节点输入的 `candidate_fingerprint`。

## 5.2 现场声音核查

交接主轴由 `handoff.anchors` 提供。把本次采用的其他审核轴快照按修订顺序写入 `handoff.source_marker_axes`，或在原命令中重复传入 `--source-marker-axis <snapshot.json>`。核对同项目、同帧率、同画面剪辑坐标。经批准的后版标记可按原标记 ID 更新边界。保留原声的区间逐帧对应到 `source-reference.json` 的音频恢复事件。

逐段独立检查实际上传粗剪和目标语回片的全段音频，包含与讲话重叠的笑声、掌声和互动。可以通听，也可以使用针对现场声音的全片候选检测，再复听候选及其上下文。VAD、字幕间隙和既有标记可用于定位。原声存在而回片缺失时按实际范围恢复。**硬规则：讲者在镜头内的念诵（`chanting`）及含原声的中插（`insert`），因 HeyGen 消音时会同步闭口或改口型，严禁仅恢复 `["audio"]`，必须使用 `restore_components:["video","audio"]` 同步恢复底板原画 V1 与原声 A1；笑声/掌声/现场互动默认也须使用 `["video","audio"]`，仅当确系镜头外声音且无口型冲突时，方可显式填写 `off_camera_audio_only:true` 与 `mouth_sync_evidence` 后仅恢复 `["audio"]`。**回片已保留同一声音且审核轴明确要求采用上传原声时，在事件和局部核查凭据同时保留 `return_preserved:true`、填写 `restore_original_audio:true`，按上述声画组件硬规则填写 `restore_components` 与 `audio_source_frames`。原声画中插前置到 5.5 静音扫描与对照轴之前回接，并排除普通原语讲话。

按请求模板写入 `reviews/field-audio.json`，每个上传分段分别登记 `original` 和 `return` 的素材引用、半开扫描范围、`method`（`full_audition` 或 `full_audio_event_scan`）、重叠讲话覆盖情况和实际核查依据。每个候选填写半开原生帧 `frames`、`audition_evidence` 和 `decision`。确认属于现场原声事件时填写 `event` 和 `event_id`。已排除为原声事件的候选填写 `not_original_event` 并说明原因。已确认在回片保留的事件须有两端证据。候选未核清、明确原声要求未落实或缺独立核查时，现有取证流程补查后续跑。

渲染前索引逐帧回读 A1 的媒体、源帧偏移和覆盖，记录 `field_audio_readback`。任一已核准原声缺帧、偏移、静音或被回片替代时停止出具本轮预审索引。

## 5.2 场景候选

场景检测待复核仍使用 RC17 `scenes/NN/review.json`，包含原报告 `scan_sha256` 与候选帧的决定，保留同源画面证据。

## 5.5／5.6 保护与静音

| 文件 | 输入节点/证据 | 需要核对的字段 |
|---|---|---|
| `protection.json` | 5.2 组装快照、`request-items/5.5_5.6_silence.json` 提供的 A1 VAD、独立 A1/A2 PCM、原画对应 | `policy:"headless-rough-cue-audio-v8"`、`a1_speech_scan:{path,sha256}`、`protection_scan_complete:true`、`green_boundaries_checked:true`、`protection_evidence`。`protected` 每项填写已核实现场事件的 `frames:[a,b]`、类别 `reason`、`evidence`、同版 `event_id` 和实际边界的 `boundary_evidence`。有可删片尾时填写 `tail:{target_content_complete:true,evidence:...}`，核对原画原声及末句是否完整。本节下方说明 `pending_sounds`。 |
| `silence-approval.json` | `<run>/silence/comparison-packet.json`、达芬奇 `【对齐与静音刀口对照】` 导入回执 `resolve-review/silence-comparison-ready.json` | 强制人工审核门禁回执（状态 `waiting-human`）。先运行 `fine_review_resolve.py --silence-comparison` 在达芬奇生成对照轴，人工审阅后运行 `fine_review_resolve.py --approve-silence` 自动回读并写入 `policy:"human-silence-review-v1"`、`approved_by_human:true`、`comparison_receipt` 及最终 `approved_cuts`。Agent 不得代签。 |

依据[静音标记规则](red-blue-green.md)复核本版。A1 VAD 从第 0 帧扫到正片结束，使用本机 faster-whisper 的 Silero 和 80 ms 短讲话检测设置，关闭模型边界补量。从讲话或字幕较晚的尾端留 6 帧，下一句起音前留 60 ms。蓝标和片尾使用同一份已绑定的 A1 检测。绿标独立按事件证据确定。旧版同素材、同快照、同一份 A1 扫描的回执可复用其绿标和片尾证据。旧 `uncertain` 字段自动忽略。

请求中的 `rough_cue_audio` 由 5.1 台账生成。按粗剪原字幕 ID 核对整组回片源帧 `src` 和当前 A1 帧段 `frames`，组内停顿全部保留。组外扣除既有保护后剩 1 帧也删。无需填人物、机位或短停顿判断，旧回执的 `short_speech_pauses` 不再参与删剪。删剪回执的 `checks.rough_cue_audio` 和 `checks.rough_cue_audio_after` 分别记录合拢前和回读后的映射。

使用当前 5.2 组装快照的 A1，并结合字幕核对疑似弱语音。取证窗口须包含候选范围外邻近的安静底噪，至少三帧。按静音标记规则逐帧测量 A1 后确定红标实际范围。确认有一段连续且无法辨认的声响时，在 `pending_sounds` 填 `continuous:true`、实际声响的 `frames:[a,b]`、`reason`、复听和边界依据 `evidence`、同版取证的 `a1_evidence:{path,sha256}`（指向 `fine_evidence.py` 产生的 `evidence.json`）。两侧都是静音的孤立短声随空档判蓝。旧 `pending_sounds` 仅在已核实连续性时采用。已由语音、字幕、留量或绿标保护的帧按原规则处理。标完局部红标后继续精剪，到渲染前审核回看。确认性质后更新对应记录并续跑。

已处理静音回执在 `silence/` 下，明确列出原删剪帧、保留标记、预测结果、采用快照。局部调整只使用当前坐标。

#### 5.2 首尾死静音回缩防回归规则表

| 规则 | 强制保障 |
| --- | --- |
| 5.2 声学台账入账与时间线组装时，对每条 `raw_start`/`raw_end` 做首尾死静音回缩（回缩 ≥ 1.0s 且 ≤ −50 dBFS 的首尾纯静音，过滤两侧各 ≥ 200 ms 死静音包裹的孤立杂音脉冲、不误切爆破音闭塞段），同步收紧台账保护区与字幕尾边界；合并字幕内部停顿 1 帧不动，由原有 5.5 正常切除暴露出的组外静音 | `fine_speech_silence.trim_dead_silence_edges()`、`fine_headless_integrity.build_speech_ledger()`、`fine_timeline.clamp_subtitles_to_ledger_edges()` + `test_fine_dead_silence.py` |

## 5.7 恢复审查

| 文件 | 输入节点/证据 | 需要核对的字段 |
|---|---|---|
| `restore.json` | 5.2 组装后的当前时间线（前置在 5.5 静音扫描和对照轴之前）及 `restoration_required` | `boundaries` 只登记遗漏的 `event_id`。每项含 `range:[start,end]`、`evidence`、`speech_boundaries_verified:true`、`picture_boundaries_verified:true`。每项须明确 `restore_components`（`chanting` 与含原声 `insert` 强制 `["video","audio"]`；其余现场声仅填 `["audio"]` 须附 `off_camera_audio_only:true` 与 `mouth_sync_evidence`）。带声音另填 `audio_source_frames`、`source_audio_content_checked:true`、`unrelated_source_speech_excluded:true` 和 `original_av_verified:true`；现场原声需附具体 `audio_boundary_evidence` |

## 5.8 剪口、收尾与短镜头

| 文件 | 输入节点/证据 | 需要核对的字段 |
|---|---|---|
| `cuts.json` | 5.7 后 V1 切点与不足 3 秒镜头，见 `request-items/5.8_cuts.json` | `decisions` 按候选 ID 填 `decision:keep/yellow/pink/sky`、`evidence`（`yellow` 同机位跳切、`pink` 闪帧短残片、`sky` 天蓝重复画面/源帧回跳片段）。已判无效的残片按回片源帧定位，重新核对 5.5 的语音保护和现场保护并续跑 |
| `finishing.json` | 当前字幕时序与 `restored_audio` | `fades` 按恢复事件 ID 记录（笑声可省略） `safe_in`、`safe_out`、可选 `protected`、`evidence`。按 [RC19 接头规则](../vendor/long-video-resolve-fine-edit/references/finishing-plan.md) 登记 `cutaways` 数组。每条填写 `picture_verified:true` 和实看归组的 `picture_group`，无补镜时用空数组 |
| `short-shots.json` | 最终轴 `shots/short-*.json`，取证核对实际可见画面 | `short_shot_resolutions` 按每项 `frames` 提供 `reason`、`evidence`、`actual_playback_checked:true`。确认 V3 确实遮挡后记 `covered` 与 `v3_visible_verified:true`，确认保留的有意义短镜头记 `meaningful-native-shot` 与 `required_picture_verified:true` |

跳接复核请求的每项附带 `evidence_page`。打开对应页面查看已核验源帧的跳接前后画面、附近的声音保护标记和字幕，以及观众备用素材索引。页面显示取帧失败时，打开源素材复核该帧后再提交决定。

- 逐个实看黄标、粉标和天蓝标（重复片段）前后的连续画面并听 A1。主讲人变化不大可保留，有掌声或正在显示观众提问时保留原画面。只在确认明显跳切、闪帧或重复片段且有相符素材时用 V3 补镜。素材不足时优先处理最突兀的剪口，其余留原标记和依据。少于 3 秒是复查条件，真实重要的短画面按实看依据保留。
- 主持人讲话期间保留原画面。逐段核对候选补镜及可调整窗口涉及的主持人发声，在 `finishing.json` 的 `host_speech` 登记 `frames:[开始帧,结束帧]` 和声画复核 `evidence`，范围按正片半开帧区间填写。V3 补镜的完整区间须避开这些发声帧。相应黄标和粉标记 `host-speech`。
- 从本场已核验的备用画面选择连续、与上下文相符的观众镜头，保持同帧率、原速，只铺 V3 画面，沿用 A1 和字幕时序。先用一条连续镜头完整遮住 `cover_frames`。满足遮挡后依次选 2–3 秒、超过 3 秒至 4 秒、1.5 秒至不足 2 秒。遮挡范围超过 4 秒就选足够长的连续镜头。单条成片补镜至少 1.5 秒。超过 4 秒的源镜头可截取约 2 秒的连续片段。
- 实看画面并给每个不同构图或反应分配稳定的 `picture_group`。切自同一长镜且人物与构图基本相同、明显重复的反应，或重叠的源帧均视为同一观众画面。按同一条最终时间线的半开帧范围计算 `下次开始帧 − 上次结束帧`，间隔满 300 秒才可复用。50 fps 时差至少 15,000 帧。片尾另存的备用素材不在正片补镜内。
- 在 `finishing.json` 的 `marker_review` 按标记帧记录 `decision` 和 `evidence`。使用 `minor-motion`、`applause`、`audience-question`、`host-speech` 或 `keep` 保留原画面。决定为 `cover` 时才登记相应 `cutaways`。旧的黄标例外记录仍可读取。终扫时保留例外的短镜头记 `retained-cut-exception`，附实际播放依据。
- 根据 5.7 同版恢复清单的事件类型处理 A1。笑声（laughter）两端均为 0 帧，清除旧的片段渐变，保留素材自身的声音变化。
- 同源掌声（applause）在 A1 首尾相接、源帧正向且不重叠时，按一阵处理。即使中间删过原片帧，也只处理整阵最外两端，所有内部剪口两侧均为 0 帧。无需手工登记连续组。中间有其他声音、时间线空隙或换源时分开处理。原有同轨同源且源帧连续的人工组仍可在 continuous_native_audio 中按顺序登记 events 和核听 evidence。
- 对其余应处理的端点逐侧核对，含片尾。原声有自然渐变的端点在 existing_source_fades 登记 in 或 out，已有的外侧淡化沿用，其余外侧按核准余量加 8 帧。调整后检查 A1 接点及整轨峰值。

#### 5.8 超短跨机位闪帧防漏标规则表

| 规则 | 强制保障 |
| --- | --- |
| 5.8_cuts 对所有 `short-shot` 候选自动计算 `duration_frames`、`duration_seconds` 与入切/出切灰度 MAE（`in_mae`/`out_mae`）；凡时长 `<= 0.30s`、未与绿标保护区重叠且 `in_mae >= 25.0`、`out_mae >= 25.0` 的跨机位闪帧强制置 `flash_frame_alert: true`，审查提交 `keep` 或 `yellow` 一律硬拦截，必须标为 `pink` | `fine_cut_evidence.evaluate_short_shot_flash()`、`fine_cut_evidence.detect_flash_frame_alerts()`、`fine_timeline.apply_cut_review()`、`fine_headless.cut_stage()` + `test_fine_flash_frame_guard.py` |

## 5.9 字幕定时与间隙

| 文件 | 输入节点/证据 | 需要核对的字段 |
|---|---|---|
| `subtitles.json` | 5.8 时间线；`request-items/5.9_subtitle_timing.json` | `decisions` 键为每个候选 ID，值含 `decision:keep/sand/move`、`evidence`；move 还须 `frame`、`same_acoustic_valley:true`、`speech_preserved:true`，若起点变化还需 `onset_verified:true` |
| `caption-gaps.json`（可选） | 5.9 当前字幕时间线 | 自动继承现场声绿标和恢复了原声的区间。纯画面 `insert` 绿标及仅恢复画面的事件按普通字幕间隙处理。已随回片保留且需字幕留白的中插，通过 `protected` 或 `protected_events` 提供同版范围与依据。其余相邻字幕间隙一律延长前条闭合，包括恰好 2 秒及超过 2 秒的间隙。 |

字幕收尾状态见 `state.json` 的 `5.9_final_caption_gaps`。回读时逐一核对剩余间隙的帧范围与保护依据。不改变 5.2 对照轴的时码。通过时该节点的 `result.receipt` 绑定决定和实际读回的时间线。后续换行保持时码，达芬奇审阅索引引用该回读及同版最终 SRT。用 `--stop-after captions` 可单独检查字幕。

- 字幕闭合后重新核查 V3 补镜区间，在核准窗口和原速源余量内尽量将一端贴齐最终字幕。最小调整后仍须完整遮挡、避开主持人讲话及其他保留原画面的区间，并满足 1.5 秒下限和按上次结束至下次开始计算的 5 分钟间隔。无法安全贴齐时保留有效遮挡，在 `final_cutaway_alignment` 记录帧段和原因。

## 5.10 音量审查

| 文件 | 输入节点/证据 | 需要核对的字段 |
|---|---|---|
| `volume.json` | 当前交接和 5.9 快照 | 5.10 触发局部试听或需要局部调整时提交，字段见 [5.10 音量回执](#510-音量回执)。 |

## 5.11 飞标审查

| 文件 | 输入节点/证据 | 需要核对的字段 |
|---|---|---|
| `titles.json` | 5.10 剪后调音时间线；课程飞标审定翻译文件、语言包和片尾实际画面 | `text_evidence`、`text` 三组 target_course(topic,venue,date)、speaker(target_name,chinese_name)、chinese_course(topic,venue,date)；`caption_timing_verified:true`、可选 `resolve_subtitle_line_limit`（已核对的项目每行上限）、`ending:{status:applause/no-applause,frame?,evidence}`、`fonts` 按 `字体家族|字重` 绑定 `{path,sha256}`；可按原样式选填 `subtitle_style:{font,style,size,bottom,line_spacing}`。核实同版译稿，可带原 RC17 `translation_source` 记录 |

语言包按回片语种精确匹配。讲者段的双语文案与右下角取自对应语种和类别的预制 PNG。项目审查中的讲者字段用于同版来源核验。默认使用 libass 按本课文字适配左侧飞标，保留中文固定字号与语言包角标。 `titles.json` 中的 `headless_left_fit` 记录各行可见边界、字体及透明样张，`title_stills` 记录飞标与最终字幕的正片同屏静帧。`caption_reflow` 记录因实际字形超宽而按词换行的条目，保留 SRT 正文和时码。可用 `--stop-after overlays` 生成这些材料，已有同版原生结果时也可以用 `--profile <json>` 采用。

- 左侧目标语卡和中文信息卡按可见字形两端对齐。逐张回读两行，左右边缘差各不超过 1 px，右缘不超过画面宽度的三分之一。仅问答短场地名可按下述规则保留右缘差。双语讲者卡左对齐，中文行宽 187 px（1080p）。
- 问答首行放场地名，去掉附带国名，保留正式名称里的地名。目标语按同一场次和语种的「地点短译」取稿。过短的名称可在源表同一行填写可选列「地点长译」，有值时优先使用。洛杉矶 UCLA 可按本场定稿字幕用本地化校名，乌克兰语采用 UCLA 加城市名。纽约 BSA 保留源表中的当地语城市名，去掉国名，不猜测机构全称。旧版信息卡的字段须与同一审定行吻合才可自动换序或替换短名。原始审定表保持不变。
- 问答第二行左侧固定用“现场互动”的审定译文（问答行「主标题短译」），右侧用「日期飞标」。场地、互动标签、日期对应原生模板字段 `topic`、`venue`、`date`。第二行沿用各语言包字体和字重。按[飞标固定字号表](flying-titles.md)回读。
- 11 个语种的问答目标语卡和中文卡均采用 `layout-constraints.json` 的首行上限。字距系数最高 2.0（自然值 1.0，每个间隔最多增加 1 em），实际可见宽度不得超过首行自然宽度的 1.65 倍。印尼语问答目标语首行的多词场地名可放宽至自然宽度的 2 倍，字距系数上限和画幅安全区不变。第二行文字与日期保持自然字距，保留规定间隔。只在限内拉开首行字距，保持字形比例及缅文组合字形。若限内仍无法两端对齐，首行采用不超限且最接近第二行的可见宽度，单字无间隔可调时保留原宽。两行左缘差仍须不超过 1 px，第二行不得压缩。回读核对右缘差与排版记录一致，允许首行短于第二行，不报错并继续生成渲染前索引。
- 缅甸语首行沿用 Myanmar Sangam MN Bold，第二行和日期统一用 Myanmar MN Regular。两项共用同一基线，日期不单独上移。按可见字形检查留白。
- 片尾只有已核实的掌声可让飞标提前结束。笑声、念诵或其他绿标沿用正片结束点。片尾绿标包含多类事件或缺事件分类时，查 A1 和原声证据确认是否有掌声及实际起点，再填写 `ending`。

## 各阶段回读

### 5.7 现场声画恢复与回读

- 使用同版 `source-return-content-v4-no-visual-wait-exemption`。普通讲话只列在 `pieces`。旧版 `source-reference.json` 只作为重核的依据，按原运行目录补齐局部审查后重新生成，既有对应保存在历史目录。
- 5.7 只处理清单内、确实遗漏的现场事件。无声笑容和重要动作须使用 `["video"]`。单独画面或原声恢复须与目标窗口等长。画面和声音源边界不一致时，按事件拆分后分别核准。
- Headless 回读逐事件声画组件、来源和帧界，保留当前 A1／A2 的预期路由。即使无恢复事件，也写本版回执。A2 留在对照轴，预览及成品只映射 A1。
- 人工审阅时，复听当前时间线的恢复点两侧，确认原版讲话未重新混入。

### 5.10 音量回执

使用完成 5.7 现场原声、5.8 剪口与淡化、5.9 字幕定时的当前轴。音量操作限于 A1。已核实的掌声、笑声、念诵等现场声从讲话统计中剔除，峰值复测覆盖整轨。

- 逐段登记 A1。用 400 ms 滚动有声窗口核对句子的前、中、后和相邻讲话。使用已核定的说话人区间或字幕讲话人标签时，优先选同一说话人的前后参考。用全片有声中位数检查持续偏低和偏高，用 P20–P80 观察全片分布。证据充分的正常讲话以 4 LU 为验收上限，调音时争取缩至约 2 LU。单侧超差也列入复核。现场声检查短窗、衔接和真实峰值。
- 按已核定的讲话区间，或交接中有明确讲话人和取证说明的开口锚点，核对完整讲话轮次。经原画对照和留存的回片源帧定位当前 A1 边界。取整轮及开头、中间、结尾的 400 ms 有声窗中位数，分别对比前一轮末端和后一轮开端附近的有声内容。跳过现场声和静音。三方都有持续有声证据，且两侧证实中间同向偏差时，按偏差方向计划增益；整片不少于 3 个已核定轮次且外侧无未标注语音时，首轮和末轮以单侧相邻轮次与其他轮次中位数共同证实同向偏差后自动参与平衡。缺少确切换人边界或只有字幕讲话人标签时，核对可疑范围并带到统一渲染前审核。
- 日常讲话和片段级增益沿用原有调音流程。遇到同源连续讲话的剪口，比较两侧约 160 ms 的有声响度和现有增益，区分原声起伏与增益跳变。确认由增益放大的落差时，只在已有剪口两侧添加约 80–200 ms 关键帧过渡。短片段两端联合考虑。无头阶段应用曲线，用相同有声窗复测，并检查附近 80、160、400 ms 的响度和整轨真峰值。发现问题移到片段内部或相邻剪口时回退受影响的调整组。仍有疑问的时码留到渲染前核听。过渡以改善明显的突变为目标，保留自然重音和收声。
- 对同源连续讲话且已有增益落差的剪口，在增益较高的一侧逐帧扫描约 300 ms 范围内的 80 ms 有声窗。用剪口另一侧约 400 ms 内的有声窗及剪口边缘响度作参照，结合增益差判断近剪口的短时突响。对确认被增益放大的音节，在原片段内用关键帧短降并平滑回到原增益。以同一有声窗复测，确认突响减弱、接点与附近 160／400 ms 讲话变化合格、整轨真峰值达标。保留仍需试听的位置。
- 对字幕、剪口和现场声交界附近运行 A1 专用的第二遍弱声检测。局部提高检测副本的电平，用原位未归一化 PCM 计量。短于完整窗口的词句按其有声范围计量。结合语音证据、语境和音节判断，保留自然语气。把证据不足、只获得单侧参考、字幕延长覆盖停顿等情况留给核听。第二遍检测仅用于音量取证。
- 按确认的偏低、偏高范围计划双向增益。优先沿用现有 A1 剪口，结合有声响度、4 倍过采样峰值和边界波形分配增益。高波峰因数弱声受 −3 dBTP 峰值限制时，自动向可行峰值余量平移全片参考基准并优先衰减偏高轮次；时长 ≥ 6 秒的长讲话片段在有声主体上叠加慢速滑窗漂移补偿（平滑滤波并避让句尾）及保峰关键帧抽稀，消除单段内渐弱或中段凹陷；短于 1.5 秒的片段服从所在轮次基准，局部压峰回退只展宽受影响尖峰而不压扁整段，全程平直的增益直接写静态片段增益。检查源帧、淡化和音画链接，保留自然重音、轻声及句尾收声。整条 A1 采样峰值须 ≤ −3 dBFS，真峰值须 ≤ −3 dBTP。
- 人声平衡与收声保护完成后，以调后人声参考响度为基准，对已核准的现场原声中插独立分级调音（念诵／现场互动约 −0.5 LU，笑声约 −2.5 LU，掌声约 −3.5 LU），相邻中插成组共享保守增益以防接缝跳变，无确认语音且低于 −45 LUFS 的纯静音缓冲锁定 0 dB；整轨仍须满足 ≤ −3 dBFS / ≤ −3 dBTP 且保留原有淡化。
- 自动增益最多预演三轮。每轮重新测量，采纳降低明确超差且未引入增益跳变的方案。用调前相同帧位的有声窗口复测完整发言、前中后、短词和所有有声剪口。回读剪口和整轨峰值，记录受峰值、接点或证据限制的剩余范围。按附近讲话合并复核提示，保留各自的时码、差值和核听状态。
- 对已存在的达芬奇时间线，锁定工程和时间线，导出 A1 源帧、当前增益及淡化，并读取字幕和已核定现场声区间。复用 `measure_a1_level` 和 `balance_a1` 测量全轨并预演增益。持有 SDK 锁时通过 \`fine_native_a1.apply_native_a1\` 写入音频片段，先回读源帧、采样、淡化、链接和其他轨道，再保存。用回读的原位 PCM 重测整轨峰值和调音窗口。发现时间线改动时重新取证，写后核验失败时恢复原增益与边界。

- 需手动复核或覆盖自动增益时，在 \`volume.json\` 填同版 \`handoff_id\`、\`candidate_fingerprint\`、\`measurement_sha256\` 和 \`evidence\`。局部覆盖在 \`gain_regions\` 填 \`frames:[起帧,止帧)\` 和绝对片段增益 \`gain_db\`，整片段也可用 \`gains_db\` 按起帧填写。实际核听后填写 \`verification_method:"human_audition"\`，并按候选 ID 记录 \`local_decisions\`。调后使用 \`adjusted_measurement_sha256\`、\`adjusted_local_decisions\` 与 \`observed.adjusted_distribution_remeasured\`、\`observed.sync_verified\`、\`observed.cut_joints_auditioned\` 绑定实测和核听。渲染前发现达芬奇上的 A1 有新剪改时，以现行轴重新核对受影响的时间码和整轨峰值。

已有达芬奇时间线可在当前快照提供 `a1_speakers`，逐项记录已核定的 `frames` 和 `speaker`。写入前后沿用同一套讲话边界及有声窗口复测。

#### 5.10 自动调音防回归规则表

| 规则 | 强制保障 |
| --- | --- |
| 独白/课程无轮次弱段不被 `+6 dB` 写死封顶，且不被跨剪口邻段稀释 | `fine_a1_leveling.speech_offsets()` 无 `anchor` 路径（`+10 dB` 峰值保护上限 + 段内窗口）+ `test_anchorless_very_quiet_clip_is_not_capped_at_6db_or_diluted_by_neighbor` |
| 长片段内部漂移纠偏以全片参考线为基准，不把弱段内的正常句子压低 | `fine_a1_leveling.drift_envelope(..., target_lufs=...)` + `test_drift_envelope_with_global_target_does_not_attenuate_normal_sentences_in_quiet_clip` |
| 相邻非反应类原声响度相差 > 3 dB 时独立对齐，不被强段连坐压到 −8 dB | `fine_a1_field.plan_field_groups()` 按 `REACTION_KINDS` 与 `MAX_GROUP_DESIRED_SPREAD_DB` 拆分 + `test_adjacent_chanting_with_divergent_levels_are_not_dragged_down_together` |
| 调后仍存在持续 ≥ 1.2s 且落后参考线 > 4 LU 的人声段须显式暴露并先跑残差补齐 | `fine_a1_leveling.unresolved_quiet_speech_clips()`、`fine_headless.balance_a1()` 残差二轮与 `pre-render.json` 的 `final_a1_unresolved_quiet_clips` + `test_unresolved_quiet_speech_clips_surfaces_remaining_over_4lu_deficits` |

### 5.12 正文字幕样式

#### 字体和区域

1920×1080 的 Headless 正文字幕以本节和 `assets/rc19-subtitle-styles.json` 的 11 个原有语种样式及[新增试排说明](1229.md)为准。达芬奇采用同一条 ST1 的 R1、R2 双语分区，飞标留在 V4。RC19 原生维护版中的 V5 Text+、旧用字和旧断行规范用于查阅流程来源。目标语 R1 居中、最多两行。原有语种中原有语种中原有语种中除法语项目外，中文 R2 使用 Noto Sans SC Regular 45，居中一行，使用 1 px 外部白描边，可见字形底缘按语种核定基线定位。这些语种的两个区域共用黑色阴影，透明度 100%、偏移 X +3 / Y −3、模糊 4。逐条绑定双语正文、帧位、字体文件和字形测量。

- 法语项目采用 Arial Regular 48，水平缩放 100%。中文优先 PingFang SC Medium 45，无苹方时用 Noto Sans SC Medium 45。两区均用 1 px 纯黑描边，阴影 X +2、Y −2、模糊 3、不透明度 100%。法语按绑定字体在实际字号下的字宽排版，1920×1080 上限 1520 px，不套用 60 字符限制。优先按标点及词组平衡断行，避免介词、冠词挂尾，中文单行。保留原来的单、双行位置及飞标间距检查。
- 蒙古文 R1 使用 Arial Unicode MS Regular 48，字距采用默认值，横向比例 100%，描边 0 px。
- 缅文 R1 使用 Noto Sans Myanmar Regular 47，按统一行距试排。
- 德语、意大利语、土耳其语和乌克兰语的参考样式包含 2 px 黑描边和额外的 0.25 px 白色细轮廓。Resolve 21.2 的原生分区实测保留一个描边效果。交接记录列出未应用的细轮廓，保留核定字体及主描边，实际效果交给人工审阅。

#### 预排与导入核查

- 目标语整句符合行长、字形宽度和画面间距时保留单行。必须分两行时按自然词边界断行，第一行至少 3 个词，第二行至少有一个词。多个断点合格时，优先让第二行有两个以上的词，再尽量平衡两行宽度。标点单独出现时不计词，缅语通过词典分词确认词边界。排版仍不合格时记录条目和时间码复核。
- 除法语项目外，R1 和 R2 每一行同时受达芬奇等效像素宽度（按字体自身 `OS/2` 或 `hhea` 行高比补偿 `libass` 测宽）和原生行长限制。1920×1080 当前模板中，单行与优先两行宽度上限为 1500 px，意大利语 R1 为 1330 px；当目标语按词折成两行仍放不下优先上限时，允许在两行安全兜底上限 1700 px（左右各留 ≥110 px，仍须满足飞标间距与 60 单元上限）内落地。具体取值以样式文件的 `max_width_px`、`target_max_width_px` 和 `two_line_max_width_px` 为准。Headless 默认每行最多 60 个 UTF-16 代码单元，空格和标点计入，换行符不计。已核对达芬奇项目的每行上限时，在 `titles.json` 填 `resolve_subtitle_line_limit`，以项目上限和 60 中较小的值预排。目标语按词断行，中文保持一行。放不下时报告条目、帧段和超限原因。
- 在 R1、R2 的区级样式固定上下位置。单行目标语与双行末行对齐。以 1080p 的字形填充边缘测量，目标语两行间 12 px，末行到中文 5 px。中文底边默认 y=1040，泰米尔语 y=1016。字幕与飞标按带效果的边缘至少留 8 px。原生位置为待核验估值。
- 字幕避让同屏飞标时，只能逐条在自然词边界重新换行。沿用语种核定字宽、字号、居中位置和底行基线。禁止因飞标上移字幕、横移字幕或横向收窄全片字幕。单行有足够空隙时保留单行。每次换行后核对实际行数及两处间距，记录同版 SRT 和最紧处的时间码。两行内仍排不下时记录条目与时间码，留作渲染前待修。
- 导入时核验字体文件，模板要求的字体缺少或未加载时提示字体名和字重。逐条按当前达芬奇项目的实际每行上限复核两区。法语正式导入时如项目上限不足，自动将项目级 limitSubtitleCPL 提到本次排版最长行所需的 UTF-16 单元数，回读并记录新旧值。已有更高上限则保留。只登记审阅结果时不修改项目设置。其他语种若项目限制导致超限，把核实的值写入 `titles.json` 并重跑 5.12，再导入。

#### 剪辑页实看与复验

- 优先实看可能在画面里再次折行的字幕。把达到参考排版宽度 90% 或距有效行长上限 5 个 UTF-16 代码单元以内的行列入回执。分别从单行目标语、双行目标语、中文中选出最接近宽度及字符限制的字幕实看，同一条只检查一次。更换字体、字号或画幅后，用新排版重建检查点。
- 在达芬奇编辑页对照检查器正文与画面，核对实际行数、第一行词数、中文底缘、两区与飞标间距及同版 SRT 时序。每种语言启用模板时，实看一条单行和一条双行目标语，核对中文位置一致。其余实看覆盖首、末、最长、最宽、单行字符最多、第一行词数最少、两区间距最小和距飞标最近的字幕。出现再次折行时记录具体帧，修正断行后复看两区和飞标。将实看帧和结果写入[达芬奇审阅回执](pre-render.md#达芬奇审阅与交接)。如果画面用了替代字形，逐处对照字幕原文检查缺字和相邻字符叠压，记录字幕条目、实际观看帧和检查结果。最长字幕保留为内部抽查项，用户询问时再按指定口径报告。

## 渲染前审阅与交付

需要预览时，按[达芬奇审阅与交接](pre-render.md#达芬奇审阅与交接)导入当前时间线。把正式渲染及后续交付交给人工。

- **偏好确认硬规则**：无论是 5.5/5.6 阶段的静音/恢复/内容删除偏好，还是达芬奇导入阶段的 `shared_timeline_review_edits`（原片念诵替换并重对齐译文字幕、共享中插头尾修剪或删除、首句字幕贴齐第 0 帧），**必须同时满足文件级与单条规则级 `approved_by_human: true`（由用户明确确认）才允许自动套用**；凡未经过用户确认的偏好文件、区块或单条规则，运行时自动跳过并严格按标准规则处理（Agent 严禁私自代签 `approved_by_human: true`）。已人工确认的修改在 `fine_review_resolve.py --index` 导入其他语种到达芬奇时自动复用，同步输出对应 SRT 并通过原生回读校验（如需跳过可用 `--no-review-preferences`）。
