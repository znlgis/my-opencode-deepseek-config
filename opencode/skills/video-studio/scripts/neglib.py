# -*- coding: utf-8 -*-
"""neglib.py — 跨片近似重复检测 + 负例库（反例清单 -> R1 评审检查项）。

为什么需要它
------------
仓库里已经有两套「别重复」的机制，但它们都停在**离散维度**上：

  * propose.py 的片间去重台账（默认 ~/.config/opencode/video-studio/design-ledger.json，最多 500 条）
    用 designkit.design_distance 数「变了几个维度」，门槛 LEDGER_MIN_GAP = 2；
  * designkit.design_fingerprint 只认 sha1 全等——差一个颜色就是两个指纹。

两者之间有一大片空洞：**换了母题、换了配色，但版式骨架 / 字幕样式 / 字体 / HUD
几乎照搬**的片子，距离足够「通过」，指纹又不同（不判重），于是照样交付。实测过的
情况是连续三条片：母题和颜色都不同，但都是「左上标题 + 居中大图 + 底部字幕 + 同一
套 layout_cycle」，联系表摆在一起像同一部片换了皮肤。

本脚本补这一层：把「设计骨架」（配色 / 母题 / 转场 / 版式轮换 / 字幕样式 / 字体 /
HUD / 动效 / 重心 / 画幅）摊成文本，按 n-gram 集合算 Jaccard 相似度，**相似 >= 阈值
且同类**即判近似重复。它**不看** id / label / pitch 这类文案字段——恰恰因为「改名换
宣传语」最容易被当成新设计，而观众看到的根本不是那几行字。

第二个功能是负例库：独立终检（references/final-review.md 的 R1 组）最容易退化成
「整体感觉不错」。NEGATIVE_CASES 把 24 类真实反例写成「反面模式 + 为什么算缺陷 +
证据在哪」，review_checks() 再把它们翻成 R1 可执行的检查项（id + 中文问题 + 证据
要求）。评审者拿不到证据就写「无法验证」，不许凭印象写通过。

硬性语义：没有 skip 档
----------------------
「没比过」绝不能算「不重复」。所以：

  * JSON 坏了 / 参数不成对 / 设计里没有任何骨架字段 -> 退出码 2（输入非法）；
  * 台账里出现非对象行 -> 退出码 2（宁可让人修台账，也不静默跳过一行）；
  * 只有真的比过、且低于阈值，才是 0。

同理 review_checks 的每一项都必须写「证据在哪」：给不出证据的检查项不能当成通过。

用法
----
    python neglib.py --a work/design-a.json --b work/design-b.json
    python neglib.py --history ~/.config/opencode/video-studio/design-ledger.json --new work/design.json
    python neglib.py --negative              # 打印反例清单（R1 评审可直接用）
    python neglib.py --negative --json       # 机读
    python neglib.py --selftest              # 内置回归（纯标准库、不联网、<3 秒）

设计骨架怎么取
--------------
只取「决定长相」的字段（SKELETON_KEYS），任意嵌套层级都认；命中一个键就把它的整棵
子树摊平，不再往下钻（避免 palette 里的 bg 又被当成独立维度重复计数）。刻意**不取**
audio / structure / pacing：声音会被换配音换掉，段落数由实测语音决定，它们不是「观众
看到的形状」；判「跨片近似」要的是画面语言一致，而不是配音一致。

退出码
------
    0  不重复（或 --negative / --selftest 正常结束）
    1  近似重复
    2  输入非法（坏 JSON、参数不成对、没有可比骨架字段、台账里有非对象行……）

约束：只依赖标准库；Python 3.9 可运行；stdio 走 stdio_setup 的唯一实现（不在本文件
里抄第二份 reconfigure）。
"""
from __future__ import annotations

import argparse
import json
import sys

# 近似重复的默认阈值：0.9 是实测出来的——同一份设计换存盘键序落在 1.0；改一个字段
# 落在 0.93~0.97；而「配色全换、其余不动」落在 0.2 上下。0.9 刚好卡在「同一套长相」。
DEFAULT_THRESHOLD = 0.9
# 中文按字、英文按词的 n-gram 阶数。2 已经足够区分换皮肤；再高会把细微差别放大成
# 完全不同（3-gram 下改一个配色值几乎不共享任何 gram）。
NGRAM_N = 2
# 命中的共享片段最多回显几条：给评审指路够用，不把 stdout 刷成词表。
SHARED_LIMIT = 8

# 反例的 24 个主题。NEGATIVE_CASES 必须逐类覆盖（selftest 断言）。
# 加主题时两处一起改——只有一处生效等于这条约束不存在。
CATEGORIES = (
    "intent-drift",
    "dialogue-rewrite",
    "thin-story",
    "overloaded-video",
    "speaker-crosswire",
    "identity-drift",
    "prop-vanish",
    "action-conflict",
    "camera-conflict",
    "overacting",
    "music-masks-dialogue",
    "duplicate-prompt",
    "quality-adjective-stack",
    "bad-timeline",
    "spatial-jump",
    "local-edit-damage",
    "fixed-template",
    "example-copy",
    "subtitle-wall",
    "stat-without-context",
    "endless-hold",
    "unrelated-montage",
    "cta-missing",
    "pace-flat",
)

# 设计骨架字段（归一化后：小写、连字符换下划线）。这些键一旦出现，整棵子树摊成文本。
SKELETON_KEYS = (
    "palette", "palettes", "color", "colors", "scheme",
    "motif", "motifs",
    "transition", "transitions",
    "layout", "layouts", "layout_cycle",
    "subtitle", "subtitles",
    "typography", "family", "font",
    "hud", "motion", "bias", "size", "fps",
)

# 类别字段：台账行 / 设计对象上可能写 type / kind / category，任一即可。
TYPE_KEYS = ("type", "kind", "category")

# 汉字与假名/谚文的码点区间。不引第三方，也不写 \u 转义（转义在维护时最容易被
# 编辑器吃掉一位，改成码点比较后一眼能核对）。
_CJK_RANGES = (
    (0x3400, 0x4DBF),      # CJK 扩展 A
    (0x4E00, 0x9FFF),      # CJK 基本区
    (0xF900, 0xFAFF),      # CJK 兼容表意
    (0x3040, 0x30FF),      # 平假名 / 片假名
    (0xAC00, 0xD7AF),      # 谚文
)
_WORD_EXTRA = "_'"

