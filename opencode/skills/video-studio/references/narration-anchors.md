# 旁白锚点排轴（短语级画面对齐，words=false 也能贴嘴）

> 适用：film.json 写 "words": false（如课程线复用既有逐句 TTS 缓存、无词级时间戳）时，
> 仍要让自写渲染器的**阶段切换与音效提示点逐短语贴合实测语音**。2026-12-30 课程线 1-03 实测沉淀。
> 与 [word-timeline.md](word-timeline.md) 的分工：那篇讲 filmkit 词级时间戳（words=true 时）如何驱动
> 折行/cue；本篇讲**没有词级数据**时如何用一次性 ASR 对齐拿到锚点表。两者都遵守铁律 9“声音跟着画面走”。

## 1. 为什么需要（问题签名）

按字数估算的 t_local 阶段点必然漂移：实测 15 镜 × 78–146 s 的长旁白里，同一段口播
voice_start 到首字 0.8–1.4 s、句内快慢不均——阶段动画若按“第 30 秒切下一屏”排，
旁白讲到 P02 时画面还停在 P01；cue 落点同样空响。课程线做法是**排轴全部读实测锚点**，
但 words=false 时 timeline.json 没有词级时间戳可用——本工作流补这一段。

## 2. 一次性对齐（不进渲染链，产物落 work/）

对每段旁白的 work/tts/<id>.trim.wav 跑词级 ASR，把“短语 → 秒”固化成锚点 JSON：

```python
# 关键坑（实测）：faster-whisper 1.2.x + 新版 PyAV 不兼容——
#   model.transcribe("xx.wav") 走 av.open(...) 抛
#   TypeError: open() got an unexpected keyword argument 'metadata_errors'
# 与 qaasr.py 模块注释同源：先 ffmpeg 解成 float32 数组，再传数组（本机已验证口径）。
import subprocess, numpy as np, json
def load_wav(path, sr=16000):
    p = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-ac", "1", "-ar", str(sr),
                        "-f", "f32le", "-"], capture_output=True)
    return np.frombuffer(p.stdout, dtype="<f4").copy()

from faster_whisper import WhisperModel
model = WhisperModel("small", device="cpu", compute_type="int8")
out = {}
for s in timeline["scenes"]:
    audio = load_wav(work + "/tts/" + s["id"] + ".trim.wav")   # 单段 100–146 s，逐段跑
    segs, _ = model.transcribe(audio, language="zh", word_timestamps=True,
                               vad_filter=False, beam_size=1, temperature=0.0,
                               condition_on_previous_text=False)  # 确定性口径同 qaasr
    words = [{"w": w.word, "s": w.start, "e": w.end} for seg in segs for w in (seg.words or [])]
    out[s["id"]] = {"voice_start": s["voice_start"], "words": words}
json.dump(out, open(work + "/asr_align.json", "w", encoding="utf-8"), ensure_ascii=False)
```

再把脚本里声明的锚点短语（每段 15–35 个，取阶段/卡片/cue 需要的时间点）模糊匹配到词流上，
换算成**场景内 t_local**（注意 .trim.wav 起点即 voice_start，t_local = voice_start + asr_t），
写成紧凑字典嵌入 scenes.py（如 _A = {"s01": {"bowtie": 11.0, "self": 15.3, ...}, ...}），
渲染器仍保持纯函数——锚点是剧本的静态属性，不是运行时状态。

要点：
- 数字/专名的词级时间戳常缺失或粘连（whisperX 公开局限）——匹配前先做 isalnum()/CJK 归一化；
  命中失败按 0–1 滑窗相似度兜底，再失败的锚点人工对照 ASR 词表**手填秒数**并在字典旁注明
  （课程线 382 个锚点约 5% 手填）。
- ASR 文本与剧本不一致是正常现象（繁简/数字写法），只取**时间**不取**内容**；
  逐段耗时实测 13–20 s（100–146 s 音频，CPU int8），一次性成本可接受。
- 产物 asr_align.json / 对齐脚本是一次性工具，落 work/ 或不入库，**不进渲染依赖**——
  scenes.py 只读烘进去的 _A，删掉 JSON 不影响重渲与分段指纹。

## 3. 消费模式

```python
A = lambda k: _A["s01"][k]                    # 阶段推进全部读锚点
if tg < A("step2"):  ...stage1...
elif tg < A("handle"): ...stage2...           # reveal(tg, A("p02_far")) 起卡片

# cue 表按 (anchor_key, type, kwargs) 声明，cues() 里换算：
_CUE_SPEC = {"s01": [("bowtie", "whoosh", {"dir": "right"}), ("self", "answer_chime", {})]}

def cues(tl, script):
    out = []
    for s in tl["scenes"]:
        A = _A.get(s["id"], {})
        for key, typ, kw in _CUE_SPEC.get(s["id"], []):
            at = A.get(key)
            if at is None:
                continue                       # 缺锚 = 丢该条提示点，绝不回退 0 秒
            off = max(0.0, at - s["start"])
            out.append({"at": "%s+%.2f" % (s["id"], off), "type": typ,
                        "visual_at": round(s["start"] + off, 3)})   # 其余字段见 st_cues 钩子约定
    return out
```

- 画面阶段改了 → 改 _A / _CUE_SPEC 的键，音效提示点自动跟（铁律 9），--stage cues 重跑即可；
  内容未动的句子命中旧 TTS 缓存，不重合成。
- 验收：G9 帧级深检的“音画同步实判 N/N”（每条 cue 都带 visual_at，锚点自校验成立；
  开 QA_REQUIRE_SYNC=1 会升级为硬判）。课程线 1-03 静态背景版实测 233/233 条、超差 0。
- 阶段边界与旁白段边界不必重合：t_local 越界（>dur）时自然落进下一段，无需裁剪。

## 4. 与既有机制的关系

| 机制 | 数据 | 适用 |
|---|---|---|
| filmkit 词级时间戳（[word-timeline.md](word-timeline.md)，words=true） | TTS 返回的词事件 | 折行、词级 cue、G10；需要合成时拿词表 |
| 本工作流（一次性 ASR 对齐） | 成片前对 .trim.wav 反推 | 自写渲染器的阶段锚点/cue 表；words=false 或缓存无词表时 |
| hold / lines[].hold（SKILL.md 铁律 10） | 段末停留 | 控制“说完后停多久”，与锚点正交：锚点定“何时讲什么” |
| beat 锚点（[beat-sync.md](beat-sync.md)，beat:/bar:） | 配乐网格 | 卡点片；非卡点片 G14 skipped 与本工作流无关 |
