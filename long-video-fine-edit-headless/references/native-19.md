# 19 语种达芬奇原生字幕与飞标

本版按 1920 × 1080 画面设置，校样基准为 macOS 上的 DaVinci Resolve 21.2.0.6。原生字幕用 ST1。粤语只显示一行，保留审定稿中的中文供核对。其他语种上方显示目标语，下方显示中文。飞标使用独立透明 PNG。阿语角标仅调整词间空隙，保留 Cairo 字形和连写。俄语使用蒙古语同款字体，波兰语使用本地调整版。西语采用字幕 A 和牛津飞标 B，讲者行使用 Poppins Medium，演讲日期使用 30 号并与地点对齐。阿语正文保留原位置，未采用另附的上移试样。

## 同事电脑安装

使用本分支代码和单独提供的授权合并字体包。请在同一 Python 3.12 环境运行命令，用本机实际路径替换尖括号中的内容。需 Node.js 18 以上和带 libass 的 FFmpeg。安装到新的 skills 目录时会同时组装粗剪和精剪，已有工作请保留原环境。

~~~sh
python -m pip install -r requirements.txt
python -B tools/install.py --skill-root "<skills 目录>" --font-resources "<合并字体 ZIP>" --title-fonts "<合并字体 ZIP>"
python -B tools/native_fonts.py --kit "<合并字体 ZIP>" --out "<新的原生字体目录>"
~~~

在已获使用授权的电脑上，通过系统安装新目录中缺少的字体。已安装的同版本字体无需重复安装。同名异版先核对，避免覆盖。16 个字形来自 15 个文件，Noto Sans SC 常规与中等共用可变字体。离线排版的微软雅黑文件和达芬奇加载的集合有差别，达芬奇以原生清单为准。不要把整包字体全部装进系统。重启达芬奇前保存工作，避免打断剪辑或渲染。

## 换机核对

下面的 F 指已安装的 long-video-fine-edit-headless 目录。先运行字体检查，再核对基础飞标。8 个扩展语种在安装时各复核 24 张，须逐一查看 title_languages 为 verified 和 subtitle_languages 为 fonts-ready。基础飞标 88 张的 mismatched 应为空。

~~~sh
python "<F>/scripts/fine_review_resolve.py" --check-fonts all
python tools/verify.py --skill "<F>" --out "<新的飞标校验目录>"
~~~

检查结果应为 16 个 exact。若文件版本不同或缺失，先排除重复安装及未加载的字形。不要以同名近似字体代替。

要验证实际效果，先在达芬奇单独新建并打开名为 Native-19-QA-local 的空白测试工程，分辨率 1920 × 1080。脚本仅接受当前打开的同名空工程，设置 25 fps 和每行 100 字符，生成测试时间线、原生字幕与测试渲染任务。保留测试工程及输出供核对。

~~~sh
python "<F>/scripts/native_samples.py" --project Native-19-QA-local --out "<新的原生校验目录>"
~~~

检查 report.json 中 19 张原帧的 match。全部为 true 表示这些样例与基准 RGB 像素完全相同。若有不同，逐项比对 Resolve 版本、字体、画幅和色彩设置，查看对应 PNG。Windows 或其他版本须分别实测。原生字幕使用达芬奇的字距，西语、阿语、日语和粤语的离线字距未另写入原生轨。新课程还需核对实际文本、换行、字形覆盖与角标间距。需要逐像素保留已审定的成片外观时，交付同一份带字幕的视频。

## 中文字幕中的藏文

只检查画面上显示的中文行。中文行内的藏文字形使用 Microsoft Himalaya Regular 5.00，汉字沿用原字体。外语、飞标、粤语隐藏的中文行和原始 SRT 不变。不含藏文时无需安装该字体。

可通过安装器的 `--title-fonts` 提供含指定字体的授权资源包，或用 `LVR_HIMALAYA_FONT` 指向核定的 himalaya.ttf。缺失或版本不符时只暂停需要该字体的排版。不要用 Himalaya-SN 替代。

导入达芬奇审阅时，含藏文的中文行整行按原时段显示在 V5 透明图上，同一时段不再重复铺中文原生字幕。普通中文和目标语仍使用原生字幕。若要改字，请修改源字幕后重跑排版和导入。请抽查首尾帧、藏文字形与上下行是否重叠，保留工程引用的透明图。