# 负例库：每条五元组 (id, title, bad_pattern, why, check_hint)。
#   id           <类别> 或 <类别>-2（第二例；前缀就是 CATEGORIES 里的 slug）
#   title        给人看的中文短标题
#   bad_pattern  成片里「长什么样」才算踩中（评审者对着帧/时间线能指认）
#   why          为什么这算缺陷（不是风格偏好）
#   check_hint   证据要求：去哪份文件/哪个字段/哪一帧核实；找不到就写「无法验证」
NEGATIVE_CASES = (
    (
        "intent-drift",
        "立意漂移",
        "成片从头到尾讲的是「技术很先进」，而 brief / design.pitch 写的是「帮老人看懂体检报告」："
        "画面精致，但观众看完说不出你要他记住的那一句。",
        "立意是唯一判准：跑题的精美片子比粗糙的切题片子更糟，它浪费了观众全部的注意力。",
        "拿 design.json 的 pitch 与 film.json 的 lines[0] / lines[-1] 逐句对照，再看联系表：能否指出"
        "哪一屏在讲 pitch 里的那句话。指不出即阻断。",
    ),
    (
        "dialogue-rewrite",
        "台词被改写",
        "剧本写「先查血常规」，成片旁白读成「先做血常规」，甚至整句被重写成另一个意思。",
        "台词是唯一承诺：改了词就等于改了信息，字幕、口型、事实核对全部跟着失效。",
        "把 work/qa/asr.json 的回读文本与 script 的 lines[].text 逐条 diff；没有 ASR 就退回 cues 与"
        "字幕条比对，并标「无法验证」，不许当成通过。",
    ),
    (
        "thin-story",
        "故事单薄",
        "全片只有一句口号反复变着说：第 2、3、4 屏都是「我们很专业」，没有事件、没有转折、没有具体的人。",
        "没故事就没有代入；观众记不住形容词，只记得住发生了什么。",
        "读 film.json 的 lines，逐句问「这句讲了一个变化吗」；把三句压成一句仍然成立，就是单薄。",
    ),
    (
        "overloaded-video",
        "信息过载",
        "一屏同时塞标题、三个数字、两个箭头、一行字幕和一个小图表，观众来不及读完就切走。",
        "一屏只承载一个信息点；超载等于每个点都没被读到。",
        "看 frames/ 里该屏的 settle 帧，数同时可读的信息块（超过 2 块就要问），再按 timeline 该段 dur "
        "算字/秒，对照 sublint.py 的上限。",
    ),
    (
        "speaker-crosswire",
        "说话人串线",
        "对话段里 A 说话时字幕标成 B，或两个人的话用了同一把声线、同一个颜色，观众分不清谁在说。",
        "谁在说话是叙事的最低分辨率；串线会让整段对话变成噪声。",
        "读 film.json 对话段的 speaker 字段与 audio.voice.map 的映射，再核对该段 cues；缺 speaker 字段"
        "直接记 fail（缺证据不等于没问题）。",
    ),
    (
        "identity-drift",
        "形象漂移",
        "同一角色第 1 屏是短发灰外套，第 4 屏变成长发深色西服；同一个产品前后是两个外观。",
        "身份一致性是观众判断「这是同一件事」的锚点，变了就变成两个故事。",
        "把联系表里出现该角色的帧并排看；素材线再查素材清单的 clip 来源是否同一段（同一 clip 才能"
        "自查）。",
    ),
    (
        "prop-vanish",
        "道具消失",
        "第 3 屏重点介绍的那台仪器，到第 5 屏该用它收尾时不见了，画面换成空桌。",
        "道具是被承诺过的叙事线索，消失等于把前文的铺垫作废。",
        "从 frames/ 与 lines[] 列出每屏出现的道具，再检查被点名的道具在后续屏是否至少再出现一次。",
    ),
    (
        "action-conflict",
        "动作冲突",
        "同一帧里人物左手在倒水、右手也在倒水；或画面里门已经关着，旁白却说「推门进来」。",
        "动作互相矛盾会瞬间把观众踢出戏，而且动起来时最刺眼。",
        "逐屏看 enter / settle 两帧，用 action 字段与画面动作核对；有视频轨就再抽中间帧补验。",
    ),
    (
        "camera-conflict",
        "镜头冲突",
        "一个镜头的运动里同时推进和拉远；或上一秒仰拍下一秒俯拍且没有过渡，观众会晕。",
        "镜头语言是语法；自相矛盾的运镜读起来像错误，不像风格。",
        "看 scene 的 camera / motion 配置与相邻两屏的构图轴线是否翻转，再对照 storyboard 的 layout 变化。",
    ),
    (
        "overacting",
        "表演过火",
        "每个形容词都配爆炸 / 闪光 / 放大抖动，字幕全是感叹号，音乐每 2 秒一次重音。",
        "一直最大声等于没有重点；观众 20 秒后就麻木了。",
        "数全片高亮 / 特效 / 感叹号的出现频次，对照 aesthetic-rules 的强度上限；单屏超过 3 处记建议项，"
        "超过 6 处记阻断。",
    ),
    (
        "music-masks-dialogue",
        "配乐盖人声",
        "旁白说到关键句时配乐正好进副歌，人声被压掉一半，观众要回看字幕才知道说了什么。",
        "声音里人声永远第一；听不清的句子等于没写。",
        "读 out/QC-REPORT.md 的分段响度与 work/audio.wav 的 ducking 实测值；没有实测就写「无法验证」，"
        "不许凭印象通过。",
    ),
    (
        "duplicate-prompt",
        "画面重复",
        "第 2、5、7 屏几乎是同一张图（同构图、同母题、同文字块位置），只有文字不同。",
        "观众会把重复画面读成「卡了」或「素材不够」，这是最廉价的可信度损失。",
        "把 frames/ 的 settle 帧按屏号排成联系表，圈出可互换的帧；再用 neglib.py --a/--b 量化相似度。",
    ),
    (
        "quality-adjective-stack",
        "形容词堆砌",
        "文案是「极致专业的、颠覆性的、一站式的解决方案」：三个形容词连用，没有一个是可验证的。",
        "形容词不提供信息；堆得越多，观众越怀疑。",
        "把 lines[] 里的形容词 / 副词圈出来，逐个数每个词背后有没有具体事实；连续 2 个以上质量形容词"
        "即记建议项。",
    ),
    (
        "bad-timeline",
        "时间线错乱",
        "旁白先讲结果再讲起因；第 3 屏的时间戳早于第 2 屏；字幕比语音早半秒结束。",
        "时间线是叙事骨架，错位会让因果读反。",
        "核对 film.json 的 lines 顺序与 work/timeline.json 的 start / end 单调性，再看 cues 是否越出段边界。",
    ),
    (
        "spatial-jump",
        "空间跳跃",
        "同一场景里人物从左走到右后又出现在左边；或同一张桌子在不同屏里换了朝向。",
        "空间关系一旦自相矛盾，观众要重新建立场景，注意力就被打断。",
        "看相邻两屏的构图轴线与主体位置（frames/），对照 storyboard 的 layout 是否给出同一空间依据。",
    ),
    (
        "local-edit-damage",
        "局部修改破坏整体",
        "只改了第 3 屏的一句话，却让该屏字号 / 换行 / 时长跟着变，前后两屏的节奏断了一拍。",
        "局部改动的代价常在别处兑现；只盯着改过的那一帧永远发现不了。",
        "对比改动前后的 storyboard.json 与 timeline.json 全表（不只改动段），再重出联系表通看一遍。",
    ),
    (
        "fixed-template",
        "固定模板",
        "全片 8 屏同一骨架：标题左上、正文居中、字幕底部，连转场都一样，换个片名就能套到任何品牌。",
        "模板化意味着这一版和任何一版都没有区别，提案层的意义归零。",
        "统计各屏 layout / 母题 / 转场的分布，80% 以上屏用同一套即判模板化（layout_cycle 至少 2 种才算"
        "轮换）。",
    ),
    (
        "example-copy",
        "照抄示例",
        "成片的配色、版式、文案节奏与仓库示例或上一部片几乎一致，看不出是为这个 brief 重新设计的。",
        "照抄示例等于没做设计，而且会和历史片子撞脸。",
        "用 neglib.py --history <设计台账> --new work/design.json 比对；命中近似重复即阻断，并给出 worst.id。",
    ),
    (
        "subtitle-wall",
        "字幕墙",
        "一屏底部三段字幕叠在一起；或每屏都是 40 字长句，观众的视线永远在底部跑。",
        "字幕是辅助不是正文；读字幕时观众看不到画面。",
        "读 work/subtitles/ 下 SRT 的每屏条数与单条字数，对照 sublint.py 的上限，超限逐条列出屏号。",
    ),
    (
        "stat-without-context",
        "数字无上下文",
        "大字上屏「87.3%」，既没说是什么的 87.3%，也没说和谁比，更没有出处。",
        "没有对照的数字不是信息，是噪音；无法核对就等于不可信。",
        "对每个上屏数字在 FACTS.md 找出处与对照基准；找不到出处的数字一律阻断。",
    ),
    (
        "endless-hold",
        "无限停留",
        "某一屏停 6 秒以上，画面几乎不动、没有新信息，观众以为播放卡住了。",
        "停留时间必须由可读性决定，不能由音乐小节决定。",
        "读 timeline.json 每段 dur / hold，超过 6 秒的段逐条列出，并对照该段旁白的实测时长解释原因。",
    ),
    (
        "unrelated-montage",
        "无关蒙太奇",
        "为了「有画面感」插一段空镜 / 城市延时 / 人群慢动作，和这一句旁白没有任何关系。",
        "无关画面是填充物；观众会记住画面而忘记信息，留错记忆比没记忆更糟。",
        "逐屏问「这屏画面删掉，这句内容还成立吗」；成立却仍留着的屏记为填充。",
    ),
    (
        "cta-missing",
        "缺少行动号召",
        "结尾停在 logo 和一句「感谢观看」，没说让观众下一步做什么（扫码 / 搜索 / 预约 / 评论）。",
        "没有结尾动作的片子，传播链断在最后一秒。",
        "看最后 1~2 屏的 lines[] 与画面：必须出现一个明确动作（动词 + 去处）；没有就在 R1 记阻断。",
    ),
    (
        "pace-flat",
        "节奏平",
        "全片每屏都是 3.0 秒、同样转场、同样强度，从第 1 秒到最后一秒一个调。",
        "节奏是注意力的呼吸；没有起伏的片子在中段就开始掉人。",
        "把 timeline.json 的段长序列与强度标注画成一条线，检查有没有至少一次加速与一次落定。",
    ),
    (
        "subtitle-wall-2",
        "同一句两处重复上屏",
        "中部大字与底部字幕是同一句话（两条字幕来源共用一个字段），观众在半秒里被同一句读两遍。",
        "重复不是强调，是字段串台；它同时暴露渲染器和文案两层问题。",
        "逐屏把大字文本与 subtitle 文本 normalize（去空格标点）后比对，相等的屏号逐条列出。",
    ),
    (
        "bad-timeline-2",
        "实测时长与设计假设不一致",
        "设计期按 2.5 秒写的段，实测语音只有 1.6 秒，字幕压在段末被下一屏第一帧截断。",
        "时长必须来自实测 TTS；设计期假设只是草稿，落地就会撞到段边界。",
        "比对 design 的 structure 目标时长与 work/timeline.json 的实测 dur，再看该段最后一条字幕的 end "
        "是否小于等于段 end。",
    ),
)


def _is_cjk(ch):
    """单个字符是不是汉字/假名/谚文（够用即可，不做 Unicode 全表）。"""
    code = ord(ch)
    for lo, hi in _CJK_RANGES:
        if lo <= code <= hi:
            return True
    return False


def _segmentize(text):
    """把文本切成类型交替的段：[(kind, toks)]，kind 为 "cjk" 或 "word"。

    为什么要分段而不是直接 regex 切词：中文要按**字**取 gram、英文要按**词**取 gram，
    而且这两种序列不能互相串（"AI视频" 不该产出 "i视" 这种跨类 gram）。规则：

      * 连续汉字是一个段，段内按单字出 gram；
      * 连续英文/数字 token 是一个段（空格不切断，因为英文 2-gram 正需要相邻词），
        段内按词出 gram；
      * 标点 / 符号 / 换行是硬分隔，切断序列（中文标点不该让两句话共享 gram）；
      * 空白对同类序列透明（"视 频" 仍是一个中文段，排版空格不该影响判重）。
    """
    segs = []
    kind = ""
    toks = []
    word = []
    sep = True

    def flush_word():
        if word:
            toks.append("".join(word))
            word.clear()

    def close():
        nonlocal kind, toks
        flush_word()
        if toks:
            segs.append((kind, toks))
        kind = ""
        toks = []

    for ch in text:
        if _is_cjk(ch):
            if kind == "word":
                close()
            if sep:
                close()
                sep = False
            kind = "cjk"
            toks.append(ch)
        elif ch.isalnum() or ch in _WORD_EXTRA:
            if kind == "cjk":
                close()
            if sep:
                close()
                sep = False
            kind = "word"
            word.append(ch)
        elif ch.isspace():
            # 空白不切断同类型序列；但正在累积的词要收尾，否则 "quick brown"
            # 会粘成一个词 "quickbrown"。
            if kind == "word":
                flush_word()
        else:
            close()
            sep = True
    close()
    return segs


def ngrams(text, n=NGRAM_N):
    """中文按字、英文按词取 n-gram，返回集合。

    为什么不用字符级一刀切：英文按字符切，"the"/"then" 会共享大量 gram，
    两个完全不同的英文文案会被算成很像；中文反过来，按词切需要分词器（引第三方，
    本仓库禁止）。按字切中文既能兜住同义改写，又不需要词典。
    """
    n = int(n)
    if n < 1:
        raise ValueError("n 必须 >= 1，收到 %r" % (n,))
    s = "" if text is None else str(text)
    out = set()
    for kind, toks in _segmentize(s):
        if len(toks) < n:
            continue
        for i in range(len(toks) - n + 1):
            window = toks[i:i + n]
            if kind == "cjk":
                out.add("".join(window))
            else:
                out.add(" ".join(w.lower() for w in window))
    return out


def jaccard(a, b):
    """两个 gram 集合的 Jaccard 相似度（0..1）。

    两边都空时返回 0.0，不是 1.0：**没有可比内容不等于内容相同**。真正的
    "比不了"在 compare_designs / CLI 里是退出码 2，不会走到这里。
    """
    sa = set(a or ())
    sb = set(b or ())
    union = sa | sb
    if not union:
        return 0.0
    return len(sa & sb) / float(len(union))


def _grams_of(value):
    """把 str 转成 n-gram；已经是集合/可迭代的 gram 直接归一成 set[str]。"""
    if isinstance(value, str):
        return ngrams(value, NGRAM_N)
    if value is None:
        return set()
    try:
        return set(str(g) for g in value)
    except TypeError:
        raise TypeError("需要 str 或可迭代的 n-gram 集合，收到 %r"
                        % (type(value).__name__,)) from None


def near_duplicate(a, b, threshold=DEFAULT_THRESHOLD):
    """两份文本（或两组 gram）是否近似重复 -> {dup, score, shared}。

    shared 是排序后的共享 gram 前 SHARED_LIMIT 条：评审靠它指认「到底哪一段几乎
    一样」，只给一个分数没法复核。
    """
    th = float(threshold)
    if not 0.0 <= th <= 1.0:
        raise ValueError("threshold 必须在 [0, 1]，收到 %r" % (threshold,))
    sa = _grams_of(a)
    sb = _grams_of(b)
    score = round(jaccard(sa, sb), 4)
    # 按量化后的分数比阈值：边界值（正好 0.9）归「重复」——近似重复是可解释的保守
    # 告警，宁可让人看一眼，也不要因为第 5 位小数把「同一套长相」放过去。
    return {"dup": score >= th, "score": score, "shared": sorted(sa & sb)[:SHARED_LIMIT]}


def _num_text(value):
    """数字 -> 文本。整数值不带 .0（7 与 7.0 是同一个设计，不该产出两种文本）。"""
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return ("%.4f" % number).rstrip("0").rstrip(".")


def _clean_text(text):
    """字符串值 -> 词序列文本：只留汉字/字母/数字/_/'，其余一律当分隔符。

    为什么要把 "left-stack" 拆成 "left stack"：连字符在分词里是硬分隔，留着会让
    每个枚举值退化成「没有 2-gram 的孤立词」，版式变化就检测不到了；换成空格后
    相邻词仍然成对（"layout left"、"left stack"），差异会照实反映在相似度上。
    """
    out = []
    for ch in str(text):
        if _is_cjk(ch) or ch.isalnum() or ch in _WORD_EXTRA:
            out.append(ch)
        else:
            out.append(" ")
    return " ".join("".join(out).split())


def _render_value(value):
    """把骨架字段的值摊成文本；dict 按键排序，保证同一设计换键序后文本一致。"""
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _num_text(value)
    if isinstance(value, str):
        return _clean_text(value)
    if isinstance(value, (list, tuple)):
        parts = [_render_value(item) for item in value]
        return " ".join(part for part in parts if part)
    if isinstance(value, dict):
        parts = []
        for key in sorted(value, key=lambda item: str(item)):
            rendered = _render_value(value[key])
            parts.append("%s %s" % (_clean_text(key), rendered) if rendered else _clean_text(key))
        return " ".join(part for part in parts if part)
    return _clean_text(value)


def _collect_skeleton(node, atoms, depth=0):
    """递归收集骨架字段。命中 SKELETON_KEYS 就整棵子树摊平，不再往下钻。"""
    if depth > 8:
        # 正常 design.json 深度 < 6；这里只是护栏，避免病态输入把递归打穿。
        return
    if isinstance(node, dict):
        for key in node:
            value = node[key]
            norm = str(key).strip().lower().replace("-", "_")
            if norm in SKELETON_KEYS:
                atoms.append((norm, _render_value(value)))
            else:
                _collect_skeleton(value, atoms, depth + 1)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _collect_skeleton(item, atoms, depth + 1)


def skeleton_text(design):
    """设计 dict -> 可比的骨架文本（字段有序、键序无关、忽略文案字段）。

    排序是为了确定性：同一份设计用不同键序存盘（propose 候选 / design.json /
    台账里的一份）必须产出同一份文本，否则「同一设计」会被算成两个。
    """
    if not isinstance(design, dict):
        raise TypeError("design 必须是 dict，收到 %r" % (type(design).__name__,))
    atoms = []
    _collect_skeleton(design, atoms)
    atoms.sort()
    parts = []
    for key, rendered in atoms:
        parts.append("%s %s" % (key, rendered) if rendered else key)
    return " ".join(parts)


def design_type(design):
    """取设计的类别（type / kind / category，取到第一个非空值就返回，缺省空串）。"""
    if not isinstance(design, dict):
        return ""
    for key in TYPE_KEYS:
        if key not in design:
            continue
        value = design.get(key)
        if value is None:
            continue
        text = (value if isinstance(value, str) else str(value)).strip().lower()
        if text:
            return text
    return ""


def _require_skeleton(design, where):
    """取骨架文本；空骨架直接报错（「比不了」绝不退化成「不重复」）。"""
    text = skeleton_text(design)
    if not text:
        raise ValueError("%s 里没有任何可比的设计骨架字段（%s 等）"
                         % (where, "/".join(SKELETON_KEYS[:8])))
    return text


def compare_designs(a, b, threshold=DEFAULT_THRESHOLD):
    """两份设计是否近似重复（含同类别门槛）-> near_duplicate 结果 + 类型字段。

    「同 type」的语义：两边都**没有**声明类别时按同类处理（未知类别不能证明不同，
    漏报比误报贵）；一边声明另一边没声明也参与比对（台账可能只有旧行没有 type）；
    只有两边都声明且不同才跳过——那才是「这两份设计根本不是一类东西」。
    """
    ta = design_type(a)
    tb = design_type(b)
    result = near_duplicate(_require_skeleton(a, "设计 a"), _require_skeleton(b, "设计 b"),
                            threshold)
    result["type_a"] = ta
    result["type_b"] = tb
    if ta and tb and ta != tb:
        result["dup"] = False
    return result


def _history_row(item, index):
    """台账一行 -> (id, 设计 payload)。

    propose.py 的台账行形如 {"fingerprint", "label", "at", "work", "design": {...}}；
    也允许直接放一份裸 design。两条路都归一到这里，否则 --history 只能读一种格式。
    """
    if not isinstance(item, dict):
        raise TypeError("台账第 %d 条不是对象（收到 %r）" % (index, type(item).__name__))
    payload = item.get("design")
    if not isinstance(payload, dict):
        payload = item
    rid = (item.get("id") or item.get("design_id") or payload.get("id")
           or item.get("fingerprint") or "history[%d]" % index)
    return str(rid), payload


def check_against_history(design_like, history, threshold=DEFAULT_THRESHOLD):
    """新设计 vs 设计台账：任一条同类别且 Jaccard >= 阈值 -> 近似重复。

    返回 {"dup": bool, "worst": {"id", "score"} | None, "compared": int, "threshold"}。
    worst 只在**同类**条目里选；compared 是实际参与比对的行数——它是「查过没有」的
    证据，0 行时 dup 一定是 False，评审/门禁要能看出这是「没撞」而不是「没查」。
    """
    if not isinstance(history, (list, tuple)):
        raise TypeError("history 必须是 list[dict]，收到 %r" % (type(history).__name__,))
    th = float(threshold)
    if not 0.0 <= th <= 1.0:
        raise ValueError("threshold 必须在 [0, 1]，收到 %r" % (threshold,))
    new_grams = ngrams(_require_skeleton(design_like, "--new 的设计"))
    new_type = design_type(design_like)
    worst = None
    compared = 0
    for index, item in enumerate(history):
        rid, payload = _history_row(item, index)
        old_type = design_type(payload) or design_type(item)
        if new_type and old_type and new_type != old_type:
            continue
        old_text = _require_skeleton(payload, "台账条目 %s" % rid)
        compared += 1
        score = round(jaccard(new_grams, ngrams(old_text)), 4)
        if worst is None or score > worst["score"]:
            worst = {"id": rid, "score": score}
    dup = bool(worst is not None and worst["score"] >= th)
    return {"dup": dup, "worst": worst, "compared": compared, "threshold": th}


def review_checks():
    """负例库 -> R1 评审检查项（id + 中文问题 + 证据要求 + 为什么算缺陷）。

    R1 的判据是「拿证据说话」，所以每项都带 evidence：评审者找不到证据就写
    「无法验证」，而不是把这句当通过。
    """
    checks = []
    for case_id, title, bad_pattern, why, check_hint in NEGATIVE_CASES:
        checks.append({
            "id": "NEG-" + case_id,
            "title": title,
            "question": "%s：成片里是否出现「%s」？" % (title, bad_pattern),
            "evidence": check_hint,
            "why": why,
        })
    return checks


# ============================================================================
# 命令行
# ============================================================================


def _setup_stdio():
    """输出被重定向时切 UTF-8；实现在 stdio_setup.py（全仓唯一实现，不抄第二份）。"""
    from stdio_setup import setup_stdio
    setup_stdio()


def load_json(path):
    """读 JSON；读不到或解析失败一律转成 ValueError（CLI 据此退 2）。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return json.load(fh)
    except OSError as exc:
        raise ValueError("读不了 %s：%s" % (path, exc)) from None
    except ValueError as exc:
        raise ValueError("%s 不是合法 JSON：%s" % (path, exc)) from None


def load_design(path):
    """读一份设计；顶层必须是对象（数组/标量当成输入非法，不猜它想表达什么）。"""
    data = load_json(path)
    if not isinstance(data, dict):
        raise ValueError("%s 必须是一份设计对象（JSON object），收到 %s"
                         % (path, type(data).__name__))
    return data


def load_history(path):
    """读设计台账：裸数组，或 {"designs": [...]} 这类带已知键的对象。

    不支持「猜」：对象里找不到已知键就报错——静默按空台账处理等于把去重关掉，
    而调用方会以为查过了。
    """
    data = load_json(path)
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        rows = None
        for key in ("designs", "rows", "history", "entries", "items"):
            candidate = data.get(key)
            if isinstance(candidate, list):
                rows = candidate
                break
        if rows is None:
            raise ValueError("%s 是对象，但没有 designs/rows/history/entries/items 列表"
                             % (path,))
    else:
        raise ValueError("%s 必须是台账数组或对象，收到 %s" % (path, type(data).__name__))
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError("%s 第 %d 条不是对象（台账里混进非对象行，先修台账）"
                             % (path, index))
    return rows


def _emit_json(payload):
    """机读输出：stdout 只有这一个 JSON（与仓库其他脚本的 --json 同口径）。"""
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=1) + "\n")


def _print_negative(as_json=False):
    """打印反例清单（人读三位一体：反面模式 / 为什么 / 证据要求）。"""
    checks = review_checks()
    if as_json:
        _emit_json({"count": len(checks), "checks": checks})
        return 0
    print("[neglib] 负例库：%d 条，覆盖 %d 类" % (len(NEGATIVE_CASES), len(CATEGORIES)))
    for case_id, title, bad_pattern, why, check_hint in NEGATIVE_CASES:
        print("  - %s %s" % (case_id, title))
        print("      反面模式：%s" % bad_pattern)
        print("      为什么：%s" % why)
        print("      证据要求：%s" % check_hint)
    print("[neglib] R1 评审用：python neglib.py --negative --json 拿机读版")
    return 0


def _cli_compare(path_a, path_b, threshold, as_json):
    """--a/--b：两份设计互比。退出码 0 不重复 / 1 近似重复 / 2 输入非法。"""
    try:
        design_a = load_design(path_a)
        design_b = load_design(path_b)
        result = compare_designs(design_a, design_b, threshold)
    except (OSError, ValueError, TypeError) as exc:
        print("[neglib] %s" % (exc,), file=sys.stderr)
        return 2
    if as_json:
        _emit_json(result)
    else:
        print("[neglib] %s <-> %s" % (path_a, path_b))
        print("  近似重复：%s   相似度 %.4f（阈值 %.2f）"
              % ("是" if result["dup"] else "否", result["score"], threshold))
        if result["shared"]:
            print("  共享片段：%s" % "、".join(result["shared"]))
        if result["type_a"] or result["type_b"]:
            print("  类别：%s vs %s（两边都声明且不同时不判重）"
                  % (result["type_a"] or "未声明", result["type_b"] or "未声明"))
    return 1 if result["dup"] else 0


def _cli_history(history_path, new_path, threshold, as_json):
    """--history/--new：新设计 vs 台账。退出码 0 不重复 / 1 近似重复 / 2 输入非法。"""
    try:
        rows = load_history(history_path)
        design = load_design(new_path)
        result = check_against_history(design, rows, threshold)
    except (OSError, ValueError, TypeError) as exc:
        print("[neglib] %s" % (exc,), file=sys.stderr)
        return 2
    if as_json:
        _emit_json(result)
    else:
        worst = result["worst"]
        print("[neglib] %s vs 台账 %s（%d 条，比对了 %d 条）"
              % (new_path, history_path, len(rows), result["compared"]))
        print("  近似重复：%s   阈值 %.2f" % ("是" if result["dup"] else "否", threshold))
        if worst is None:
            print("  最像的一条：（没有同类条目可比）")
        else:
            print("  最像的一条：%s   相似度 %.4f" % (worst["id"], worst["score"]))
        if result["compared"] == 0 and not result["dup"]:
            print("  注意：本次一条同类都没比上——这是「没撞」，不是「查过没问题」。")
    return 1 if result["dup"] else 0


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        prog="neglib.py",
        description="跨片近似重复检测（设计骨架 n-gram + Jaccard）+ 负例库（反例 -> R1 检查项）",
        epilog="退出码：0 不重复 / 1 近似重复 / 2 输入非法（含「比不了」：空骨架、坏 JSON、参数不成对）",
    )
    ap.add_argument("--a", default="", help="第一份设计 JSON（与 --b 互比）")
    ap.add_argument("--b", default="", help="第二份设计 JSON（与 --a 互比）")
    ap.add_argument("--history", default="",
                    help="设计台账 JSON：裸数组或 {designs:[...]}（propose.py 的台账格式）")
    ap.add_argument("--new", default="", help="要拿去和台账比的新设计 JSON")
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                    help="Jaccard 判重阈值（0..1，默认 %.2f）" % DEFAULT_THRESHOLD)
    ap.add_argument("--negative", action="store_true", help="打印反例清单（R1 评审用）")
    ap.add_argument("--json", action="store_true", help="机读输出（stdout 只有 JSON）")
    ap.add_argument("--selftest", action="store_true", help="跑内置用例")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest()
    if not 0.0 <= float(args.threshold) <= 1.0:
        print("[neglib] --threshold 必须在 [0, 1]，收到 %r" % (args.threshold,),
              file=sys.stderr)
        return 2
    if args.negative:
        return _print_negative(as_json=args.json)

    want_ab = bool(args.a) or bool(args.b)
    want_history = bool(args.history) or bool(args.new)
    if want_ab and want_history:
        print("[neglib] --a/--b 与 --history/--new 不能同时用（一次只回答一个问题）",
              file=sys.stderr)
        return 2
    if want_ab:
        if not (args.a and args.b):
            print("[neglib] --a 与 --b 必须成对出现（只给一边等于没比）", file=sys.stderr)
            return 2
        return _cli_compare(args.a, args.b, args.threshold, args.json)
    if want_history:
        if not (args.history and args.new):
            print("[neglib] --history 与 --new 必须成对出现（只给一边等于没比）",
                  file=sys.stderr)
            return 2
        return _cli_history(args.history, args.new, args.threshold, args.json)
    ap.error("没有动作：给 --a/--b、--history/--new、--negative 或 --selftest 之一")
    return 2


# ============================================================================
# 内置回归
# ============================================================================


def _selftest():
    """内置回归：26 条，纯标准库、不联网、<3 秒。"""
    import contextlib
    import io
    import os
    import tempfile

    total = [0, 0]

    def check(name, ok, detail=""):
        total[0] += 1
        if not ok:
            total[1] += 1
        print("  %s %s%s" % ("PASS" if ok else "FAIL", name,
                             ("  -> " + str(detail)) if detail else ""))

    def clone(obj):
        return json.loads(json.dumps(obj))

    def base_design():
        return {
            "schema": 1,
            "id": "design-a",
            "label": "科技深蓝·四角括线",
            "pitch": "帮老人看懂体检报告",
            "visual": {
                "palette": {
                    "bg": [7, 14, 26], "bg2": [17, 33, 54], "surface": [26, 42, 64],
                    "ink": [230, 216, 207], "muted": [178, 157, 143], "dim": [153, 135, 122],
                    "accent": [230, 106, 23], "accent2": [92, 230, 216],
                    "good": [71, 178, 98], "bad": [178, 97, 89], "rule": [255, 255, 255],
                },
                "family": "sans",
                "typography": {"tracking": 0.0, "line_gap": 1.3, "number": "dim",
                               "ratio": 1.5, "align": "left"},
                "motif": {"kind": "brackets", "density": 1.0, "detail": {}},
                "transition": {"kind": "dip", "dur": 0.28},
                "motion": {"ease": "out3", "enter": [0.45, 0.85], "push": 0.04,
                           "breathe_hz": 0.85},
                "bias": {"x": 0, "y": 0, "inset": 0},
                "layout": "left-stack",
                "layout_cycle": ["left-stack", "split-right", "center-stack"],
                "hud": "chip-left",
                "size": "1920x1080",
                "fps": 30,
                "subtitle": {"size": 46, "align": "left", "plate_alpha": 170, "radius": 10},
            },
        }

    def other_design():
        """骨架全换：配色 / 母题 / 转场 / 版式 / 字体 / HUD / 动效 / 字幕全不同。"""
        design = clone(base_design())
        design["id"] = "design-b"
        visual = design["visual"]
        visual["palette"] = {
            "bg": [250, 246, 238], "bg2": [238, 232, 220], "surface": [255, 255, 255],
            "ink": [24, 24, 24], "muted": [90, 90, 90], "dim": [140, 140, 140],
            "accent": [16, 96, 200], "accent2": [10, 160, 120],
            "good": [20, 150, 80], "bad": [200, 40, 50], "rule": [0, 0, 0],
        }
        visual["family"] = "serif"
        visual["typography"] = {"tracking": 0.06, "line_gap": 1.6, "number": "accent",
                                "ratio": 1.25, "align": "center"}
        visual["motif"] = {"kind": "dots", "density": 0.4, "detail": {}}
        visual["transition"] = {"kind": "wipe", "dur": 0.5}
        visual["motion"] = {"ease": "inout2", "enter": [0.2, 0.6], "push": 0.0,
                            "breathe_hz": 0.3}
        visual["bias"] = {"x": 12, "y": -8, "inset": 6}
        visual["layout"] = "split-right"
        visual["layout_cycle"] = ["split-right", "center-stack"]
        visual["hud"] = "corner-line"
        visual["subtitle"] = {"size": 34, "align": "center", "plate_alpha": 0, "radius": 0}
        return design

    def twin_design():
        """和 base 骨架完全一致，只有 id / label / pitch 不同。"""
        design = clone(base_design())
        design["id"] = "design-twin"
        design["label"] = "另一个名字"
        design["pitch"] = "这句话不该进指纹"
        return design

    design_a = base_design()
    design_b = other_design()

    # 1) 相同设计 -> 判重复，分数正好 1.0
    result = compare_designs(design_a, clone(design_a))
    check("相同设计判近似重复", result["dup"] is True and result["score"] == 1.0, result)

    # 2) 骨架全换 -> 不重复
    result = compare_designs(design_a, design_b)
    check("骨架全换不判重复", result["dup"] is False and result["score"] < 0.2,
          "score=%r" % (result["score"],))

    # 3) 只改文案字段 -> 仍判重复（id/label/pitch 不进骨架）
    twin = twin_design()
    twin_text = skeleton_text(twin)
    result = compare_designs(design_a, twin)
    check("文案字段不进骨架（改名仍算同一套长相）",
          result["dup"] is True and "不该进指纹" not in twin_text, twin_text[:40])

    # 4) 配色全换、其余不动 -> 不判重复（配色不是唯一维度，骨架要能压过它）
    guard = clone(design_a)
    guard["visual"]["palette"] = other_design()["visual"]["palette"]
    result = compare_designs(design_a, guard)
    check("配色全换不判重复（骨架不止配色）", result["dup"] is False,
          "score=%r" % (result["score"],))

    # 5) 中文按字 2-gram
    got = ngrams("视频剪辑")
    check("中文按字 2-gram", got == {"视频", "频剪", "剪辑"}, got)

    # 6) 中文标点是硬分隔（两句话不该共享跨句 gram）
    got = ngrams("视频，剪辑")
    check("标点切断中文序列", got == {"视频", "剪辑"}, got)

    # 7) 英文按词 2-gram，且大小写归一
    got = ngrams("Quick brown FOX")
    check("英文按词 2-gram（大小写归一）", got == {"quick brown", "brown fox"}, got)

    # 8) 中英混排不跨类取 gram
    got = ngrams("AI视频")
    check("中英混排不跨类取 gram", got == {"视频"}, got)

    # 9) 阈值边界：9/10 = 0.9，正好命中；0.9001 不命中；shared 截断到 8 条
    left = set("g%d" % i for i in range(9))
    right = left | {"g9"}
    hit = near_duplicate(left, right, 0.9)
    miss = near_duplicate(left, right, 0.9001)
    check("阈值边界 0.9 判重 / 0.9001 不判重",
          hit["dup"] is True and miss["dup"] is False and hit["score"] == 0.9
          and len(hit["shared"]) == SHARED_LIMIT,
          (hit["score"], len(hit["shared"])))

    with tempfile.TemporaryDirectory() as tmp:
        def write(name, payload):
            path = os.path.join(tmp, name)
            with open(path, "w", encoding="utf-8") as fh:
                if isinstance(payload, str):
                    fh.write(payload)
                else:
                    json.dump(payload, fh, ensure_ascii=False)
            return path

        design_a_path = write("a.json", design_a)
        twin_path = write("twin.json", twin)
        other_path = write("other.json", design_b)
        bad_path = write("bad.json", "{not json")
        thin_path = write("thin.json", {"id": "design-thin", "pitch": "只有文案没有骨架"})
        ledger_path = write("ledger.json", {"schema": 1, "designs": [
            {"fingerprint": "fp1", "id": "h1", "design": design_a},
            {"fingerprint": "fp2", "id": "h2", "design": design_b},
        ]})
        odd_ledger = write("ledger-odd.json", {"nope": 1})
        bad_row_ledger = write("ledger-bad-row.json", [{"design": design_a}, 7])

        def quiet(argv):
            """跑一次 CLI，吞掉 stdout/stderr（自检只关心退出码与输出内容）。"""
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                try:
                    rc = main(argv)
                except SystemExit as exc:
                    rc = exc.code if isinstance(exc.code, int) else 2
            return rc, buf.getvalue()

        # 10) 坏 JSON -> 退出码 2
        rc, _ = quiet(["--a", bad_path, "--b", twin_path])
        check("坏 JSON 退出码 2", rc == 2, rc)

        # 11) --a/--b：相同骨架 -> 1
        rc, _ = quiet(["--a", design_a_path, "--b", twin_path])
        check("--a/--b 相同骨架退出码 1", rc == 1, rc)

        # 12) --a/--b：不同骨架 -> 0
        rc, _ = quiet(["--a", design_a_path, "--b", other_path])
        check("--a/--b 不同骨架退出码 0", rc == 0, rc)

        # 13) --history/--new：命中台账 -> 1
        rc, _ = quiet(["--history", ledger_path, "--new", twin_path])
        check("--history/--new 命中台账退出码 1", rc == 1, rc)

        # 14) --history 单给边 -> 2（参数不成对不能猜）
        rc, _ = quiet(["--history", ledger_path])
        check("参数不成对退出码 2", rc == 2, rc)

        # 15) 台账对象里没有已知列表键 -> 2（不静默当空台账）
        rc, _ = quiet(["--history", odd_ledger, "--new", design_a_path])
        check("台账形状不认识退出码 2", rc == 2, rc)

        # 16) 台账混进非对象行 -> 2（不静默跳行）
        rc, _ = quiet(["--history", bad_row_ledger, "--new", design_a_path])
        check("台账非对象行退出码 2", rc == 2, rc)

        # 17) 新设计没有骨架字段 -> 2（「比不了」不许算「不重复」）
        rc, _ = quiet(["--a", thin_path, "--b", twin_path])
        check("空骨架退出码 2（不假通过）", rc == 2, rc)

        # 18) 没给动作 -> argparse 用法错误 2
        rc, _ = quiet([])
        check("没给动作退出码 2", rc == 2, rc)

        # 19) --negative 打印全部反例
        rc, out = quiet(["--negative"])
        check("--negative 打印全部反例且 rc 0",
              rc == 0 and out.count("反面模式：") == len(NEGATIVE_CASES),
              "rc=%r 条数=%r" % (rc, out.count("反面模式：")))

        # 20) --help 正常退出
        rc, _ = quiet(["--help"])
        check("--help 退出码 0", rc == 0, rc)

    # 21) 同类判定：显式不同类别不判重；未声明类别仍参与比对
    hist = [{"id": "h1", "type": "design", "design": design_a}]
    typed = clone(design_a)
    typed["type"] = "footage"
    result = check_against_history(typed, hist)
    check("显式不同类别不判重", result["dup"] is False and result["worst"] is None
          and result["compared"] == 0, result)
    result = check_against_history(clone(design_a), hist)
    check("未声明类别仍参与比对", result["dup"] is True and result["worst"]["id"] == "h1",
          result)

    # 22) worst 指向最像的一条，compared 计入实际比对行数
    result = check_against_history(clone(design_a), [
        {"id": "h2", "design": design_b},
        {"id": "h1", "design": design_a},
    ])
    check("worst 指向最像的一条", result["dup"] is True
          and result["worst"]["id"] == "h1" and result["compared"] == 2, result)

    # 23) 反例库：>= 24 条、五元组齐全、id 唯一、24 类全覆盖
    bad_rows = [case for case in NEGATIVE_CASES
                if len(case) != 5 or not all(isinstance(part, str) and part.strip()
                                             for part in case)]
    ids = [case[0] for case in NEGATIVE_CASES]
    covered = set(case_id[:-2] if case_id.endswith("-2") else case_id for case_id in ids)
    check("反例库 >=24 条且五元组齐全、24 类全覆盖",
          len(NEGATIVE_CASES) >= 24 and not bad_rows and len(set(ids)) == len(ids)
          and covered == set(CATEGORIES),
          "条数=%d 坏行=%d 未覆盖=%s" % (len(NEGATIVE_CASES), len(bad_rows),
                                       sorted(set(CATEGORIES) - covered)))

    # 24) review_checks 覆盖全部反例，且每项都有中文问题 + 证据要求
    checks = review_checks()
    seen = set()
    ok = len(checks) == len(NEGATIVE_CASES)
    for item in checks:
        question = item.get("question") or ""
        evidence = item.get("evidence") or ""
        if (item.get("id") in seen or not question.strip() or not evidence.strip()
                or not any(_is_cjk(ch) for ch in question)
                or not any(_is_cjk(ch) for ch in evidence)):
            ok = False
        seen.add(item.get("id"))
    expect = set("NEG-" + case_id for case_id in ids)
    check("review_checks 覆盖全部反例且带中文问题/证据", ok and seen == expect,
          "条数=%d" % (len(checks),))

    # 25) n <= 0 明确报错（不返回空集合冒充「没有相似」）
    try:
        ngrams("视频", 0)
    except ValueError as exc:
        check("n < 1 抛 ValueError", "n 必须" in str(exc), str(exc))
    else:
        check("n < 1 抛 ValueError", False, "没有抛错")

    print("-" * 60)
    print("PASS %d / FAIL %d（共 %d 条）" % (total[0] - total[1], total[1], total[0]))
    return 0 if total[1] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
