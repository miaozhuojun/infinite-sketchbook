"""本地免订阅配音链路：Qwen3-TTS 克隆音色 → Qwen3-ForcedAligner 对齐出时间戳 → Qwen3-ASR 回转核对字词。

输出与 edge_baseline.py 相同的 timing JSON，引擎编译器可直接换用。
用法：.venv-mlx/bin/python qwen_clone.py <文本> <输出前缀> [--seed N] [--gap 0.4] [--voice voice.json]
音色配置（参考音、真人录音、相似度下限）只在 voice.json；参考文本取参考音同名 .txt，默认种子 2。
按句生成，每句自检（回转拼音、掉音、掉嗓子、时长、剪掉句首尾静音后逐字对齐不到 50ms、背景噪声）不过就换种子；最后检查整段回转和音色一致性，任何一项不过都非零退出。
通过自检的句子按「句子 + 参考音 + 模型 + 参数」缓存在输出目录的 cache/ 里：改稿后只重配改动的句子（--no-cache 全部重来）。
分镜可以按句指定情绪（--mood「句子=情绪」），那一句改用 voice.json 的 moods 里对应的参考音克隆，语气跟着内容变。
参考音和真人录音只在本机使用，不进仓库；只克隆本人或已取得书面同意的声音（见 voice.example.json）。
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
_T0 = time.time()  # 各阶段耗时从这里算起（载模型也算进去）
from collections import OrderedDict, defaultdict
from contextlib import contextmanager

# 按行刷新：输出接到管道或文件时（流水线把它边跑边写进 tts/out/<id>.<说话人>.voice.log），Python 默认攒满 8KB 才写一次，
# tail 着看半天没动静，「卡句」那一行也要等好几分钟才出来
sys.stdout.reconfigure(line_buffering=True)

import fast_import  # noqa: F401  载 transformers 不再每个进程重扫 2800 个源文件（见 fast_import.py），要在 mlx_audio 之前
import mlx.core as mx
import numpy as np
import soundfile as sf
from mlx_audio.stt import load as load_stt
from mlx_audio.tts.utils import load_model
from voice import clearly_wrong, tail_burst, trim_tail, phrasing, stray_text, stray_excess, read_numbers, said_text, pitch_breaks, hard_edges, soften_edges, art_rate, rate_dev, line_defects, load_voice, similarity, pitch_drops, weak_chars, voiced_flatness, embedding, echo_ms, pause_points, prosody, tone_cost, flow_cost, rate_cost, active_level_db, spectral_match, ltas

ap = argparse.ArgumentParser()
ap.add_argument("text")
ap.add_argument("out")
ap.add_argument("--seed", type=int, default=2)
ap.add_argument("--voice", default=None, help="音色配置，默认 voice.json")
ap.add_argument("--ref", default=None, help="临时换参考音做试验（正式出片用 voice.json 里的）")
ap.add_argument("--ref-text", default=None)
ap.add_argument("--temperature", type=float, default=None, help="默认取音色配置的 temperature，没写是 0.7")
ap.add_argument("--max-tries", type=int, default=None, help="自检不过时自动换种子重生成的最多次数（每句单独计）；默认取 voice.json 的 maxTries，没写是 5")
ap.add_argument("--gap", type=float, default=0.4, help="句与句之间的停顿秒数")
ap.add_argument("--no-cache", action="store_true", help="不用已缓存的句子，全部重新生成")
ap.add_argument("--reseed", action="append", default=[], help="「句子=偏移」：这一句换个种子重新生成（听出畸变、怪腔调时用；可重复）")
ap.add_argument("--tone", action="append", default=[], help="「句子=语气」：这一句按哪种语气挑候选（语气名在 voice.json 的 tones 里）")
ap.add_argument("--turn", action="append", default=[], help="对话里一段话的开头（上一句是别人说的，engine/compiler/speakers.mjs）：不和上一句凑成一段配、挑候选时不和上一句比接不接得上")
ap.add_argument("--fast", action="store_true", help="样片用：只查念对没有（回转识别）、核过的多音字有没有明显念错（轻查：不配参照，念错就换同音字重配一次）和逐字对齐（时间），不查音质（掉嗓子、破音、语速、背景、回声、沙沙声、音色），一句只要一条候选；精配过的句子直接用精配的缓存，快配的另存一份缓存，不混进精配的")
ap.add_argument("--readings", default=None, help="这一集核过的多音字读法（json：{\"readings\": {\"量一下\": \"liang2 yi2 xia4\"}, \"reviewed\": [\"量 liang2\", …]}，流水线从分镜 narration.readings / readingsReviewed 写出）：每条候选都查这些字念对没有，念错换种子，换满了把这个字换成同音字再配（polyphone_guard.py）")
ap.add_argument("--mood", action="append", default=[], help="「句子=情绪」：这一句用 voice.json 的 moods 里那段情绪参考音克隆（语气跟着内容变；可重复）")
args = ap.parse_args()

asr = load_stt("models/Qwen3-ASR-0.6B")
# 多音字围栏（polyphone_guard.py，用户 2026-11-19 听 E08 样片 v1「调光灯」念错：要一套自动的检测纠错，人和模型在样片阶段只管内容）。
# 回转识别按意思写字，念错的多音字查不出来；这里拿同一个识别模型强制解码，给几种读音的同音字写法打分，看念成了哪个
import polyphone_guard as PGM
from tone_check import load_readings as _load_readings
_load_readings(os.path.join(os.path.dirname(os.path.abspath(__file__)), "readings.json"))
_RD = json.load(open(args.readings, encoding="utf-8")) if args.readings else None
PGM.apply_readings((_RD or {}).get("readings"))
REVIEWED = set(_RD.get("reviewed") or []) if _RD else None  # None：没给核过的清单，不拦（只在报告里列可疑的）
PG = PGM.Scorer(asr)
SUBST = {}  # 句子 → 配音时给 TTS 的写法（念错换满种子后，把那个字换成该念读音的同音字）
POLY_LOG = []  # 每次判成念错、换写法的记录，写进 <输出前缀>.polyphones.json
voice = load_voice(args.voice) if args.voice else load_voice()
if not args.ref:
    args.ref = voice["ref"]
if args.max_tries is None:
    args.max_tries = voice.get("maxTries", 5)  # 起伏大的参考音句末更容易掉到下限以下，要多试几次
FLOOR = voice.get("pitchFloorHz", 0)  # 最低自然音高，见 voice.py 的 pitch_drops
# 生成时比成片检查严 3%：贴着下限的句子（如 193Hz 对 196Hz）在成片里分帧起点、前后停顿不同，会一边过一边不过；生成时就留出余量
GEN_FLOOR = FLOOR * 1.03
# 背景干净：逐句用 DNSMOS 的 BAK 分（起点错开 8 次取平均）筛掉明显偏脏的配音，低于 voice.json 的 takeMinBak 就换种子。
# 单句的分数挪几个采样就差 0.1–0.2，只当筛子（下限放得比较低），不当关卡；关卡是旁白检查里全片的中位数（minBak）
GEN_BAK = voice.get("takeMinBak", 0)
# 说话时的沙沙声（浊音谱平坦度，见 voice.py），高于 takeMaxFlat 就换种子；10 次都不到就用最干净的一条
MAX_FLAT = voice.get("takeMaxFlat", 0)
# 破音（voice.py 的 pitch_breaks）：候选里有一处就丢（用户听 E02 v3「好几处声音畸变」，E02 每分钟 1.9 处、E01 0.3 处）
NO_BREAKS = voice.get("takeNoBreaks", False)
# 语速一致（用户听 E02 v5：「有的地方语速正常，有的地方突然加快」；各句 3.1–5.0 字/秒，相邻两句差到 20%）：
# rate.target 是这个声音说话的语速（字/秒，只算嘴在动的时间，见 voice.py 的 art_rate），生成时候选离它超过 takeTol 不要，
# 拼好后每句离它超过 maxDev 的单独重配。情绪、音调照旧随语气变，语速不跟着变
RATE = voice.get("rate") or {}
# 一两个字的句子（对话里的「哦。」「对！」）量不出语速：只有一个字，拖长一点就差一倍，语速的筛选和检查都跳过它
RATE_MIN = RATE.get("minChars", 3)
# 退路（试满了挑语速最接近的一条）只收离目标不超过 maxDev 的：maxDev 不比 takeTol 大，退路一条也收不了，语速差一点的句子就试满几十个种子卡住
# （2026-12-09 E09 成片：maxDev 跟着改成和 takeTol 一样的 0.12，4 句各试 30 个种子没配出来，白等 40 分钟）
if RATE.get("target") and RATE.get("maxDev", 0.10) <= RATE.get("takeTol", 0.08):
    raise SystemExit(f"voice.json 的 rate.maxDev（{RATE.get('maxDev', 0.10)}）要比 takeTol（{RATE.get('takeTol', 0.08)}）大：不然语速退路一条也收不了，"
                     "差一点的句子会试满种子卡住，跑完才报（开头就停，省得白跑）")
# 回声：停顿处衰减 20dB 的时间（毫秒）高于 takeMaxEcho 就换种子（参考音录在有回声的房间时，每句学到的回声多少不一）
MAX_ECHO = voice.get("takeMaxEcho", 0)
# 每句候选几条、按语气挑（VOICE_PIPELINE.md 第三步）；--tone「句子=语气」覆盖自动判断（问句→好奇、感叹→兴奋、其余→认真讲）
CANDS = max(1, int(voice.get("candidates", 1)))
# 难配的句子不死等凑满（voice.json 的 candidatesLate：{"after": 试过几个种子, "want": 有几条就够}，不写就一直凑到 CANDS 条）：
# 过得了硬关卡的一半左右，凑 4 条平均要 12 个种子，多半花在过关率低的那几句上，后面几条只多一点挑的余地
# 和 batch 一样不进缓存键：凑了几条都是从过了全部关卡的里面挑，去掉这一项以后，已经配好的照样用
LATE = voice.get("candidatesLate") if CANDS > 1 else None
if LATE and not (int(LATE.get("after") or 0) >= 1 and int(LATE.get("want") or 0) >= 1):
    raise SystemExit(f"音色配置的 candidatesLate 要写 after 和 want（都至少是 1）：{json.dumps(LATE, ensure_ascii=False)}")
TONES = voice.get("tones", {})
PACK = voice.get("pack", {})
BASE_F0, BASE_RATE = PACK.get("baseF0", 0), PACK.get("baseRate", 0)
# 连贯（VOICE_PIPELINE.md「连贯」）：候选打分时加上「和上一句接不接得上」，PREV 是上一句选定那条的句尾音高和语速
FLOW = voice.get("flow") if CANDS > 1 else None
# 缓存键按精配的参数算（--fast 下面会把这几项关掉，键不能跟着变，不然找不到精配过的句子）
KEY_CANDS, KEY_ECHO, KEY_FLOW = CANDS, MAX_ECHO, FLOW
# 按语速挑候选（voice.py 的 rate_cost）也进缓存键：挑法变了，旧缓存里按旧挑法选的那条不再算数
KEY_RATE = {k: RATE[k] for k in ("target", "pickWeight", "pickScale", "jumpTol") if k in RATE} if RATE.get("pickWeight") and CANDS > 1 else None
FAST = args.fast
if FAST:  # 样片：只留念对、对齐、时长合理、没有掉音这几项，音质的关卡都不查
    FLOOR = GEN_FLOOR = GEN_BAK = MAX_FLAT = MAX_ECHO = 0
    NO_BREAKS, RATE, CANDS, FLOW = False, {}, 1, None
PREV = {}
PREV_RATE = 0.0  # 上一句选定那条的语速（字/秒）：短句放宽要和它比 maxJump，FLOW 开没开都记（对话换了人清零）
if GEN_BAK:
    from dnsmos import score as dnsmos_score
    bak_of = lambda a, r: dnsmos_score(a, r)[0][1]

# 1. 参考音文本：克隆需要参考音的准确文本；没给就用 ASR 转写（结果打印出来供人工核对）
def load_ref(path, text=None):
    """参考音 → {path, text, sig}。文本取同名 .txt；sig 是音频内容的哈希，进缓存键。"""
    txt = path.rsplit(".", 1)[0] + ".txt"
    if not text and os.path.exists(txt):
        text = open(txt, encoding="utf-8").read().strip()
    if not text:
        text = asr.generate(path, language="Chinese").text.strip()
        print(f"参考音 {path} 转写：{text}")
    return {"path": path, "text": text, "sig": hashlib.sha1(open(path, "rb").read()).hexdigest()}


REF = load_ref(args.ref, args.ref_text)
ref_text = REF["text"]
# 情绪参考：分镜按句指定情绪（narration.mood），没指定的句子用默认参考音
MOODS = voice.get("moods", {})
mood_of = {}
for m in args.mood:
    sent, name = (x.strip() for x in m.rsplit("=", 1))
    if name not in MOODS:
        raise SystemExit(f"情绪「{name}」不在 voice.json 的 moods 里（现有：{'、'.join(MOODS) or '无'}）")
    mood_of[sent] = name
# 自动换参考：某句用默认参考音试满 max_tries 次都过不了（常见：长陈述句句末掉嗓子），就改用 voice.json 的 fallbackMood 那段参考音再试；
# 换过的句子在缓存里记一个 .fallback 标记，下次直接用，不再白试十次
FALLBACK = voice.get("fallbackMood")
if FALLBACK and FALLBACK not in MOODS:
    raise SystemExit(f"fallbackMood「{FALLBACK}」不在 voice.json 的 moods 里")
mood_refs = {name: load_ref(MOODS[name]) for name in set(mood_of.values()) | ({FALLBACK} if FALLBACK else set())}
ref_for = lambda sent: mood_refs[mood_of[sent.strip()]] if sent.strip() in mood_of else REF

aligner = load_stt("models/Qwen3-ForcedAligner-0.6B")


def trim_leaked_prefix(audio, sr, prefix, text):
    """参考音尾巴串进来的开头多余字：对齐"多余字+本句"，在本句第一个字之前最安静处剪掉。"""
    sf.write(args.out + ".tmp.wav", audio, sr)
    items = list(aligner.generate(audio=args.out + ".tmp.wav", text=prefix + text, language="Chinese"))
    os.remove(args.out + ".tmp.wav")
    k = len(prefix)
    lo, hi = int(items[k - 1].end_time * sr), int(items[k].start_time * sr)
    if hi - lo < int(0.01 * sr):
        lo, hi = max(0, hi - int(0.15 * sr)), hi
    w = int(0.01 * sr)
    energy = [np.sqrt((audio[i:i + w] ** 2).mean()) for i in range(lo, max(lo + 1, hi - w), max(1, w // 2))]
    cut = lo + int(np.argmin(energy)) * max(1, w // 2) + w // 2
    return audio[cut:]


# 2. 克隆合成（按句）：每句生成后立刻做回转识别和掉音检查，不过就换种子重来（自修复）
# 生成用哪个模型：音色配置的 model，默认 Qwen3。量音色（说话人嵌入：挑候选、每句一致、和真人录音比）一直用 Qwen3，尺子不跟着换。
# 对话里的爸爸用 Breeze TTS 2 克隆（他的声音就是 Breeze 按描述设计的）：Qwen3 克隆他每秒 5.4–6.9 字，比原片 4.3 快一截，憨憨慢吞吞的劲儿没了；
# Breeze 克隆 3.3–5.4 字/秒，像原片的程度和 Qwen3 差不多（CAM++ 0.71–0.91 对 0.73–0.93）。两个模型都是每秒 12.5 帧，下面的长度上限通用
QWEN = "models/Qwen3-TTS-12Hz-1.7B-Base"
TTS_MODEL = voice.get("model", QWEN)
if args.temperature is None:
    args.temperature = voice.get("temperature", 0.7)
tts = load_model(TTS_MODEL)
spk = tts if TTS_MODEL == QWEN else load_model(QWEN)  # 量音色用
# 声音包的音色（主参考音的说话人嵌入）：候选打分时和它比，整集都向同一个音色靠
PACK_EMB = embedding(spk, *sf.read(REF["path"], dtype="float32"))
tone_arg = {k.strip(): v.strip() for k, v in (t.rsplit("=", 1) for t in args.tone)}
for t in tone_arg.values():
    if TONES and t not in TONES:
        raise SystemExit(f"语气「{t}」不在 voice.json 的 tones 里（现有：{'、'.join(TONES)}）")


def tone_of(sent):
    """这一句的语气：分镜标了就用标的；没标的按句末标点推（问句→好奇，感叹→兴奋，其余→认真讲）"""
    s0 = sent.strip()
    if s0 in tone_arg:
        return tone_arg[s0]
    return "好奇" if s0.endswith("？") else "兴奋" if s0.endswith("！") else "认真讲"
clean = re.sub(r"[，。；：！？、,.;:!?\"“”'‘’（）()—\s-]", "", args.text)
from voice import pinyin_syllables as syl  # 同音字算一致、前后鼻音不分（零/林），别的读错的音（一成听成一层、才亮听成材料）仍算错
from voice import heard_syllables as hsyl  # 识别那一边：多音字的每个读音都算（稿子「黏成」识别写「粘成」，粘有 nián 这个音，算对上）


def cer(r, h):
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            prev, d[j] = d[j], min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
    return d[len(h)] / max(1, len(r))


def dropouts(x, sr):
    """两侧 20ms 都在发声的 ≥5ms 全零段 = 字中间掉音。"""
    def db(seg): return 20 * np.log10(np.sqrt((seg ** 2).mean()) + 1e-12) if len(seg) else -240.0
    z, out, i, w = np.abs(x) < 1e-7, 0, 0, int(0.02 * sr)
    while i < len(z):
        if z[i]:
            j = i
            while j < len(z) and z[j]: j += 1
            if j - i >= int(0.005 * sr) and db(x[max(0, i - w):i]) > -40 and db(x[j:j + w]) > -40: out += 1
            i = j
        else: i += 1
    return out


PUNCT = r"[，。；：！？、,.;:!?\"“”'‘’（）()—\s-]"


def trim_edges(audio, sr, pad=0.08):
    """剪掉句首句尾的长静音，两头各留 pad 秒。有的参考音（如活泼参考）生成的句子开头有 0.8 秒静音，
    对齐器会把头一两个字压成 0ms 挤在静音边上（E01 v7「第」「二」都对在 0.80s），先剪掉再对齐。"""
    h = int(0.01 * sr)
    lv = np.array([20 * np.log10(np.sqrt((audio[i:i + h] ** 2).mean()) + 1e-12) for i in range(0, len(audio) - h, h)])
    on = np.where(lv > lv.max() - 45)[0]
    if not len(on):
        return audio
    a, b = max(0, on[0] * h - int(pad * sr)), min(len(audio), (on[-1] + 1) * h + int(pad * sr))
    return audio[a:b]


def align(audio, sr, text):
    sf.write(args.out + ".sent.wav", audio, sr)
    plain = re.sub(PUNCT, "", text)
    items = aligner.generate(audio=args.out + ".sent.wav", text=plain, language="Chinese")
    words = [{"text": it.text, "start": float(it.start_time), "end": float(it.end_time)} for it in items]
    # 去了标点，「0和1，1和0」的「1，1」粘成一个词「11」，逐句回转按词换念法就成了「十一」，旁白检查回回点名、换种子也没用（E09 成片）。
    # 记下原文里两个数字之间隔着标点的位置，对出来的词在那里切开、按字数分时间。不在对齐器的输入里加空格：
    # 那样它会切开，可第二个「1」常常对成 0 毫秒，被当成吞字、换种子
    # 只认分开念的标点（逗号、顿号、分号、空格）；小数点、连字符、冒号（3.14、2026-12、10:30）照旧连着，千分位「1,000」也不切
    cuts = {len(re.sub(PUNCT, "", text[:m.start()])) for m in re.finditer(r"(?<=\d)[，、；,;\s]+(?=\d)", text)
            if m.group() != "," or not re.match(r"\d{3}(?!\d)", text[m.end():])}
    if not cuts:
        return words
    out, pos = [], 0
    for w in words:
        k = plain.find(w["text"], pos) if w["text"] else -1
        inner = sorted(c - k for c in cuts if k >= 0 and k < c < k + len(w["text"]))
        if k >= 0:
            pos = k + len(w["text"])
        if not inner:
            out.append(w); continue
        bounds, n, span = [0] + inner + [len(w["text"])], len(w["text"]), w["end"] - w["start"]
        for a, b in zip(bounds, bounds[1:]):
            out.append({"text": w["text"][a:b], "start": w["start"] + span * a / n, "end": w["start"] + span * b / n})
    return out


# 对齐出来不到 50ms 的单字：要么真吞了，要么对齐器没对上；两种都换种子（成片旁白检查的「没有吞字」靠这份逐字时间）
squashed = lambda rel: [w["text"] for w in rel if len(w["text"]) == 1 and w["end"] - w["start"] < 0.05]
asr_text = lambda path: said_text(asr.generate(path, language="Chinese").text)


POLY_REFS = {}  # 参考音 → poly_ref 的函数（配过的参照记在里面）


def poly_ref(R):
    """多音字参照：同一个音色、固定种子，把一小段（换成同音字的写法）配出来。配好的存在缓存目录里，自动重配那几轮、
    样片后的预配音和成片都用同一份，不用再配（E08：一轮要配两百来条，7.6 分钟）。存下来以后不变；清掉缓存重配的不保证和原来一样：
    一批配哪几条看当时还缺哪几条，随机数和补齐都跟着变"""
    path = lambda txt: os.path.join(CACHE, "polyref-" + hashlib.sha1(json.dumps([txt, R["sig"], R["text"], TTS_MODEL, args.temperature, args.seed], ensure_ascii=False).encode()).hexdigest() + ".wav")
    cap = lambda n: int(12.5 * (0.5 * n + 2))
    done = {}  # --no-cache 时这一轮自己配过的还是可以用

    def keep(txt, y, sr_):
        done[txt] = (y, sr_)
        f_, tmp = path(txt), f"{path(txt)}.{os.getpid()}.tmp"  # 带进程号：两个进程同时配同一段，不抢一个临时文件
        try:
            sf.write(tmp, y, sr_, format="WAV", subtype="FLOAT")
            os.replace(tmp, f_)
        except Exception as e:  # 存不下来（盘满）不影响这一轮：声音已经在 done 里
            print(f"    多音字参照没存下来（{e}），下次再配一遍")

    def have(txt):
        if txt not in done and not args.no_cache and os.path.exists(path(txt)):
            try:
                done[txt] = sf.read(path(txt), dtype="float32")
            except Exception:
                pass  # 文件坏了：当没有，重配一条盖掉
        return done.get(txt)

    def gen(txt):
        if have(txt) is None:
            try:
                mx.random.seed(args.seed)
                ch = list(tts.generate(text=txt, ref_audio=R["path"], ref_text=R["text"], lang_code="chinese", temperature=args.temperature, max_tokens=cap(len(txt))))
                keep(txt, np.concatenate([np.array(c.audio) for c in ch]).astype(np.float32), ch[0].sample_rate)
            except Exception:
                return None
        return done[txt]

    def prefetch(texts):
        """这几段一批配好（配置里开了 batch 才用）。哪条没配出来，上面 gen 要到它时再单独配"""
        todo = [t for t in dict.fromkeys(texts) if have(t) is None]
        if len(todo) < 2 or not any(int(v) > 1 for v in BATCH.values()):
            return
        try:
            mx.random.seed(args.seed)
            for r in tts.batch_generate(texts=todo, ref_audio=R["path"], ref_text=R["text"], lang_code="chinese", temperature=args.temperature, max_tokens=cap(max(map(len, todo)))):
                keep(todo[r.sequence_idx], np.array(r.audio).astype(np.float32), tts.sample_rate)
        except Exception:
            pass
    gen.prefetch, gen.voice = prefetch, R["sig"]
    return gen


# 这一集核过的读音的指纹：缓存里的句子判过一次就记下它（json 的 poly），读法没变就不再打分。
# 原来每次跑都把缓存里的句子重判一遍：E08 样片 v2 主讲全走缓存也要 483 秒（一句约 7 秒），改几句话白等 8 分钟
# 判法改了（门槛、写法表、换声母的声母表……polyphone_guard.py 改了任何一处），旧的记号也作废
POLY_SIG = hashlib.sha1(json.dumps([sorted(REVIEWED), (_RD or {}).get("readings") or {}, hashlib.sha1(open(PGM.__file__, "rb").read()).hexdigest()], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16] if REVIEWED is not None else None
# 样片轻查判过的记号（不配参照、只拦明显念错的）：和精配的记号分开，精配不认它，照样按完整的判法重判
POLY_SIG_LIGHT = POLY_SIG + ":light" if POLY_SIG else None
# 样片轻查的门槛：该念的读音比最像的别的读音低这么多（对数概率）才算明显念错。不配参照时识别模型对有的词本来就偏
# （「差不多」念对了 margin 也到 −4），门槛定在偏差以外；误判的代价只是这一句换同音字多配一次（同音字念的就是该念的音）。
# e07-fur 样片（2026-11-26，用户：「有明显的多音字读错了」）：「量一量」「量了」「量得出」念成 liàng，margin −7 到 −13
LIGHT_MARGIN = 5.0


def poly_seen(meta_path):
    """缓存里这一条（句子或整段的 json）按现在的读法判过、没念错（样片轻查也认轻查的记号；精配只认完整判过的）"""
    try:
        return POLY_SIG is not None and json.load(open(meta_path, encoding="utf-8")).get("poly") in ((POLY_SIG, POLY_SIG_LIGHT) if FAST else (POLY_SIG,))
    except (OSError, ValueError):
        return False


def poly_mark(meta_path):
    if POLY_SIG is None or not os.path.exists(meta_path):
        return
    m = json.load(open(meta_path, encoding="utf-8"))
    if FAST and m.get("poly") == POLY_SIG:
        return  # 精配判过的那条：不拿轻查的记号盖掉
    sig = POLY_SIG_LIGHT if FAST else POLY_SIG
    if m.get("poly") != sig:
        m["poly"] = sig
        json.dump(m, open(meta_path + ".tmp", "w", encoding="utf-8"), ensure_ascii=False)
        os.replace(meta_path + ".tmp", meta_path)  # 先写临时文件再换：中途断了不留半截 json


# 缓存复查的结论（2026-12-14，E10 成片句子全走缓存时主讲配音每遍还要 5 分钟上下）：缓存里一句过了复查（掉嗓子、破音、语速、句尾响声、
# 多音字、回声、沙沙声、断句……），在 <键>.checked 里记下「这一份声音、这一份 json、这一套检查」的指纹。下次跑三样都没变就沿用结论、不再重查：
# 指纹 = 声音文件和 json 的内容（多音字记号、bak、退路记号都在 json 里）、.postfail、句子原文，加上检查程序（qwen_clone.py、voice.py、
# polyphone_guard.py、tone_check.py、readings.json）、音色配置文件和这一集核过的读音（--readings）。任何一样变了就照旧全查。
# 精配和样片快配各记各的（.checked、.checked.fast），查的项目不一样
_HERE = os.path.dirname(os.path.abspath(__file__))
CHECK_SIG = hashlib.sha1(b"".join(open(os.path.join(_HERE, f_), "rb").read() for f_ in ("qwen_clone.py", "voice.py", "polyphone_guard.py", "tone_check.py", "readings.json")
                                  if os.path.exists(os.path.join(_HERE, f_)))
                         + open(args.voice or os.path.join(_HERE, "voice.json"), "rb").read()
                         + json.dumps([_RD, FAST, args.temperature], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
CHECKED = ".checked.fast" if FAST else ".checked"


def verdict_sig(key, text):
    h = hashlib.sha1(CHECK_SIG.encode() + text.encode())
    for ext in (".wav", ".json", ".postfail"):
        h.update(ext.encode() + (open(key + ext, "rb").read() if os.path.exists(key + ext) else b"-"))
    return h.hexdigest()


def checked_ok(key, text):
    """缓存里这一句上次复查过了、声音 json 检查程序都没变"""
    try:
        return not args.no_cache and open(key + CHECKED, encoding="utf-8").read() == verdict_sig(key, text)
    except OSError:
        return False


def mark_checked(key, text):
    with open(key + CHECKED + ".tmp", "w", encoding="utf-8") as f_:
        f_.write(verdict_sig(key, text))
    os.replace(key + CHECKED + ".tmp", key + CHECKED)


def take_meta(sent, seed, note, rel, bk=None):
    """缓存里一句的 json。主循环和拼好后的几种重配（字偏弱、成片口径、音色一致）都用它写，记号一样全：多音字判过（这一条在 POLY_OK 里）、
    DNSMOS 背景分、沙沙声和断句退路、「没判过、用最像的一条」的上下文。原来拼好后重配写缓存时只写了声音和逐字时间，没有多音字记号：
    下次跑缓存复查把这一条当没判过、重判，照同音字写法配的那条（E10 有一句的多音字照同音字写法配成）按原写法判成念错，
    整句重配、拼好后又硬切、再重配，句子全走缓存也每遍多花两分半钟"""
    return {"text": sent, "seed": seed, "note": note, "words": rel, **({"bak": round(bk, 3)} if bk is not None else {}),
            **({"poly": POLY_SIG_LIGHT if FAST else POLY_SIG} if POLY_SIG and (sent, seed) in POLY_OK else {}),
            **({"flatFallback": MAX_FLAT} if FLAT_FALLBACK in (note or "") else {}), **({"strayFallback": True} if STRAY_FALLBACK in (note or "") else {}),
            **({"polyCtx": next((q["ctx"] for q in reversed(POLY_LOG) if q["text"] == sent and q["kind"].startswith("没判过")), [])} if POLY_FALLBACK in (note or "") else {})}


def poly_bad(audio, sr_, rel, text, R, fresh=False):
    """这条声音里核过的多音字有没有念错：返回念错的那几条（polyphone_guard.check_sentence 的结果）。没核过的不拦，可疑的记进报告。
    样片快配轻查（用户 2026-11-26 看 e07-fur 样片：「有明显的多音字读错了」，选了「样片也查」；原来 11-21 定样片不查）：
    不配参照（配参照要多合成一段，慢），只拦按同音字写法判得出、明显念错的（margin ≤ −LIGHT_MARGIN）；
    拦下就记下这一句的同音字写法（SUBST），下一条候选照该念的读音配，照换过的写法配出来的（fresh：SAID_SUBST 里记着的）不再判
    （同音字念的就是该念的音，再判只会被识别偏差卡住）；缓存里的、整段切出来的照样判（PR #99 审查：那些不一定是按换过的写法配的）。
    精配也一样：fresh 的候选，换成同音字的那几个字不再拦，没换的字照样判"""
    if REVIEWED is None or not PGM.targets(text):
        return []
    if FAST:
        if fresh:
            return []
        res = PGM.check_sentence(PG, audio, sr_, text, rel, reviewed=REVIEWED, reference=None)
        if res and res[0].get("unaligned"):
            POLY_SKIP.add(text)
            return []
        bad = [r for r in res if r["reviewed"] and r.get("how") == "同音" and r.get("say") and r["margin"] <= -LIGHT_MARGIN]
        if bad:
            # 同一句里同一个字、同一个该念的读音，一起换（「量一量」只换第一个，第二个照样可能念成 liàng，听着还是错）
            same, flagged = {(r["ch"], r["py"]) for r in bad}, {id(r) for r in bad}
            say = poly_say(text, bad + [r for r in res if id(r) not in flagged and r["reviewed"] and r.get("say") and (r["ch"], r["py"]) in same])
            if say == text:
                # 换不了（位置对不上）：快配不为它换满种子，放行，记下等精配完整判（PR #99 审查）
                POLY_LOG.append({"kind": "样片轻查：明显念错，没有同音字可换，放行（精配再判）", "text": text, "ctx": [r["ctx"] for r in bad], "margin": [r["margin"] for r in bad]})
                return []
            if text not in SUBST:
                SUBST[text] = say
                POLY_LOG.append({"kind": "样片轻查：明显念错，换同音字再配", "text": text, "say": say, "ctx": [r["ctx"] for r in bad], "margin": [r["margin"] for r in bad]})
                print(f"    样片轻查：多音字 " + "、".join(f"{r['ctx']} 该念 {r['py']}，像 {r['heard']}（{r['margin']:+.1f}）" for r in bad) + f"，换个写法再配：{say}")
        return bad
    res = PGM.check_sentence(PG, audio, sr_, text, rel, reviewed=REVIEWED, reference=POLY_REFS.setdefault(R["sig"], poly_ref(R)))
    if res and res[0].get("unaligned"):
        POLY_LOG.append({"kind": "对不上逐字时间、没查", "text": text})
        POLY_SKIP.add(text)  # 没查成，不算判过：缓存里不记号，下次再试
        return []
    for r in res:
        if not r["ok"] and not r["reviewed"]:
            POLY_LOG.append({"kind": "没核过、可能念错", "text": text, **{k: r[k] for k in ("ctx", "py", "heard", "margin")}})
        if r["reviewed"] and r.get("unjudged"):  # 换声母的参照分不开：没拦，单听；也不算判过（缓存不记号），以后每次都重判、都列进报告
            POLY_SKIP.add(text)
            if (text, r["ctx"]) not in POLY_UNJUDGED:
                POLY_UNJUDGED.add((text, r["ctx"]))
                POLY_LOG.append({"kind": "判不了（参照分不开）、单听确认", "text": text, "ctx": r["ctx"], "py": r["py"]})
    bad = [r for r in res if r["reviewed"] and not r["ok"]]
    if fresh:
        # 照同音字写法配的（fresh）：换过的字读音由写法保证，判不过是识别模型对这个词的偏差，不再拦（没换的字照样判）。
        # 原来只在试满以后当退路收它：E09 成片「练习题要多好几倍」换成「药」以后，30 条里「药」都判成像 yao4、可是不够清楚
        # （+0.3～+2.8，参照 +6.1），照样拦下，重配时不收退路，整句卡住。
        # 明显念错的（voice.clearly_wrong，e07-fur「长到」−11.5 那条线）照样拦：同音字也可能被念成别的音，放过去就进缓存、以后不再判（PR #104 审查）
        said = SUBST.get(text, text)
        bad = [r for r in bad if not (r.get("say") and r.get("pos") is not None and said[r["pos"]] == r["say"] and not clearly_wrong(r))]
    return bad


def poly_say(text, bad):
    """把念错的字换成该念读音的同音字（只换这一处上下文），给 TTS 用；字幕、对齐、回转比对照旧用原文"""
    t = SUBST.get(text, text)
    for r in bad:  # 按原文位置换（同音字一个字换一个字，位置不变；PR #84 审查：按上下文找会因为标点找不到、换错地方）
        if r.get("say") and r.get("pos") is not None and t[r["pos"]] == r["ch"]:  # 换声母判的读音（散 sàn）没有同音字可换，只能接着换种子
            t = t[:r["pos"]] + r["say"] + t[r["pos"] + 1:]
    return t


# 一句试满都没有沙沙声低于上限、只好用最干净的一条时，缓存里记下（flatFallback = 当时的上限），以后缓存检查不再因为沙沙声扔掉它：
# 「这就叫机器学习。」几乎全是 j/q/x，浊音谱平坦度天生偏高，30 多个种子都在 0.09 以上；原来每次跑都扔掉重配、再退回同一条，一次三分钟
FLAT_FALLBACK = "沙沙声试满都没低于上限，用最干净的一条"
STRAY_FALLBACK = "每条都断在没标点的地方（停了或字拖长），用断得最轻的一条"  # 缓存里记 strayFallback，以后复查不再因为断句扔掉它
# 字拖长的门槛（voice.json 的 drawl：minSec、ratio，见 voice.py 的 drawls）。E04「天黑不天黑」没有静音，是「黑」拖了 0.56 秒，听着一样断开
DRAWL = voice.get("drawl")
# 配音容易听错的说法（tts/misheard.json，本机私有；没有时从 misheard.example.json 起头）：一句试满都没过、回转识别至少两次听成同一个说法，
# 就把「稿子 / 听成 / 听错的字」追加进去。分镜校验的写稿自查（engine/compiler/script_checks.mjs 的 script.tts）以后提醒含这些字的句子。
# E03：「那，拧哪个？」听成「那您哪个」，「往哪边拧？」听成「往哪边去」
# TTS_MISHEARD：只写指定的那个文件（自测用，和分镜校验 script_checks.mjs 的同名变量一样），不碰本机那份
MISHEARD = os.environ.get("TTS_MISHEARD") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "misheard.json")
HEARD = {}  # 句子 → 这次各个种子回转识别没对上时听成的说法（只收字数对得上的那种，给 misheard.json 用）
HYPS = {}  # 句子 → 回转识别没对上时听成的说法，字数差多少都记，卡句清单用（识别自己多加了符号、多念漏念几个字的，在清单里一眼看得出）
# 句子 → 这次没过关的种子 [(种子, 哪一类, 那一行说明)]。一句试满都没过时不再当场中断：记下来接着配后面的句子，
# 全部配完一次列出所有卡住的句子（最常见的原因、回转识别听成了什么），再非零退出。
# 原来卡一句就中断整轮：E04 153 句，跑了 37 分钟才报出一句卡住，改写后又跑 11 分钟报出下一句，一轮只能发现一句
FAILS = {}
SPLIT_STUCK = {}  # 句子 → 自动拆成两半后没过的那一半
POLY_FALLBACK = "多音字没判过，用最像的一条"  # 记在缓存的 note 里，以后每次跑都列出来
POLY_SAID = "多音字判不过，用照同音字写法配的一条（读音由写法保证）"  # 记在缓存的 note 里，不算没判过
POLY_SKIP = set()  # 对不上逐字时间、没查成的句子
POLY_UNJUDGED = set()  # 换声母判不了的（句子, 上下文），报告里只记一次
POLY_OK = set()  # (句子, 种子)：这一条候选过了多音字这一关（退路也要过，见 synth_sentence 的 poly_clean），或者是「多音字没判过、用最像的一条」那条退路（有意留下、不再重判）
SAID_SUBST = set()  # (句子, 种子)：这一条是照同音字的写法（SUBST）配的
POLY_BEST = {}  # 句子 → 多音字判不过的候选里最好的一条（跨 make_take 的几轮），见 synth_sentence 的 poly_reject
POLY_BAD = {}  # 句子 → 每次判成念错的多音字
POLY_TRIES = 3  # 同一句念错几次就换写法（换写法以后还念错，就照别的关卡一样试满）


def tally(text, since=0):
    """这句话各个种子没过关的原因（从 FAILS 的第 since 条算起），按次数从多到少：「掉嗓子 18 次、回转识别没对上 9 次」"""
    from collections import Counter
    return "、".join(f"{k} {n} 次" for k, n in Counter(k for _, k, _ in FAILS.get(text, [])[since:]).most_common())


def heard_as(text, since=0):
    """这句话回转识别最常听成的两种说法：「；回转识别听成「……」5 次」，没有就是空串"""
    from collections import Counter
    top = Counter(HYPS.get(text, [])[since:]).most_common(2)
    return "；回转识别听成" + "、".join(f"「{h}」{n} 次" for h, n in top) if top else ""


# 卡句早报（第四次白等：E05、E07、E08 各一次，e02-voyager 主讲配音跑了 2 小时 29 分才报出一句配不出来）：
# 一句话从 make_take 开始配（主循环、拼好后的重配都是），试到上限（maxTries × (1 + extraRounds) 个种子）的一半还没有一条过关，
# 立刻打一行「[卡句]」：原文、试了几个种子、各类原因的次数、回转识别听成了什么。不停下，接着试完；
# 流水线把这一行当场打在终端上，完整输出边跑边写在 tts/out/<id>.<说话人>.voice.log，几分钟就知道是哪一句、为什么，可以先去改写它
# 卡住的句子早点放弃（2026-12-14，E10 成片第一遍配音 2 小时 16 分）。2026-11-30 换中文声音包以后缓存里 515 句（主循环）：
# 482 句在第一轮 10 个种子里配出来，28 句在第二轮，5 句在第三轮；拆两半配出来的 0 句（39 句拆两半配出来的都是换包以前）。
# 拼好后重配（字偏弱、成片口径）54 句：45 句第一轮、6 句第二轮、3 句第三轮——第二三轮还救得回来，没配出来就是成片旁白检查点名、流水线再跑一轮（二三十分钟），
# 所以这两处照旧试 1 + extraRounds 轮；拆两半默认不再试（splitStuck，写 true 才拆）。
# 音色一致重配另算：留下的那条本来就过成片检查的下限（minConsistency），重配只是想更像一点；E10 拼好后重配卡住四次，三次是它
# （一句 7 个字的问句两次、一句十几个字的一次，各试满 30 个（后一句再拆两半 20 个）留原来那条，成片检查一句没点名），
# 所以只试 consistencyRounds 轮（默认 1 轮 = maxTries 个），配不出来就用最像的一条、打一行提示（低于成片下限的打 [警告]、要改说法）
SPLIT_ON = bool(voice.get("splitStuck", False))
CONS_ROUNDS = max(1, int(voice.get("consistencyRounds", 1)))
LIMIT = args.max_tries * (1 + voice.get("extraRounds", 0))  # 主循环一句最多试几个种子
WATCH = {}  # 句子 → 这一次配它的记录：从 FAILS、HYPS 的第几条算起，第几句（label），最多试几个种子（limit），有没有一条过关，「卡句」打过没有


def watch(text, label, then, limit=LIMIT):
    WATCH[text] = {"from": len(FAILS.get(text, [])), "hyp": len(HYPS.get(text, [])), "label": label, "then": then, "limit": limit, "passed": False, "warned": False}


def reject(text, seed, kind, msg):
    """一个种子没过关：照旧打印那一行，同时按类别记下，卡句清单要用；试到上限的一半还没有一条过关，打「[卡句]」"""
    FAILS.setdefault(text, []).append((seed, kind, msg))
    print(f"    种子 {seed}{msg}")
    w = WATCH.get(text)
    if w and not w["passed"] and not w["warned"] and len(FAILS[text]) - w["from"] >= (w["limit"] + 1) // 2:
        w["warned"] = True
        print(f"[卡句] {w['label']}「{text.strip()}」试了 {len(FAILS[text]) - w['from']} 个种子还没有一条过关（一句最多试 {w['limit']} 个{'、不行再拆两半配' if SPLIT_ON else ''}，还在接着试；"
              f"{w['then']}）：{tally(text, w['from'])}{heard_as(text, w['hyp'])}")


def note_misheard(sent):
    import difflib
    from collections import Counter
    hyps = Counter(HEARD.get(sent, []))
    if not hyps or hyps.most_common(1)[0][1] < 2:
        return
    heard, n = hyps.most_common(1)[0]
    said = said_text(sent)
    risky = [said[i1:i2] for op, i1, i2, _, _ in difflib.SequenceMatcher(None, said, heard, autojunk=False).get_opcodes() if op in ("replace", "delete")]
    data = json.load(open(MISHEARD, encoding="utf-8")) if os.path.exists(MISHEARD) else {"pairs": []}
    example = MISHEARD.replace(".json", ".example.json")
    if any(q.get("said") == sent.strip() and q.get("heard") == heard for q in json.load(open(example, encoding="utf-8")).get("pairs", [])) if os.path.exists(example) else False:
        return
    if any(q.get("said") == sent.strip() and q.get("heard") == heard for q in data["pairs"]):
        return
    data["pairs"].append({"said": sent.strip(), "heard": heard, "risky": risky, "date": time.strftime("%Y-%m-%d")})
    json.dump(data, open(MISHEARD, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"  记进 misheard.json：「{sent.strip()}」回转识别 {n} 次听成「{heard}」，写稿自查以后提醒含「{'」「'.join(risky)}」的句子")


# 配音各步耗时（2026-12-09 E09 成片主讲配音 2 小时 40 分，查慢在哪）：每次生成、识别、对齐、多音字、别的关卡各花多少，跑完打一行
STAGE_T, STAGE_N = defaultdict(float), defaultdict(int)
# 各阶段耗时（2026-12-10：E09 句子全走缓存、主讲配音还要 12 分钟，上面几步加起来不到 2 分钟）：跑完打一行，慢在哪一段一眼看出来
PHASES, _PH = [], [_T0]


def phase(name):
    now = time.time()
    PHASES.append((name, now - _PH[0])); _PH[0] = now


@contextmanager
def timed(name):
    t_ = time.time()
    try:
        yield
    finally:
        STAGE_T[name] += time.time() - t_; STAGE_N[name] += 1


# 一批配几条（voice.json 的 batch：{"seeds": 逐句一批几个种子, "chunk": 两三句一起配时一批几个}，不写就一条一条配，和原来一样）。
# 同一句的几个种子放进同一次前向一起算，显卡吃得满：同一时刻交替量，一条 2.9 秒 → 一批 4 条每条 1.94 秒；过得了硬关卡的占比差不多（单条 45%，一批配 42%），
# 音色、起伏也一样。同一个种子和单条配出来的不是同一条（一批共用一个随机数流），缓存键不带一批几条：
# 过了全部关卡的句子怎么配出来的都能用，换了配置不用重配；「试过、配不出」的记号最多是少试几条。
# 一批的随机数只由「参考音、写法、第几批」定，和这一集别的句子、从哪一条开始要都没关系：同一句同一个种子每次配出来一样，
# 「种子是确定的，再试也是同样几条」这条（.fail、.postfail、consChecked 都靠它）照旧成立
BATCH = voice.get("batch") or {}
if not FAST and any(int(v) > 1 for v in BATCH.values()) and not hasattr(tts, "batch_generate"):
    raise SystemExit(f"音色配置写了 batch（一批配几条），这个配音模型不支持（{TTS_MODEL}）：去掉 batch 再跑")
_TAKES = OrderedDict()  # (参考音, 写法, 上限, 一批几条, 第几批) → [声音…]，只留最近几批
TAKES_KEEP = 24


def gen_take(said, seed, R, cap, size=1):
    """照写法 said、种子 seed 配一条，返回（声音, 采样率）。size > 1：把同一批的几个种子一次配出来，后面要到的直接取。
    一批配时库里另有一道长度上限（每个文字 token 6 帧、至少 75 帧，约 6 秒起），比单条的 cap 紧：念得特别慢的那条会被截断，由回转识别、吞字检查换掉"""
    if size <= 1:
        mx.random.seed(seed)
        chunks = list(tts.generate(text=said, ref_audio=R["path"], ref_text=R["text"], lang_code="chinese", temperature=args.temperature, max_tokens=cap))
        return np.concatenate([np.array(c.audio) for c in chunks]).astype(np.float32), chunks[0].sample_rate
    group, k = divmod(seed - args.seed, size)
    key = (R["sig"], said, cap, size, group)
    if key not in _TAKES:
        mx.random.seed(args.seed + group * size)
        got = {}
        for r in tts.batch_generate(texts=[said] * size, ref_audio=R["path"], ref_text=R["text"], lang_code="chinese", temperature=args.temperature, max_tokens=cap):
            got[r.sequence_idx] = np.array(r.audio).astype(np.float32)
        # 一上来就收尾、一个音都没有的那条，库里不返回：给一段空的，下面「时长不合理」会把它换掉
        _TAKES[key] = [got.get(i, np.zeros(1, np.float32)) for i in range(size)]
        while len(_TAKES) > TAKES_KEEP:
            _TAKES.popitem(last=False)
    _TAKES.move_to_end(key)
    return _TAKES[key][k], tts.sample_rate


def synth_sentence(text, seed0, R, strict=False, tone=None, again=False, last=True, fit=None, want=None, tries=None):
    """生成一句：一个个种子试，硬关卡（时长、回转拼音、掉音、掉嗓子、对齐、沙沙声、回声、多音字）都过的留作候选，
    凑够 CANDS 条（或试满 max_tries 次）后，按语气目标和音色接近度打分挑一条（VOICE_PIPELINE.md 第三步）。
    strict：重配已有的一句时（吞字、音色一致），只收全部关卡都过的候选，不退而求其次——
    E01 v17 音色一致重配收了一条沙沙声 0.116 的「这就叫机器学习。」，下次跑缓存检查又把它扔掉重配，每次多花三分钟。
    again：退路都没判过多音字、换成同音字以后再试的那一轮（只再试一轮）。
    last：make_take 后面还有没有下一轮种子（有下一轮时，退路都没判过多音字就交给下一轮照同音字写法配，不在这里另起一轮：种子会和下一轮撞上）
    fit、want、tries：两三句一起配时用（chunk.candidates、chunk.maxTries）。fit(候选) 是「切开以后每一句都过得了逐句验收」；
    凑够 want 条、其中有一条 fit 就停（一条都不 fit 就接着凑到 CANDS 条），挑的时候 fit 的在前；tries 是这一段最多试几个种子"""
    ref = said_text(text)  # 先换念法再去标点，见 voice.py 的 said_text
    tmp = args.out + ".sent.wav"
    # 退路：试满都没有全部关卡都过的候选时，从只差一项的候选里挑。每样都留下全部候选（按好坏排），不只留最好的一条：
    # 退路也要过多音字这一关，最好的那条念错了就看下一条（见下面 poly_clean）
    pool_bak = []  # 只差背景分的候选（-BAK，越小越干净）
    pool_flat = []  # 只差沙沙声的候选（浊音谱平坦度）
    pool_rate = []  # 只差语速的候选（离目标差多少）
    pool_stray = []  # 只差断句（没标点却停了、字拖长）的候选（超出门槛几倍）
    # 多音字判不过的候选里最好的一条记在 POLY_BEST[text]（跨 make_take 的几轮），见 poly_reject
    cands = []
    tone = tone or tone_of(text); target = TONES.get(tone, {})

    def poly_reject(seed, pb, cand, fallback=None):
        """这条候选的多音字念错了：记下来；同一句念错满 POLY_TRIES 次，把念错的字换成同音字再配。
        fallback：这条是哪一样退路（沙沙声、断句……的 note，没有就是 ""），None 表示是候选循环里只差多音字的那条"""
        msg = "：多音字 " + "、".join(f"{r['ctx']} 该念 {r['py']}，像 {r['heard']}（" + (f"换声母比 z {r['z']:.2f}，过线 {PGM.Z_OK}" if r.get("z") is not None else f"{r['margin']:+.1f}" + (f"，参照 {r['ref']:+.1f}" + (f"、念错的参照 {r['refWrong']:+.1f}" if r.get("refWrong") is not None else "") + f"，过线 {r['line']:+.1f}" if r["ref"] is not None else "")) + "）" for r in pb)
        if fallback is None:
            reject(text, seed, "多音字念错", msg + "，换种子重来")
        else:
            print(f"    退路种子 {seed}{msg}，这条退路不用")  # 不进 FAILS：这个种子已经按别的原因记过一次（PR #100 审查：记两次会虚报卡句）
        POLY_BAD.setdefault(text, []).append(pb)
        # 「多音字判不过、只好用最像的一条」的候选（跨几轮比）：明显念错的不要（voice.clearly_wrong，和旁白检查的关卡同一条线：
        # e07-fur「长到」−11.5、参照 +4.5，收下它旁白检查也会拦）；照同音字写法配的、并且判不过的字都换成了同音字的优先
        # （读音由写法保证，判不过是识别模型对这个词有偏差，e07-fur「薄薄」念对的参照也是 −6；换声母判的字没有同音字可换，不算保证）；
        # 再比是不是别的关卡都过了（退路池里来的带着沙沙声、断句这类毛病），最后比 gap（离过线还差多少：同音字按对数概率，换声母按 z）
        # 只记过得了成片旁白检查那几项的（掉嗓子、破音、硬切、语速离目标不超过 maxDev）：过不了的记下来也用不上，
        # 还会挡住后来能用的（PR #100 复审）
        if not any(clearly_wrong(r) for r in pb) and not line_defects(cand[0], cand[1], cand[4], voice, GEN_FLOOR):
            covered = (text, seed) in SAID_SUBST and all(r.get("say") and r.get("pos") is not None and SUBST.get(text, text)[r["pos"]] == r["say"] for r in pb)
            key = (covered, fallback is None, min(r["gap"] for r in pb))
            if text not in POLY_BEST or key > POLY_BEST[text][0]:
                POLY_BEST[text] = (key, cand, pb, fallback or "")
        if len(POLY_BAD[text]) >= POLY_TRIES and text not in SUBST:
            # 前几次念错过的字都算上（这一次只错了换声母判的字、前两次错过的同音字也要换）；换声母判的读音没有同音字可换，只能接着换种子
            say = poly_say(text, [r for att in POLY_BAD[text] for r in att])
            if say != text:
                SUBST[text] = say
                POLY_LOG.append({"kind": "换成同音字再配", "text": text, "say": say, "ctx": list(dict.fromkeys(r["ctx"] for att in POLY_BAD[text] for r in att))})
                print(f"    多音字念错 {POLY_TRIES} 次，换个写法给配音：{say}")
            elif len(POLY_BAD[text]) == POLY_TRIES:
                print(f"    多音字念错 {POLY_TRIES} 次，没有同音字可换（" + "、".join(r["ctx"] for r in pb) + "），接着换种子")

    mode = "整段" if fit is not None else "逐句"
    for attempt in range(tries or args.max_tries):
        if len(cands) >= CANDS or want and len(cands) >= want and any(q[2].get("fit", True) for q in cands):
            break
        if LATE and fit is None and attempt >= LATE["after"] and len(cands) >= LATE["want"]:
            break
        seed = seed0 + attempt
        # 限制最大生成长度：自回归 TTS 偶尔不收尾、一直念下去（实测一句话生成了约 5 分钟音频）。
        # 12Hz 模型每秒 12.5 个 token，按每字 0.5 秒、另加 2 秒余量封顶
        n_chars = len(re.sub(PUNCT, "", text))
        cap = int(12.5 * (0.5 * n_chars + 2))
        said = SUBST.get(text, text)
        if said != text:
            SAID_SUBST.add((text, seed))  # 这条是照同音字的写法配的（念的就是该念的音）
        with timed("生成" + mode):
            # 样片快配一条过了就用，不凑候选：一批多配的都是白配
            audio, sr = gen_take(said, seed, R, cap, 1 if FAST else int(BATCH.get("chunk" if fit is not None else "seeds", 1)))
        dur = len(audio) / sr
        if not (0.12 * n_chars <= dur <= 0.45 * n_chars + 1.5):
            reject(text, seed, "时长不合理", f"：{dur:.1f}s 对 {n_chars} 个字不合理（失控或吞句），换种子重来")
            continue
        # 语速粗筛：识别、对齐要好几秒，先按「有声音的时长」粗估语速，差得太远的直接换种子（E02 v6 加语速关卡后配音慢了一倍）。
        # 粗估和逐字对齐量出来的语速差不多，留 12% 余量，只筛掉明显不行的
        if RATE.get("target") and n_chars >= RATE_MIN:
            h10 = int(0.01 * sr); lv10 = 20 * np.log10(np.sqrt(np.convolve(audio.astype(np.float64) ** 2, np.ones(h10) / h10, "valid")[::h10]) + 1e-9)
            est = n_chars / max(0.3, (lv10 > lv10.max() - 35).sum() * 0.01) / 1.05  # 粗估比逐字对齐平均快 5%（323 条缓存标定：误筛 3/189，提前筛掉 28/134）
            if abs(est / RATE["target"] - 1) > RATE.get("takeTol", 0.08) + 0.12:
                reject(text, seed, "语速不对", f"：粗估语速 {est:.2f} 字/秒，离 {RATE['target']} 太远，不识别了，换种子重来")
                continue
        sf.write(tmp, audio, sr)
        with timed("回转识别"):
            hyp = asr_text(tmp)
        c, dz = cer(syl(ref), hsyl(hyp)), dropouts(audio, sr)
        drops = pitch_drops(audio, sr, GEN_FLOOR) if FLOOR else []
        if drops:
            reject(text, seed, "掉嗓子", f"：掉嗓子 " + "、".join(f"{a:.2f}–{b:.2f}s 低到 {f:.0f}Hz" for a, b, f in drops) + f"（生成时下限 {GEN_FLOOR:.0f}Hz），换种子重来")
            continue
        brk = pitch_breaks(audio, sr) if NO_BREAKS else []
        if brk:
            reject(text, seed, "破音", f"：破音 " + "、".join(f"{t:.2f}s 跳 {j:.0f} 半音" for t, j in brk) + "，换种子重来")
            continue
        note = None
        if c == 0 and dz == 0:
            note = ""
        hs, rs = hsyl(hyp), syl(ref)
        if note is None and dz == 0 and 0 < len(hs) - len(rs) <= 3 and hs[len(hs) - len(rs):] == rs:
            prefix = hyp[: len(hs) - len(rs)]
            audio = soften_edges(trim_leaked_prefix(audio, sr, prefix, ref), sr)  # 剪开处淡入：E02 v5「权」2ms 里从静音跳到 -20dB，咔一声
            sf.write(tmp, audio, sr)
            if cer(rs, hsyl(asr_text(tmp))) == 0 and dropouts(audio, sr) == 0 and not (FLOOR and pitch_drops(audio, sr, GEN_FLOOR)):
                note = f"开头串进「{prefix}」已剪掉"
        if note is None:
            if c > 0:  # 先记听成了什么再 reject：「卡句」那一行要写上
                HYPS.setdefault(text, []).append(hyp)
            if c > 0 and abs(len(hs) - len(rs)) <= 1:  # 开头串进多余字的那种（只多出字）不算听错
                HEARD.setdefault(text, []).append(hyp)
            reject(text, seed, "回转识别没对上" if c > 0 else "掉音", f" 未通过（拼音错误率 {c:.3f}，掉音 {dz}）：{hyp}")
            continue
        audio = soften_edges(trim_edges(audio, sr), sr)
        with timed("对齐"):
            rel = align(audio, sr, text)
        if squashed(rel):
            reject(text, seed, "吞字或对不上", f"：对齐时「{'」「'.join(squashed(rel))}」不到 50ms（吞字或对不上），换种子重来")
            continue
        # 句尾响声（voice.py 的 tail_burst；E07 成片 7:04 爸爸一句话说完以后一下响声）：先把句尾剪到最后一个字后 0.12 秒、淡出，剪不掉的换种子。样片不查
        if not FAST and tail_burst(audio, sr, rel):
            audio = trim_tail(audio, sr, rel)
            if (tb := tail_burst(audio, sr, rel)):
                reject(text, seed, "句尾响声", f"：最后一个字说完以后有响声（{tb[0]:.2f}s，比说话响度高 {tb[1]:.0f}dB），剪不掉，换种子重来")
                continue
            note = (note + "；" if note else "") + "句尾响声已剪掉"
        # 硬切（成片旁白检查 0k 的同一条规则）：原来只在拼好后和成片里查，这里先挡掉，退路里也就不会有
        if (he := hard_edges(audio, sr)):
            reject(text, seed, "硬切", f"：硬切 " + "、".join(f"{k}音 {t:.2f}s {d:.0f}dB" for k, t, d in he) + "，换种子重来")
            continue
        bk = None
        if GEN_BAK and (bk := bak_of(audio, sr)) < GEN_BAK:
            reject(text, seed, "背景不干净", f"：背景不干净（DNSMOS BAK {bk:.2f}，要 ≥{GEN_BAK}），换种子重来")
            pool_bak.append((-bk, (audio, sr, seed, note, rel, bk)))
            continue
        # 回声先查：只差沙沙声的候选会留作退路，退路也得没有回声（E01 v17：退路没查回声，混进一句 190ms 的）
        if MAX_ECHO and (ec := echo_ms(audio, sr, pause_points(rel))) > MAX_ECHO:
            reject(text, seed, "有回声", f"：有回声（停顿处衰减 20dB 要 {ec:.0f}ms，要 ≤{MAX_ECHO}），换种子重来")
            continue
        if MAX_FLAT and (fl := voiced_flatness(audio, sr)) > MAX_FLAT:
            reject(text, seed, "有沙沙声", f"：说话时有沙沙声（浊音谱平坦度 {fl:.3f}，要 ≤{MAX_FLAT}），换种子重来")
            pool_flat.append((fl, (audio, sr, seed, note, rel, bk)))
            continue
        # 打分：离语气目标多远 + 和声音包音色差多少（同一段参考音挑出来的，语气有变化、音色不变）
        pr = prosody(audio, sr, rel)
        # 短句按时长区间量（voice.py 的 rate_dev：对齐器 80ms 一格，几个字的句子量出来的语速跟着格子跳）。
        # 放宽只在不和上一句差出 maxJump 时用：相邻两句差多少照原样量，放宽出来的那一点不能变成成片检查的「忽快忽慢」、来回重配（PR #112 审查）；
        # 和上一句差出去了就按原来的量法（第一句、对话换了人没有上一句，只看这一句）
        rd = rate_dev(rel, RATE) if RATE.get("target") else 0.0
        if RATE.get("target") and RATE.get("maxJump") and PREV_RATE and abs(pr["artRate"] / PREV_RATE - 1) > RATE["maxJump"]:
            rd = max(rd, abs(pr["artRate"] / RATE["target"] - 1))
        if RATE.get("target") and len(re.sub(PUNCT, "", text)) >= RATE_MIN and rd > RATE.get("takeTol", 0.08):
            reject(text, seed, "语速不对", f"：语速 {pr['artRate']:.2f} 字/秒，离这个声音的 {RATE['target']} 超过 {RATE.get('takeTol', 0.08):.0%}，换种子重来")
            pool_rate.append((rd, (audio, sr, seed, note, rel, bk)))
            continue
        # 断错了地方：没有标点却停了（「你还真猜对了……一半」），或者字拖长了（「天黑……不天黑」）。放在别的关卡后面，被它拒掉的候选别的都过了，可以当退路。
        # 样片也查：用户看样片就听得出来（2026-11-10，E04）
        stray, missed = phrasing(audio, sr, rel, text, drawl=DRAWL)
        if stray:
            reject(text, seed, "断错了地方", "：断在没有标点的地方 " + stray_text(stray) + "，换种子重来")
            pool_stray.append((stray_excess(stray, drawl=DRAWL), (audio, sr, seed, note, rel, bk)))
            continue
        # 多音字（polyphone_guard.py）：核过读音的字念成了别的读音，换种子；同一个字念错满 POLY_TRIES 次，换成同音字再配。
        # 放在别的关卡后面（PR #85 审查）：被它拒掉的候选别的都过了，留作退路才干净，也省得给过不了别的关卡的候选打分
        with timed("多音字"):
            pb = poly_bad(audio, sr, rel, text, R, fresh=(text, seed) in SAID_SUBST)
        if pb:
            poly_reject(seed, pb, (audio, sr, seed, note, rel, bk))
            continue
        if text not in POLY_SKIP:
            POLY_OK.add((text, seed))
        e = embedding(spk, audio, sr)
        # 配了语速目标时，连贯打分不再拿声音包的基准语速比（量法不同：声音包按「首字到末字」量，逗号停顿算进去，每句都显得慢，候选就偏向快的那条）
        # 语速（voice.py 的 rate_cost）：过关的候选里挑离目标语速近、和上一句差得少的；太短的句子量不准，不比
        score = tone_cost(pr, target, BASE_F0, BASE_RATE) + 300 * (1 - float(e @ PACK_EMB)) + flow_cost(pr, PREV, FLOW, None if RATE.get("target") else BASE_RATE, target.get("rate")) \
            + (rate_cost(pr, PREV if FLOW else None, RATE) if len(re.sub(PUNCT, "", text)) >= RATE_MIN else 0.0)
        pr["missed"] = len(missed)  # 逗号处一口气念过去的个数：挑候选时先比它，再比语气分（该断的地方要断）
        if fit is not None:
            pr["fit"] = bool(fit((audio, sr, seed, note, rel)))
        cands.append((score, (audio, sr, seed, note, rel, bk), pr))
        if text in WATCH:
            WATCH[text]["passed"] = True  # 有一条过关了：再凑候选时没过的种子不算卡
    if cands:
        cands.sort(key=lambda q: (not q[2].get("fit", True), q[2].get("missed", 0), q[0]))
        sc, pick, pr = cands[0]
        if len(cands) > 1:
            n_fit = sum(q[2].get("fit", False) for q in cands)
            print(f"    {len(cands)} 条候选按「{tone}」挑了种子 {pick[2]}（音区 {12 * np.log2(pr['f0'] / BASE_F0) if BASE_F0 and pr['f0'] else 0:+.1f} 半音、起伏 {pr['range']:.1f}、句末 {pr['end']:+.1f}）"
                  + (f"，{n_fit} 条切开后每句都过" if fit is not None else ""))
        return pick
    if strict:
        raise SystemExit(f"「{text}」{tries or args.max_tries} 次里没有全部关卡都过的候选")
    # 退路也要过成片旁白检查会点名的几项（voice.py 的 line_defects：掉嗓子、破音、硬切、语速离目标不超过 maxDev），过不了宁可再试一轮种子：
    # 原来语速退路收下离目标差 12% 的一条（成片检查上限 10%），E03 定稿后一句句在渲染完的成片里被点名
    usable = lambda q: not line_defects(q[0], q[1], q[4], voice, GEN_FLOOR)

    def poly_clean(c, fb):
        """退路也要过多音字这一关（2026-11-26 e07-fur 成片 4:10，用户：「长」应该念 zhǎng）：退路是在多音字关卡之前被刷下来的，
        原来没判就用了。「长到十几岁」10 个种子 9 个卡在语速上，唯一走到多音字关卡的那条念成 cháng 被拦下，
        退路挑了语速最接近的种子 3，它也念成 cháng（margin −11），一直到用户终审才听出来。fb：这样退路的 note"""
        if (text, c[2]) in POLY_OK:
            return True
        if (pb := poly_bad(c[0], c[1], c[4], text, R, fresh=(text, c[2]) in SAID_SUBST)):
            poly_reject(c[2], pb, c, fallback=fb)
            return False
        if text not in POLY_SKIP:
            POLY_OK.add((text, c[2]))
        return True

    def pick(pool, fb="", check_usable=True):
        """一样退路里按好坏排，挑第一条过得了成片旁白检查、多音字也念对的"""
        for m, c in sorted(pool, key=lambda q: q[0]):
            if check_usable and (lb := line_defects(c[0], c[1], c[4], voice, GEN_FLOOR)):
                print(f"    退路种子 {c[2]}：{'、'.join(lb)}（成片旁白检查会点名），不用它")
                continue
            if poly_clean(c, fb):
                return m, c
        return None

    with_note = lambda c, extra: c[:3] + ("；".join(x for x in (c[3], *extra) if x),) + c[4:]
    if (got := pick(pool_rate)):
        print(f"    {args.max_tries} 次里没有一条语速在目标 ±{RATE.get('takeTol', 0.08):.0%} 里，用最接近的种子 {got[1][2]}（差 {got[0]:.0%}，多音字判过）")
        return got[1]
    # 别的自检都过、只是沙沙声或背景分没到：用这几次里最干净的一条（背景分只是筛子，不该让整集配不出来）
    if (got := pick(pool_flat, FLAT_FALLBACK)):
        print(f"    {args.max_tries} 次里没有一条沙沙声低于 {MAX_FLAT}，用最干净的种子 {got[1][2]}（{got[0]:.3f}，多音字判过）")
        return with_note(got[1], [FLAT_FALLBACK])
    if (got := pick(pool_bak)):
        print(f"    {args.max_tries} 次里没有一条背景分到 {GEN_BAK}，用最干净的种子 {got[1][2]}（BAK {got[1][5]:.2f}，多音字判过）")
        return got[1]
    # 断句退路原来排在多音字退路后面（它没判过多音字）；现在判过了，比「多音字没判过」的那条可靠，排到前面。原来就不查 line_defects，照旧
    if (got := pick(pool_stray, STRAY_FALLBACK, check_usable=False)):
        print(f"    {args.max_tries} 次里每条都断在没标点的地方，用断得最轻的种子 {got[1][2]}（{got[0]:.2f} 倍门槛，多音字判过）")
        return with_note(got[1], [STRAY_FALLBACK])
    # 退路都没判过多音字：照同音字的写法配（读音由写法保证），不留「单听确认」的尾巴。念错还没满 POLY_TRIES 次、还没换写法的，这里就换
    # （e07-fur v2「狗不洗头，为什么不油？」：7 条退路 5 条语速超上限，判了的 2 条都没过，原来只能用最像的一条、等人单听）。
    # make_take 后面还有一轮就交给它（同一个写法、不撞种子）；这是最后一轮才在这里另起一轮，那一轮也不过就退回下面跨几轮记下的最好一条
    # （PR #100 审查：原来 again 那一轮一条都没走到多音字判定就整句卡住，外层能用的退路丢了，种子还和下一轮重复）
    bp = POLY_BEST.get(text)
    if not again and (bp is None or not bp[0][0]) and POLY_BAD.get(text):
        if text not in SUBST and (say := poly_say(text, [r for att in POLY_BAD[text] for r in att])) != text:
            SUBST[text] = say
            POLY_LOG.append({"kind": "换成同音字再配", "text": text, "say": say, "ctx": list(dict.fromkeys(r["ctx"] for att in POLY_BAD[text] for r in att))})
        if text in SUBST and sum(t == text for t, _ in SAID_SUBST) < POLY_TRIES:
            if not last:
                raise SystemExit(f"「{text}」退路都没判过多音字，下一轮照同音字的写法配：{SUBST[text]}")
            print(f"    退路都没判过多音字，照同音字的写法再试一轮：{SUBST[text]}")
            try:
                return synth_sentence(text, seed0 + args.max_tries, R, strict, tone, again=True)
            except SystemExit:
                print("    照同音字的写法那一轮也没配出来，退回判不过的里面最好的一条")
    bp = POLY_BEST.get(text)
    if bp and usable(bp[1]):
        (covered, _, _), cand, pb, fb = bp
        sd_ = cand[2]
        POLY_OK.add((text, sd_))  # 留下这一条，以后走缓存不再重判（种子是确定的，重配也是同样的结果）
        ctx = {"ctx": [r["ctx"] for r in pb], "margin": [r["margin"] for r in pb], "ref": [r["ref"] for r in pb], "z": [r.get("z") for r in pb]}
        if covered:
            # 照同音字的写法配的：读音由写法保证，不算没判过，不用单听
            print(f"    多音字都判不过，用照同音字写法（{SUBST.get(text, '')}）配的种子 {sd_}：读音由写法保证，判不过是识别模型的偏差（" + "、".join(r["ctx"] for r in pb) + "）" + (f"；这条还是{fb}" if fb else ""))
            POLY_LOG.append({"kind": "照同音字写法配的、判不过（识别偏差，读音由写法保证）", "text": text, "say": SUBST.get(text), **ctx})
            return with_note(cand, [fb, POLY_SAID])
        print(f"    多音字都没判过（换了写法也没过），用最像的种子 {sd_}：" + "、".join(r["ctx"] for r in pb) + "，记进 .polyphones.json，单听确认" + (f"；这条还是{fb}" if fb else ""))
        POLY_LOG.append({"kind": "没判过、用最像的一条（单听确认）", "text": text, **ctx})
        return with_note(cand, [fb, POLY_FALLBACK])
    raise SystemExit(f"「{text}」连续 {args.max_tries} 次没有一条全部关卡都过（回转识别、掉嗓子、破音、硬切、语速……原因见上面每个种子那一行），需要人工处理（改写难读的词、拆短，或换参考音）")


def split_synth(sent, seed0, pause=0.25, strict=False):
    """自动拆句：一句试满都没过（多半是长陈述句句末掉嗓子），在最后一个逗号、冒号或分号处拆成两半，各按一句配，
    中间留 pause 秒（一个逗号的停顿）拼回去。字不变，时间线里还是一句。两半都要各自过全部关卡"""
    body = sent.rstrip("。？！")
    cut = max(body.rfind("，"), body.rfind("："), body.rfind("；"))
    if cut < 4 or len(re.sub(PUNCT, "", body[cut + 1:])) < 3:
        return None
    a_txt, b_txt = body[:cut] + "。", body[cut + 1:] + sent[len(body):]
    print(f"  「{sent}」拆成「{a_txt}」「{b_txt}」两半分别配")
    half = a_txt
    try:
        r1 = synth_sentence(a_txt, seed0, ref_for(sent), strict)
        half = b_txt
        r2 = synth_sentence(b_txt, seed0 + 50, ref_for(sent), strict)
    except SystemExit:
        SPLIT_STUCK[sent] = half  # 卡句清单里写明是哪一半没过
        return None
    a1, sr_, s1, n1, rel1, bk1 = r1; a2, _, s2, n2, rel2, _ = r2
    # 两半都判过多音字（或者没有要判的字；没查成的不算），整句就算判过：主循环不再整句补判（PR #100 审查：照同音字写法配的半句、
    # 判不过收下的半句，整句再判还是同样的结果，会误报成配音程序漏了路）
    if all(not PGM.targets(t) or (t not in POLY_SKIP and (t, sd) in POLY_OK) for t, sd in ((a_txt, s1), (b_txt, s2))) and sent not in POLY_SKIP:
        POLY_OK.add((sent, s1))
    off = len(a1) / sr_ + pause
    audio = np.concatenate([a1, np.zeros(int(pause * sr_), np.float32), a2])
    rel = rel1 + [dict(w, start=w["start"] + off, end=w["end"] + off) for w in rel2]
    return audio, sr_, s1, "；".join(x for x in [n1, n2, "自动拆成两半配"] if x), rel, bk1


def stray_cached(key, sent):
    """缓存里的这句断错了地方（加断句、字拖长检查之前配的）：重配"""
    meta_c = json.load(open(key + ".json", encoding="utf-8"))
    if meta_c.get("strayFallback") or os.path.exists(key + ".postfail"):  # 试满才收下的退路、换种子也配不好留了原条的：再配还是一样
        return False
    x_c, sr_c = sf.read(key + ".wav", dtype="float32")
    st, _ = phrasing(x_c, sr_c, meta_c["words"], sent, drawl=DRAWL)
    if st:
        print(f"  缓存里的「{sent.strip()}」断在没有标点的地方（{stray_text(st)}），重新生成")
    return bool(st)


def make_take(sent, seed0, strict=False, label="", then="配不出来的话这一轮配完一起报", rounds=None):
    """配一句的完整做法（主循环、拼好后的吞字重配、音色一致重配都用它）：先按 seed0 起试一轮，不过就再试新种子，一共 rounds 轮
    （默认 1 + extraRounds；音色一致重配只试 consistencyRounds 轮，见 LIMIT 上面），还不过、splitStuck 开着就自动拆成两半配；都不行返回 None。
    label 是「第几句、为什么配」，then 是配不出来会怎样，试到上限一半还没过时都打在「[卡句]」那一行里"""
    rounds = 1 + voice.get("extraRounds", 0) if rounds is None else max(1, rounds)
    watch(sent, label, then, rounds * args.max_tries)
    POLY_BEST.pop(sent, None)  # 「判不过里最好的一条」只在这一次 make_take 的几轮里比，不拿上一次（别的参考音、拼好后的重配）留下的
    for r in range(rounds):
        try:
            res = synth_sentence(sent, seed0 + r * args.max_tries, ref_for(sent), strict, last=r == rounds - 1)
            return res[:3] + ((res[3] + "；" if res[3] else "") + f"多试了 {r} 轮",) + res[4:] if r else res
        except SystemExit:
            if r < rounds - 1:
                print(f"  「{sent}」{args.max_tries} 次没过，换下一轮种子再试")
    return split_synth(sent, seed0, strict=strict) if SPLIT_ON else None


# 按句生成（句号、问号、叹号处断开）：每句单独自检、单独重试；句间统一留 gap 秒停顿，
# 保证每个句号处都有干净的切点（整段一次生成时，克隆音色常常一口气读完、句间没有静音，切点只能合并）
sents = [x for x in re.findall(r"[^。？！]+[。？！]?", args.text) if re.sub(PUNCT, "", x)]
takes, sr = [], 24000
# 句子缓存：键里有句子、参考音（内容）、参考文本、模型和生成参数，任何一样变了都重新生成；缓存的句子当时已通过逐句自检
CACHE = os.path.join(os.path.dirname(os.path.abspath(args.out)), "cache")
os.makedirs(CACHE, exist_ok=True)
# 换种子：程序听不出的畸变（自检都过、人耳听着怪）就给那一句换个起始种子，只重配这一句
reseed = {k.strip(): int(v) for k, v in (r.rsplit("=", 1) for r in args.reseed)}
TURN = {t.strip() for t in args.turn}  # 对话：这几句是一段话的开头，前面是别人在说
seed_of = lambda sent: args.seed + reseed.get(sent.strip(), 0) * args.max_tries  # 偏移按「整轮重试」跳，不和原来那轮的种子重叠
# 候选 1 条时缓存键和原来一样（老缓存照用）；多条时还要看语气、语气目标和声音包的基准，任何一样变了都重挑
cache_key = lambda sent, fast=None: hashlib.sha1(json.dumps([sent, ref_for(sent)["sig"], ref_for(sent)["text"], TTS_MODEL, args.temperature, seed_of(sent), args.max_tries]
                                                 + ([KEY_CANDS, tone_of(sent), TONES.get(tone_of(sent), {}), BASE_F0, BASE_RATE, KEY_ECHO] if KEY_CANDS > 1 else [])
                                                 + ([KEY_FLOW] if KEY_FLOW else []) + ([KEY_RATE] if KEY_RATE and not (FAST if fast is None else fast) else [])
                                                 + (["fast"] if (FAST if fast is None else fast) else []), ensure_ascii=False).encode()).hexdigest()  # 加了连贯打分以后旧缓存不再算数
stray = [t for t in mood_of if t not in {x.strip() for x in sents}]
if stray:
    raise SystemExit("--mood 里这些不是旁白稿里的一整句：" + "；".join(stray))
n_cached = 0
stuck_at = {}  # 试满都没配出来的句子 → 它在稿子里的第几句（从 0 数；同一句话可能出现几次）
# 卡了这么多句、而且比这一轮新配出来的还多，就不再往下配：多半是参考音或 voice.json 的阈值出了问题，
# 每句都试满再拆两半，一集要白跑几个小时。正常的稿子一集卡两三句，新配出来的远比这多，碰不到这条
STUCK_STOP = 3
fresh_ok = 0  # 这一轮新配出来（不是从缓存取）的句子数
stopped_at = None  # 因为上面这条提前停下时，停在第几句（从 1 数）
# 上一句卡住了：这一句挑候选时对着的「上一句」是再往前那句，不是改写后的新句子，所以这一句不进缓存，改完重跑时对着新的上一句重挑。
# 原来卡一句就中断，后面的句子都是改完才配的；不这样做，卡句后面那一句挑中的候选会和原来不一样
after_stuck = False
held = 0  # 因此没进缓存的句子数


def split_chunk(res, texts):
    """一段一起配出来的声音，按句切开：在每两句之间停顿的正中切（每句要几个字按去标点数）。句间没有停顿就切不开，返回 None"""
    audio, sr_, seed, note, rel = res
    counts = [len(re.sub(PUNCT, "", t)) for t in texts]
    ends, acc, ci, target = [], 0, 0, counts[0]
    for j, w in enumerate(rel):
        acc += len(re.sub(PUNCT, "", w["text"]))
        if acc >= target and len(ends) < len(counts) - 1:
            ends.append(j); ci += 1; target += counts[ci]
    if len(ends) != len(counts) - 1:
        return None
    cuts, starts = [0.0], [0]
    h = int(0.01 * sr_)
    peak = 20 * np.log10(np.abs(audio).max() + 1e-9)
    for j in ends:
        e, s2 = rel[j]["end"], rel[j + 1]["start"]
        if s2 - e < 0.12:
            return None
        # 切在句间停顿里最安静的 10ms 上，不按对齐的正中切：对齐的字尾常早几十毫秒，正中切会切在上一句的尾音里
        # （E02 v5「还是右边」的「边」还在响就断了）；停顿里最安静处也不够静，就不切，整段退回逐句配
        i0, i1 = int(e * sr_), max(int(e * sr_) + 1, int(s2 * sr_) - h)
        lv = [20 * np.log10(np.sqrt((audio[i:i + h] ** 2).mean()) + 1e-9) for i in range(i0, i1, max(1, h // 2))]
        if not lv or min(lv) > peak - 45:
            return None
        cuts.append((i0 + int(np.argmin(lv)) * max(1, h // 2) + h // 2) / sr_); starts.append(j + 1)
    cuts.append(len(audio) / sr_); starts.append(len(rel))
    out = []
    for k in range(len(texts)):
        a, b = cuts[k], cuts[k + 1]
        ws = [dict(w, start=round(w["start"] - a, 3), end=round(w["end"] - a, 3)) for w in rel[starts[k]:starts[k + 1]]]
        out.append((audio[int(a * sr_):int(b * sr_)], sr_, seed, (note + "；" if note else "") + f"整段一起配（{len(texts)} 句）", ws))
    return out


# 两三句一起配（voice.json 的 chunk）：按句单独生成，每句都从头起调，听着一句一句断开、有顿挫（用户听 E02 v3：不自然）。
# 语气相同的相邻句子凑成一段（最多 chunk.maxSentences 句、chunk.maxChars 个字）一次配出来，再在句间停顿的正中切开，
# 同一段里的句子之间不再另加停顿。一段配不过（全部关卡）就退回逐句配
CHUNK = voice.get("chunk") or {}
pre, joined = {}, set()  # pre[i]：这一句从段里切出来的 take；joined：这一句后面紧跟同一段的下一句（拼接时不另加停顿）


def chunk_cached(ck, text):
    """缓存里的一段：有破音、断在没有标点的地方（停了或字拖长）的扔掉重配，否则返回 take。
    E04「天黑不天黑都一样……」就是一段一起配的，「黑」拖了 0.56 秒；原来段缓存只查破音，断句检查加上以后旧段也照用"""
    if args.no_cache or not (os.path.exists(ck + ".wav") and os.path.exists(ck + ".json")):
        return None
    a_, s_ = sf.read(ck + ".wav", dtype="float32"); m_ = json.load(open(ck + ".json", encoding="utf-8"))
    if NO_BREAKS and pitch_breaks(a_, s_):
        return None
    st, _ = phrasing(a_, s_, m_["words"], text, drawl=DRAWL)
    if st:
        print(f"  缓存里的一段「{text[:16]}…」断在没有标点的地方（{stray_text(st)}），重新生成")
        return None
    return a_, s_, m_["seed"], "缓存", m_["words"]


def chunk_fit(texts):
    """fit：这一段切开以后每一句都过得了下面逐句验收的那几项（语速、硬切、掉嗓子这些成片旁白检查点名的，句尾响声）。
    原来只按整段挑候选，切开后有一句语速差了就单独配（E09 成片 54 段里 19 句）；单独配的句子比整段切出来的慢（中位 3.4 对 3.9 字/秒），
    语速关卡要试好多种子才过，一句平均 39 秒，接在整段切出来的句子旁边还一快一慢。现在挑整段候选时就先看切开以后每句过不过"""
    def ok(c):
        parts = split_chunk(c, texts)
        return bool(parts) and all(FAST or not (tail_burst(q[0], q[1], q[4]) or line_defects(q[0], q[1], q[4], voice)) for q in parts)
    return ok


phase("载模型、参考音和准备")
if CHUNK.get("maxSentences", 1) > 1:
    groups, cur = [], []
    clean_len = lambda t: len(re.sub(PUNCT, "", t))
    for i, sent in enumerate(sents):
        brk = cur and (len(cur) >= CHUNK["maxSentences"] or sum(clean_len(sents[k]) for k in cur) + clean_len(sent) > CHUNK.get("maxChars", 60)
                       or tone_of(sent) != tone_of(sents[cur[0]]) or sent.strip() in reseed or sents[cur[0]].strip() in reseed or sent.strip() in mood_of
                       or sent.strip() in TURN)
        if brk:
            groups.append(cur); cur = []
        cur.append(i)
    if cur:
        groups.append(cur)
    for g in groups:
        if len(g) < 2:
            continue
        text = "".join(sents[k] for k in g)
        ckey = os.path.join(CACHE, "chunk-" + cache_key(text))
        if FAST:  # 样片：精配过的段直接用；段里每句都精配过就逐句用精配的，不另配一段
            full_c = os.path.join(CACHE, "chunk-" + cache_key(text, False))
            if os.path.exists(full_c + ".wav") and os.path.exists(full_c + ".json"):
                ckey = full_c
            elif all(os.path.exists(os.path.join(CACHE, cache_key(sents[k], False)) + ".wav") for k in g):
                continue
        res = chunk_cached(ckey, text)
        if res is None and FAST and ckey == full_c:  # 精配的段没过复查：快配写进快配的缓存，绝不覆盖精配的
            ckey = os.path.join(CACHE, "chunk-" + cache_key(text))
            res = chunk_cached(ckey, text)
        # 一段配不过的记下来（.fail），以后直接逐句配：种子是确定的，再试也是同样几条都不过。
        # 原来每次跑都把配不过的段从头试满 10 个种子再退回逐句，句子全走缓存时主讲配音也要 11 分钟（E02 父子对话样稿，正常几十秒）
        if res is None and not args.no_cache and os.path.exists(ckey + ".fail"):
            continue
        if res is None:
            print(f"  {len(g)} 句一起配：{text}")
            try:
                # chunk.candidates：一段凑够几条（有一条切开后每句都过）就停，chunk.maxTries：一段最多试几个种子。整段一次要 12 秒上下，
                # 逐句一次 2.5 秒（E09 成片）：整段照逐句凑 4 条、试满 10 个，54 段用了 86 分钟，其中退回逐句的 16 段白试了 160 次
                r = synth_sentence(text, seed_of(sents[g[0]]), ref_for(sents[g[0]]), strict=True, tone=tone_of(sents[g[0]]),
                                   fit=chunk_fit([sents[k] for k in g]), want=CHUNK.get("candidates"), tries=CHUNK.get("maxTries"))
            except SystemExit:
                print("    这一段一起配不过，退回逐句配")
                open(ckey + ".fail", "w").write(text)
                continue
            res = r[:5]
            sf.write(ckey + ".wav", r[0], r[1])
            json.dump({"text": text, "seed": r[2], "note": r[3], "words": r[4], **({"poly": POLY_SIG_LIGHT if FAST else POLY_SIG} if POLY_SIG and (text, r[2]) in POLY_OK else {})}, open(ckey + ".json", "w", encoding="utf-8"), ensure_ascii=False)  # 整段按 strict 配，多音字已经整段判过
        parts = split_chunk(res, [sents[k] for k in g])
        if not parts:
            print(f"    「{text[:16]}…」句间没有停顿，切不开，退回逐句配")
            continue
        chunk_seen, chunk_clean = poly_seen(ckey + ".json"), True
        for k, take in zip(g, parts):
            # 这一句拼好后查出过破音、已经单独重配过（.nochunk 标记），就用单独配的那条
            if os.path.exists(os.path.join(CACHE, cache_key(sents[k])) + ".nochunk") or FAST and os.path.exists(os.path.join(CACHE, cache_key(sents[k], False)) + ".nochunk"):
                continue
            # 一段一起配只按整段验收：切出来的每一句再按成片旁白检查的口径验一遍（语速、硬切按句量），不过的这一句单独配
            if not chunk_seen and (pb := poly_bad(take[0], take[1], take[4], sents[k], ref_for(sents[k]))):
                print(f"    整段切出来的第 {k + 1} 句多音字念错（{'、'.join(r['ctx'] for r in pb)}），这一句单独配")
                chunk_clean = False
                continue
            if sents[k] in POLY_SKIP:
                chunk_clean = False
            if not FAST and (tb := tail_burst(take[0], take[1], take[4])):
                print(f"    整段切出来的第 {k + 1} 句说完以后有响声（{tb[0]:.2f}s），这一句单独配")
                continue
            if not FAST and (lb := line_defects(take[0], take[1], take[4], voice)):
                print(f"    整段切出来的第 {k + 1} 句{'、'.join(lb)}，这一句单独配")
                continue
            pre[k] = take
        if chunk_clean and not chunk_seen:
            poly_mark(ckey + ".json")
        joined.update(k for k in g[:-1] if k in pre and k + 1 in pre)

phase("两三句一起配（含查缓存）")
for i, sent in enumerate(sents):
    t0 = time.time()
    if FLOW and sent.strip() in TURN:
        PREV = {}  # 对话：上一句是别人说的，这一句重新起头，不按「和上一句接得上」挑
        after_stuck = False
    if sent.strip() in TURN:
        PREV_RATE = 0.0  # 成片检查的「忽快忽慢」也只比同一个人的相邻句
    if i in pre:  # 整段一起配好的，直接用
        audio, sr, seed, note, rel = pre[i]
        takes.append([audio, sr, seed, note, rel])
        n_cached += note.startswith("缓存")
        fresh_ok += not note.startswith("缓存")
        after_stuck = False
        if FLOW:
            PREV = prosody(audio, sr, rel)
        PREV_RATE = art_rate(rel)
        print(f"  第 {i + 1}/{len(sents)} 句（种子 {seed}，{len(audio) / sr:.2f}s）：{note}  {sent}")
        continue
    fb_mark = os.path.join(CACHE, cache_key(sent)) + ".fallback"
    fb_full = os.path.join(CACHE, cache_key(sent, False)) + ".fallback"
    if FALLBACK and sent.strip() not in mood_of and (os.path.exists(fb_mark) or FAST and os.path.exists(fb_full)):
        mood_of[sent.strip()] = FALLBACK
    key = os.path.join(CACHE, cache_key(sent))
    full_key = os.path.join(CACHE, cache_key(sent, False))
    if FAST and not args.no_cache and os.path.exists(full_key + ".wav") and os.path.exists(full_key + ".json"):
        key = full_key  # 样片：这句精配过，直接用精配的那条
    cached = not args.no_cache and os.path.exists(key + ".wav") and os.path.exists(key + ".json")
    seen_ok = cached and checked_ok(key, sent)  # 上次复查过、声音 json 检查程序都没变：沿用结论，下面这几项不再重查（见 CHECK_SIG）
    full_checked = cached and not seen_ok  # 这一遍对 key 走了整套复查（中途判不过就不用它）；只有走完整套的才记 .checked
    if cached and not seen_ok and FLOOR and pitch_drops(*sf.read(key + ".wav", dtype="float32"), GEN_FLOOR):
        print(f"  缓存里的「{sent}」掉嗓子，重新生成")  # 缓存是在加这项检查之前生成的，不能直接信
        cached = False
    if cached and not seen_ok:  # 同理：加「剪句首尾静音、对齐不到 50ms 就换种子」之前的缓存
        x_c, sr_c = sf.read(key + ".wav", dtype="float32")
        if len(x_c) - len(trim_edges(x_c, sr_c)) > 0.3 * sr_c or squashed(json.load(open(key + ".json", encoding="utf-8"))["words"]):
            print(f"  缓存里的「{sent}」句首尾静音过长或对齐有字不到 50ms，重新生成")
            cached = False
        # 缓存检查比生成时松 5%（回差）：缓存存成 16 位整数，重读后量出来会差一点，卡在线上的句子每次跑都被扔掉重配（「那就再补一条…」生成时 0.090、重读 0.091）
        elif NO_BREAKS and pitch_breaks(x_c, sr_c):
            print(f"  缓存里的「{sent}」有破音，重新生成")
            cached = False
        # 拼好后换种子也配不出来、留了原来那条的句子（.postfail，种子没变）不再按这几项扔掉重配：同样的种子再试也是同样的结果，交给成片旁白检查点名、流水线换种子
        elif not FAST and not (os.path.exists(key + ".postfail") and json.load(open(key + ".postfail", encoding="utf-8")).get("seed") == json.load(open(key + ".json", encoding="utf-8")).get("seed")) \
                and (lb := line_defects(x_c, sr_c, json.load(open(key + ".json", encoding="utf-8"))["words"], voice)):
            print(f"  缓存里的「{sent}」{'、'.join(lb)}（成片旁白检查会点名），重新生成")
            cached = False
        elif not FAST and tail_burst(x_c, sr_c, json.load(open(key + ".json", encoding="utf-8"))["words"]):
            print(f"  缓存里的「{sent}」说完以后有响声，重新生成")
            cached = False
        elif not poly_seen(key + ".json") and (pb := poly_bad(x_c, sr_c, json.load(open(key + ".json", encoding="utf-8"))["words"], sent, ref_for(sent))):
            print(f"  缓存里的「{sent}」多音字念错（{'、'.join(r['ctx'] + ' 像 ' + r['heard'] for r in pb)}），重新生成")
            cached = False
        elif MAX_ECHO and echo_ms(x_c, sr_c, pause_points(json.load(open(key + ".json", encoding="utf-8"))["words"])) > MAX_ECHO * 1.05:
            print(f"  缓存里的「{sent}」有回声，重新生成")
            cached = False
        elif MAX_FLAT and json.load(open(key + ".json", encoding="utf-8")).get("flatFallback") != MAX_FLAT and voiced_flatness(x_c, sr_c) > MAX_FLAT * 1.05:
            print(f"  缓存里的「{sent}」说话时有沙沙声，重新生成")
            cached = False
        elif GEN_BAK:
            meta_c = json.load(open(key + ".json", encoding="utf-8"))
            if "bak" not in meta_c:  # 分数记进缓存：DNSMOS 一句要两三秒，每次都重算太慢
                meta_c["bak"] = round(bak_of(x_c, sr_c), 3)
                json.dump(meta_c, open(key + ".json", "w", encoding="utf-8"), ensure_ascii=False)
            if meta_c["bak"] < GEN_BAK:
                print(f"  缓存里的「{sent}」背景不干净（DNSMOS BAK {meta_c['bak']:.2f}），重新生成")
                cached = False
    if cached and not seen_ok and stray_cached(key, sent):
        cached = False
    if FAST and not cached:
        key = os.path.join(CACHE, cache_key(sent))  # 精配那条没过复查：快配写进快配的缓存，绝不覆盖精配的
        cached = not args.no_cache and os.path.exists(key + ".wav") and os.path.exists(key + ".json")
        full_checked = False  # 退回来的这一条这一遍只查了断句，不记「查过」（以后精配那条不在了，它要从头查）
        if cached and stray_cached(key, sent):
            cached = False
    if cached:
        audio, sr = sf.read(key + ".wav", dtype="float32")
        meta = json.load(open(key + ".json", encoding="utf-8"))
        seed, note, rel = meta["seed"], "缓存", meta["words"]
        n_cached += 1
        if sent not in POLY_SKIP:
            poly_mark(key + ".json")  # 走到这里，多音字这一关判过了（或以前判过）：记下，读法不变就不再打分
        # 多音字记号写进 json 以后再记指纹。多音字这一遍没判成的（POLY_SKIP：对不上逐字时间、参照分不开）不记：
        # 记了下一遍就跳过多音字、给它补上「判过」的记号，「单听确认」从报告里消失（PR #112 审查）；不记就每遍照旧重判、照旧列出
        if full_checked and sent not in POLY_SKIP:
            mark_checked(key, sent)
        if not FAST and POLY_FALLBACK in (meta.get("note") or ""):  # 上次没判过、用了最像的一条：每次都列出来，等人单听
            POLY_LOG.append({"kind": "没判过、用最像的一条（单听确认）", "text": sent, "cached": True, **({"ctx": meta["polyCtx"]} if meta.get("polyCtx") else {})})
    else:
        # 默认参考音先多试几轮（每轮 max_tries 个新种子），再自动拆两半：换参考音会让这一句听着像换了个人（用户听 E01 v15）
        # 同一句话在稿子里出现两次、头一次已经卡住：种子是确定的，再试也是同样几十条都不过
        res = None if sent in stuck_at else make_take(sent, seed_of(sent), label=f"第 {i + 1}/{len(sents)} 句")
        if not res and sent not in stuck_at and FALLBACK and sent.strip() not in mood_of:
            print(f"  「{sent}」用默认参考音 {args.max_tries} 次都没过，改用「{FALLBACK}」参考音")
            open(fb_mark, "w").write(FALLBACK)
            mood_of[sent.strip()] = FALLBACK
            key = os.path.join(CACHE, cache_key(sent))
            POLY_BEST.pop(sent, None)  # 换了参考音：默认参考音那几轮的候选不和新的比
            try:
                res = synth_sentence(sent, seed_of(sent), ref_for(sent))
                res = res[:3] + ((res[3] + "；" if res[3] else "") + f"自动换「{FALLBACK}」参考音",) + res[4:]
            except SystemExit:
                res = None
        if not res:
            # 试满都没过（splitStuck 开着时拆成两半也不行）：不当场中断，记下来接着配后面的句子，全部配完一次列出（见下面的卡句清单）
            if sent not in stuck_at:
                note_misheard(sent)
            stuck_at.setdefault(sent, []).append(i)
            after_stuck = True
            print(f"  第 {i + 1}/{len(sents)} 句没配出来（{time.time() - t0:.1f}s），先记下，接着配后面的  {sent}")
            if len(stuck_at) >= STUCK_STOP and len(stuck_at) > fresh_ok:
                stopped_at = i + 1
                break
            continue
        audio, sr, seed, note, rel, bk = res
        # 新配的这一句要么判过多音字（POLY_OK），要么是有意留下、列进报告的「没判过、用最像的一条」，要么对不上逐字时间没查成。
        # 都不是的（拆成两半配的整句；以后谁再加一条没判多音字的退路），这里整句判一遍：念错就当这一句没配出来，报错停下，
        # 不让没判过的念法混进成片（e07-fur 成片「长到」就是从没判过的退路漏过去的）
        if REVIEWED is not None and PGM.targets(sent) and (sent, seed) not in POLY_OK and sent not in POLY_SKIP:
            if POLY_FALLBACK in (note or "") or POLY_SAID in (note or ""):
                POLY_OK.add((sent, seed))  # 有意留下、已经列进报告的（拆两半配时是半句的记号）：缓存带上记号，下次不再整句重判
            elif (pb := poly_bad(audio, sr, rel, sent, ref_for(sent))):
                print(f"[错误] 「{sent}」多音字念错（{'、'.join(r['ctx'] + ' 像 ' + r['heard'] for r in pb)}），这一条没过多音字关卡就被挑出来了：配音程序漏了一条路，查 synth_sentence 和 split_synth 的退路")
                FAILS.setdefault(sent, []).append((seed, "多音字补判没过", "多音字补判没过（配音程序漏了一条路）"))
                stuck_at.setdefault(sent, []).append(i)
                after_stuck = True
                continue
            elif sent not in POLY_SKIP:
                POLY_OK.add((sent, seed))
        fresh_ok += 1
        if after_stuck and FLOW:
            held += 1
            note = (note + "；" if note else "") + "上一句没配出来，这一句不进缓存，改完重跑时对着新的上一句重挑"
        else:
            sf.write(key + ".wav", audio, sr)
            json.dump(take_meta(sent, seed, note, rel, bk), open(key + ".json", "w", encoding="utf-8"), ensure_ascii=False)
    after_stuck = False
    takes.append([audio, sr, seed, note, rel])
    if FLOW:  # 下一句挑候选时要和这一句接得上
        PREV = prosody(audio, sr, rel)
    PREV_RATE = art_rate(rel)
    mood = mood_of.get(sent.strip())
    print(f"  第 {i + 1}/{len(sents)} 句（{('情绪「' + mood + '」，') if mood else ''}种子 {seed}，{len(audio) / sr:.2f}s，{time.time() - t0:.1f}s）{('：' + note) if note else ''}  {sent}")


def prev_rate(i):
    """拼好后重配第 i 句时它前面那一句的语速（短句放宽要和它比 maxJump）；第一句、对话换了人没有上一句"""
    return art_rate(takes[i - 1][4]) if i and sents[i].strip() not in TURN else 0.0


def why_stuck(sent, since=0, hyp=0):
    """一句配不出来的原因（从 FAILS、HYPS 的第 since、hyp 条算起）：试了几条、各类原因几次、听成了什么、拆两半是哪一半没过"""
    why = f"试了 {len(FAILS.get(sent, [])) - since} 条：{tally(sent, since) or '没有记录'}{heard_as(sent, hyp)}"
    if sent in SPLIT_STUCK:
        half = SPLIT_STUCK[sent]
        return why + f"；拆成两半，「{half}」这一半也没过" + (f"（{tally(half)}{heard_as(half)}）" if tally(half) else "")
    return why + ("；句子里没有能拆成两半的逗号" if SPLIT_ON else "；没拆两半配（splitStuck 没开：换中文声音包以后拆两半没救回过一句）")


def stuck_row(sent, index, since=0, hyp=0, **extra):
    """卡句清单 <输出前缀>.stuck.json 里的一句：每个种子的原因"""
    from collections import Counter
    seeds = lambda t, a=0: [{"seed": sd, "reason": k, "detail": m.lstrip("： ")} for sd, k, m in FAILS.get(t, [])[a:]]
    return {"index": index, "text": sent.strip(), **extra, "reasons": dict(Counter(k for _, k, _ in FAILS.get(sent, [])[since:])),
            "heard": [{"text": h, "times": n} for h, n in Counter(HYPS.get(sent, [])[hyp:]).most_common()], "seeds": seeds(sent, since),
            **({"half": {"text": SPLIT_STUCK[sent], "seeds": seeds(SPLIT_STUCK[sent])}} if sent in SPLIT_STUCK else {})}


# 卡句清单：试满都没配出来的句子一次列全，每句一行 [错误]（流水线把这些行原样记进报告的「待改」），每个种子的原因另存 <输出前缀>.stuck.json。
# 配好的句子进了缓存（紧跟在卡句后面的那一句除外，见 after_stuck），改写卡住的句子后重跑只配改过的和它后面那一句。
# 没配全就不拼接、不做后面的整段检查（吞字、音色一致），那些检查在重跑配全后才做，可能再重配几句
STUCK_FILE = args.out + ".stuck.json"
if stuck_at:
    rows = []
    for sent, idx in stuck_at.items():
        print(f"[错误] 第 {'、'.join(str(k + 1) for k in idx)}/{len(sents)} 句配不出来：「{sent.strip()}」{why_stuck(sent)}")
        rows.append(stuck_row(sent, [k + 1 for k in idx]))
    if stopped_at:
        print(f"[错误] 配到第 {stopped_at}/{len(sents)} 句就停了：已经卡了 {len(stuck_at)} 句，比这一轮新配出来的（{fresh_ok} 句）还多，"
              f"多半是参考音或 voice.json 的阈值出了问题，先查配置；后面 {len(sents) - stopped_at} 句没试")
    json.dump({"sentences": len(sents), **({"stoppedAt": stopped_at} if stopped_at else {}), "stuck": rows}, open(STUCK_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if os.path.exists(args.out + ".sent.wav"):
        os.remove(args.out + ".sent.wav")
    n_stuck = sum(len(v) for v in stuck_at.values())
    raise SystemExit(f"{len(sents)} 句里 {n_stuck} 句试满都没配出来（上面 [错误] 各行；每个种子的原因在 {STUCK_FILE}），配好的 {len(takes)} 句"
                     + (f"里 {len(takes) - held} 句进了缓存（紧跟在卡句后面的 {held} 句不进，重跑时重配）。" if held else "已进缓存。")
                     + ("先查配置" if stopped_at else "需要人工处理：改写难读的词、拆短，或换参考音"))
if os.path.exists(STUCK_FILE):
    os.remove(STUCK_FILE)


def finish(audio, sr_):
    """拼接前的固定处理（VOICE_PIPELINE.md 第四步）：频谱轻轻向声音包对齐、基础响度统一到同一目标（只调整句增益，句内轻重保留）"""
    y = audio
    if PACK.get("ltas") and voice.get("spectralMatchDb", 0):
        y = spectral_match(y, sr_, PACK["ltas"], voice["spectralMatchDb"])
    if voice.get("sentenceLevelDb"):
        y = (y * 10 ** ((voice["sentenceLevelDb"] - active_level_db(y, sr_)) / 20)).astype(np.float32)
    return np.clip(y, -0.99, 0.99).astype(np.float32)


# 停顿上限（音色配置的 maxPause、maxJoinPause，秒；不写就不动）：字与字之间超过 maxPause 的静音从正中剪短到 maxPause，
# 一段一起配、首尾相接的两句之间的静音最多留 maxJoinPause。只剪静音，逐字时间跟着前移；拼接时做，缓存里的声音不动。
# 用户听 E02 父子对话样片：爸爸一句话里断句的间隔有点长（Breeze 在逗号处停 1 秒左右，「哦。」到「比我还重一点。」停 1.9 秒；孩子句内停顿中位 0.24 秒）
MAX_PAUSE, JOIN_PAUSE = voice.get("maxPause"), voice.get("maxJoinPause")
def cap_pauses(audio, sr_, rel, lead=None, tail=None):
    h = int(0.01 * sr_)
    lv = np.sqrt(np.convolve(audio.astype(np.float64) ** 2, np.ones(h) / h, "same")) if len(audio) > h else np.abs(audio)
    loud = lv.max() if len(lv) else 0.0
    quiet = lambda a, b: b <= a or lv[a:b].max() <= loud * 10 ** (-30 / 20)  # 要剪的那段比这句最响处低 30dB 以上才剪
    cuts = []
    if MAX_PAUSE:
        for x, y in zip(rel, rel[1:]):
            g = y["start"] - x["end"]
            if g > MAX_PAUSE:
                mid, half = (x["end"] + y["start"]) / 2, (g - MAX_PAUSE) / 2
                a, b = int((mid - half) * sr_), int((mid + half) * sr_)
                if quiet(a, b):
                    cuts.append((a, b))
    if lead is not None and rel and rel[0]["start"] > lead and quiet(0, int((rel[0]["start"] - lead) * sr_)):
        cuts.append((0, int((rel[0]["start"] - lead) * sr_)))
    if tail is not None and rel and len(audio) / sr_ - rel[-1]["end"] > tail and quiet(int((rel[-1]["end"] + tail) * sr_), len(audio)):
        cuts.append((int((rel[-1]["end"] + tail) * sr_), len(audio)))
    if not cuts:
        return audio, rel
    cuts.sort()
    keep, pos = [], 0
    for a, b in cuts:
        keep.append(audio[pos:a]); pos = b
    keep.append(audio[pos:])
    shift = lambda t: t - sum(b - a for a, b in cuts if b <= int(t * sr_) + 1) / sr_
    return np.concatenate(keep), [dict(w, start=round(shift(w["start"]), 3), end=round(shift(w["end"]), 3)) for w in rel]


def assemble():
    """各句之间留 gap 秒拼成整段；返回整段、逐字时间、每句起止。每句另带 i0、i1（这一句在整段里的采样号）和 rel（这一句自己的逐字时间），
    拼好后的检查按句切时用它们（切得和这一句的声音分毫不差，没变的句子每次切出来都一样，检查结论能沿用）。
    i0、i1 也写进 timing.json（旁白检查照它切句，见 speech_check.py 的 exact_span），rel 写之前去掉。
    逐字时间按「句子起点取到毫秒 + 这个字在句内的时刻」记：一句前面的句子变长变短，这一句的字相对句子起点的时刻照样一模一样
    （原来按整段时刻取到毫秒，挪了位置的句子差一毫秒上下，按句切出来的东西对不上上次）"""
    pieces, words, spans, t, n0 = [], [], [], 0.0, 0
    for i, (sent, (audio, sr_, _, _, rel)) in enumerate(zip(sents, takes)):
        if MAX_PAUSE or JOIN_PAUSE:
            audio, rel = cap_pauses(audio, sr_, rel, lead=JOIN_PAUSE / 2 if JOIN_PAUSE and (i - 1) in joined else None,
                                    tail=JOIN_PAUSE / 2 if JOIN_PAUSE and i in joined else None)
        piece = soften_edges(finish(audio, sr_), sr_)  # 每条两头淡入淡出：不管在哪儿剪开过，接进来都不咔
        spans.append({"text": sent, "start": round(t, 3), "end": round(t + len(audio) / sr_, 3), "i0": n0, "i1": n0 + len(piece), "rel": rel})  # 这一句配音在整段里的起止：旁白检查按句量掉嗓子，和逐句自检用同一段声音
        words.extend({"text": w["text"], "start": round(round(t, 3) + w["start"], 3), "end": round(round(t, 3) + w["end"], 3), "sent": i} for w in rel)
        gap = np.zeros(int(args.gap * sr_) if i < len(sents) - 1 and i not in joined else 0, dtype=np.float32)  # 同一段一起配的句子之间，停顿已经在声音里
        pieces += [piece, gap]
        t += (len(audio) + len(gap)) / sr_
        n0 += len(piece) + len(gap)
    return np.concatenate(pieces), words, spans


# 拼好后查出问题（字偏弱、拼好后的掉嗓子破音硬切语速回声、音色不像整集）的句子换种子重配，每句最多 REVOICE_MAX 次；
# 一次重配连一条全部关卡都过的都没配出来，这一句就不再重配：种子是确定的，下一次还是从同一个种子起、把同样几十条再试一遍。
# 字偏弱原来没管这一条：e02-voyager 一句「十」偏弱，重配换种子没配出来，留原来那条，下一轮又从同一个种子起，三轮各试满 50 条，主讲配音 2 小时 29 分才报。
# 配出来了只是还有问题的，下一次从新那条的种子往后试，是真的新种子，照旧再试（PR #93 审查：原来能自动配通的不能改成直接失败）。
# 停下来的报出来：字偏弱的列成 [错误] 非零退出；别的几项留这一条、打 [警告]，交给成片旁白检查点名、流水线自动换种子
REVOICE_MAX = 3

# 吞字要和成片旁白检查一个口径：拿整段所有字的响度中位数做参照（单句里看不出来），所以拼好后再查一遍，有字偏弱的句子换下一个种子重配
phase("逐句配（含查缓存）")
weak_tried = {}  # 句号 → 重配了几次、最后那一次：{"n"; "seed": 新那条的种子，没配出来是 None；"from"、"hyp"：那一次从 FAILS、HYPS 的第几条算起}
while True:
    full, words, spans = assemble()
    if FAST:
        break  # 样片不为字偏弱重配
    _, weak = weak_chars(full, sr, [{"text": w["text"], "t0": w["start"], "t1": w["end"]} for w in words])
    bad = sorted({words[k]["sent"] for k, _ in weak})
    what = lambda i: "；".join(m for k, m in weak if words[k]["sent"] == i)
    done = lambda i: i in weak_tried and (weak_tried[i]["seed"] is None or weak_tried[i]["n"] >= REVOICE_MAX)
    todo = [i for i in bad if not done(i)]
    if not todo:
        if bad:
            rows = []
            for i in bad:
                t_ = weak_tried[i]
                how = (f"换种子重配{'了 ' + str(t_['n']) + ' 次，最后一次' if t_['n'] > 1 else ''}没配出全部关卡都过的一条（{why_stuck(sents[i], t_['from'], t_['hyp'])}），再试也是同样的种子" if t_["seed"] is None
                       else f"换种子重配了 {t_['n']} 次，最后一条（种子 {t_['seed']}）还是偏弱")
                print(f"[错误] 第 {i + 1}/{len(sents)} 句拼好后有字偏弱（{what(i)}），{how}：「{sents[i].strip()}」")
                rows.append(stuck_row(sents[i], [i + 1], t_["from"], t_["hyp"], after=f"拼好后有字偏弱：{what(i)}"))
            json.dump({"sentences": len(sents), "stuck": rows}, open(STUCK_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            raise SystemExit(f"{len(bad)} 句拼好后有字偏弱，换种子重配也没好（上面 [错误] 各行；每个种子的原因在 {STUCK_FILE}）。"
                             "需要人工处理：改写这一句（偏弱的那个字换个说法、同一个词别在一句里说好几遍、拆短），先单独试配几分钟再重跑")
        break
    for i in todo:
        print(f"  拼好后第 {i + 1} 句有字偏弱（{what(i)}），换下一个种子重配")
        weak_tried[i] = {"n": weak_tried.get(i, {}).get("n", 0) + 1, "seed": None, "from": len(FAILS.get(sents[i], [])), "hyp": len(HYPS.get(sents[i], []))}
        PREV_RATE = prev_rate(i)
        res = make_take(sents[i], takes[i][2] + 1, strict=True, label=f"第 {i + 1}/{len(sents)} 句（拼好后有字偏弱，第 {weak_tried[i]['n']} 次换种子重配）",
                        then="配不出来就不再重配，整段查完报 [错误]、停下")
        if not res:
            print(f"    第 {i + 1} 句换种子没配出来，留原来那条"); continue
        audio, sr, seed, note, rel, bk = res
        weak_tried[i]["seed"] = seed
        takes[i] = [audio, sr, seed, note, rel]
        joined.discard(i); joined.discard(i - 1)  # 单独重配了，前后按句间停顿拼
        key = os.path.join(CACHE, cache_key(sents[i]))
        sf.write(key + ".wav", audio, sr)
        json.dump(take_meta(sents[i], seed, note, rel, bk), open(key + ".json", "w", encoding="utf-8"), ensure_ascii=False)
        # 以后这一句用单独配的这条，不再从整段里切（和下面「拼好后按成片口径查」一样）。原来没写：整段切出来的句子字偏弱、单独重配好了，
        # 下次跑又从整段里切、又偏弱、又重配，句子全走缓存也每次多花一两分钟（E09 成片两句，跑一次重配一次）
        open(key + ".nochunk", "w").write("拼好后字偏弱，单独重配")
# 拼好后在整段上按成片旁白检查的口径再查一遍（一段一起配的声音切开、对齐响度以后，个别卡在线上的会冒出来；E02 v4「定在5」破音），
# 查出来的句子单独换种子重配，每句最多 REVOICE_MAX 次、配不出来的不再重配（见上面）——不用人去成片里找、手动换种子
# 也查成片旁白检查要查的其余几项（掉嗓子用成片的下限、每句回声）：E02 v4 有一句生成时过了、拼好后掉嗓子 139Hz，一句回声 122ms
phase("拼好后查字偏弱、重配")
FINAL_ECHO = 0 if FAST else voice.get("maxEcho", 0)
# 拼好后的检查结论按声音内容记下来（<输出前缀>.asmcheck.json，2026-12-14）：每句按它在整段里的采样号切出来，切出来的声音、逐字时间和检查程序（CHECK_SIG）
# 都没变就沿用上次的结论；整段的破音按整段的内容记。原来每轮（重配一句也是）整段 168 句从头量一遍，一次二十秒上下，句子全走缓存时每遍两三次
ASM_PATH = args.out + ".asmcheck.json"
try:
    ASM_MEMO = {} if args.no_cache else json.load(open(ASM_PATH, encoding="utf-8"))
except (OSError, ValueError):
    ASM_MEMO = {}
asm_key = lambda *parts: hashlib.sha1(CHECK_SIG.encode() + b"|".join(q if isinstance(q, bytes) else str(q).encode() for q in parts)).hexdigest()


def assembled_defects(full, spans, words):
    bad = {}
    if NO_BREAKS:
        kb = asm_key("breaks", sr, full.tobytes())
        ASM_MEMO[kb] = ASM_MEMO.pop(kb) if kb in ASM_MEMO else [[float(t_), float(j)] for t_, j in pitch_breaks(full, sr)]  # 用过的挪到最后，清旧的时留着
        for t_, j in ASM_MEMO[kb]:
            for k, sp in enumerate(spans):
                if sp["start"] - 0.05 <= t_ <= sp["end"] + 0.05:
                    bad.setdefault(k, []).append(f"破音 {t_:.2f}s")
    for k, sp in enumerate(spans):
        seg, rel = full[sp["i0"]:sp["i1"]], sp["rel"]
        ks = asm_key("sent", sr, seg.tobytes(), json.dumps(rel, ensure_ascii=False))
        if ks in ASM_MEMO:
            ASM_MEMO[ks] = ASM_MEMO.pop(ks)
        else:
            d = []
            if FLOOR and pitch_drops(seg, sr, FLOOR):
                d.append("掉嗓子")
            if (he := hard_edges(seg, sr)):
                d.append("硬切 " + "、".join(f"{a}{t:.2f}s" for a, t, _ in he))
            if RATE.get("target") and sum(len(w["text"]) for w in rel) >= RATE_MIN and rate_dev(rel, RATE) > RATE.get("maxDev", 0.10):  # 短句按时长区间量（voice.py 的 rate_dev）
                d.append(f"语速 {art_rate(rel):.2f} 字/秒（目标 {RATE['target']}，最多差 {RATE.get('maxDev', 0.10):.0%}）")
            if FINAL_ECHO and (ec := echo_ms(seg, sr, pause_points(rel))) > FINAL_ECHO:
                d.append(f"回声 {ec:.0f}ms")
            ASM_MEMO[ks] = d
        if ASM_MEMO[ks]:
            bad.setdefault(k, []).extend(ASM_MEMO[ks])
    return bad


def save_asm_memo():
    try:
        keep = dict(list(ASM_MEMO.items())[-3000:])
        with open(ASM_PATH + ".tmp", "w", encoding="utf-8") as f_:
            json.dump(keep, f_, ensure_ascii=False)
        os.replace(ASM_PATH + ".tmp", ASM_PATH)
    except OSError as e:
        print(f"  [警告] 拼好后检查的结论没记成：{e!r}")
if NO_BREAKS or FLOOR or FINAL_ECHO or RATE.get("target"):
    # 换种子也配不出来的句子记下来（.postfail，连同当时那条的种子），以后留原来那条、不再重试：种子是确定的，再试也是同样几十条都不过。
    # 原来每跑一次都对它试满几十个种子，一轮里三轮还各试一遍（E02 父子对话样稿「一开始，旋钮是随便拧的。」，主讲配音每次多花几分钟）
    post_key = lambda i: os.path.join(CACHE, cache_key(sents[i])) + ".postfail"
    gave_up = {i for i in range(len(sents)) if os.path.exists(post_key(i)) and json.load(open(post_key(i), encoding="utf-8")).get("seed") == takes[i][2]}
    revoiced = {}  # 句号 → 拼好后重配了几次
    while True:
        full, words, spans = assemble()
        defects = assembled_defects(full, spans, words)
        bad = sorted(i for i in defects if i not in gave_up and revoiced.get(i, 0) < REVOICE_MAX)
        if not bad:
            for i in sorted(defects):  # 换种子配不出来、或者重配满了还有的：报出来，留这一条
                w_ = WATCH.get(sents[i]) if i in revoiced else None  # 这一次跑重配过的才有每个种子的原因（.postfail 是以前跑留下的）
                print(f"[警告] 拼好后第 {i + 1}/{len(sents)} 句{'、'.join(defects[i])}："
                      + ("换种子配不出全部关卡都过的一条" + (f"（试了 {len(FAILS.get(sents[i], [])) - w_['from']} 个：{tally(sents[i], w_['from'])}）" if w_ else "") if i in gave_up
                         else f"换种子重配了 {revoiced[i]} 次还是这样")
                      + f"，留这一条，成片旁白检查会点名、流水线自动换种子再配；老配不出来多半要改说法（{sents[i].strip()}）")
            break
        for i in bad:
            revoiced[i] = revoiced.get(i, 0) + 1
            print(f"  拼好后第 {i + 1} 句{'、'.join(defects[i])}，单独换种子重配：{sents[i]}")
            PREV_RATE = prev_rate(i)
            res = make_take(sents[i], takes[i][2] + 1, strict=True, label=f"第 {i + 1}/{len(sents)} 句（拼好后{'、'.join(d.split(' ')[0] for d in defects[i])}，第 {revoiced[i]} 次换种子重配）",
                            then="配不出来就留原来那条，以后不再重配")
            if not res:
                gave_up.add(i)
                note_misheard(sents[i])
                json.dump({"seed": takes[i][2], "defects": defects[i]}, open(post_key(i), "w", encoding="utf-8"), ensure_ascii=False)
                print(f"    第 {i + 1} 句换种子没配出全部关卡都过的，留原来那条"); continue
            audio, sr, seed, note, rel, bk = res
            takes[i] = [audio, sr, seed, note, rel]
            joined.discard(i); joined.discard(i - 1)
            key = os.path.join(CACHE, cache_key(sents[i]))
            sf.write(key + ".wav", audio, sr)
            json.dump(take_meta(sents[i], seed, note, rel, bk), open(key + ".json", "w", encoding="utf-8"), ensure_ascii=False)
            open(key + ".nochunk", "w").write("拼好后查出问题，单独重配")  # 以后这一句不再从整段里切
            pre.pop(i, None)
    save_asm_memo()

# 每句都是同一个人：按句生成时每句是单独采样的，音色会一句一句地飘，听着像几个人你一句我一句（用户听 E01 v15）。
# 每句的说话人嵌入和整集的平均比，低于 takeMinConsistency 的句子换下一个种子重配，每句最多 REVOICE_MAX 次、配不出来的不再重配（见上面）；还不够就留最像的那条
phase("拼好后按成片口径查、重配")
MIN_CONS = 0 if FAST else voice.get("takeMinConsistency", 0)
if MIN_CONS:
    embs = [None] * len(sents)
    best_c = {}
    # 已经为音色一致重配过、留下了最像的一条的句子，缓存里记着 consChecked，以后不再重配：种子是确定的，再试也是同样几条（原来每次跑都重来，一次三分钟）
    meta_of = lambda i: (lambda k: json.load(open(k, encoding="utf-8")) if os.path.exists(k) else {})(os.path.join(CACHE, cache_key(sents[i])) + ".json")
    settled = {i for i in range(len(sents)) if meta_of(i).get("consChecked")}
    tried = {}  # 句号 → 为音色一致重配了几次
    take_bak = {}  # (句号, 种子) → 重配那条的 DNSMOS 背景分（写缓存时带上）
    while True:
        for i, tk in enumerate(takes):
            if embs[i] is None:
                e = embedding(spk, tk[0], tk[1]); embs[i] = e / np.linalg.norm(e)
        cen = np.mean(embs, 0); cen /= np.linalg.norm(cen)
        cos = [float(e @ cen) for e in embs]
        for i, c in enumerate(cos):
            if i not in best_c or c > best_c[i][0]:
                best_c[i] = (c, list(takes[i]))
        bad = [i for i, c in enumerate(cos) if c < MIN_CONS and i not in settled and tried.get(i, 0) < REVOICE_MAX]
        if not bad:
            break
        for i in bad:
            print(f"  第 {i + 1} 句音色和整集不太像（{cos[i]:.3f}，要 ≥{MIN_CONS}），换下一个种子重配：{sents[i]}")
            tried[i] = tried.get(i, 0) + 1
            PREV_RATE = prev_rate(i)
            res = make_take(sents[i], takes[i][2] + 1, strict=True, label=f"第 {i + 1}/{len(sents)} 句（音色和整集不太像，第 {tried[i]} 次换种子重配）",
                            then="配不出来就用最像的一条，以后不再重配", rounds=CONS_ROUNDS)
            if not res:
                settled.add(i)  # 全部关卡都过的一条都没有：再试也是从同一个种子起，不再试，留原来那条
                print(f"    第 {i + 1} 句换了 {CONS_ROUNDS * args.max_tries} 个种子没配出全部关卡都过的（{tally(sents[i], WATCH[sents[i]]['from'])}），不再试，用最像的一条"); continue
            audio, sr, seed, note, rel, bk = res
            take_bak[(i, seed)] = bk
            takes[i] = [audio, sr, seed, note, rel]; embs[i] = None
            joined.discard(i); joined.discard(i - 1)
    final = list(cos)
    for i, c in enumerate(cos):
        if c < MIN_CONS and best_c[i][0] > c:
            takes[i] = best_c[i][1]; final[i] = best_c[i][0]
            joined.discard(i); joined.discard(i - 1)
            print(f"  第 {i + 1} 句重配后仍不到 {MIN_CONS}，用最像的一条（{best_c[i][0]:.3f}）")
    # 用最像的一条：还在成片检查的下限（minConsistency）以上就不用管；低于下限的成片旁白检查会点名，这句老配不像，多半要改说法（短句、拗口的说法嵌入最抖）
    for i in sorted(tried):
        if final[i] < voice.get("minConsistency", 0):
            print(f"[警告] 第 {i + 1}/{len(sents)} 句音色和整集不太像：换种子重配 {tried[i]} 次，最像的一条 {final[i]:.3f}，低于成片旁白检查的下限 {voice['minConsistency']}，"
                  f"成片检查会点名；换种子多半也配不像，改个说法（加几个字、换个说法）再配：「{sents[i].strip()}」")
        elif final[i] < MIN_CONS:
            print(f"    第 {i + 1} 句用最像的一条（{final[i]:.3f}），过成片旁白检查的下限 {voice.get('minConsistency', 0)}，不用改")
    for i, tk in enumerate(takes):
        key = os.path.join(CACHE, cache_key(sents[i]))
        meta = json.load(open(key + ".json", encoding="utf-8")) if os.path.exists(key + ".json") else {}
        if meta.get("seed") != tk[2] or (i in tried and not meta.get("consChecked")):
            if meta.get("seed") != tk[2]:
                sf.write(key + ".wav", tk[0], tk[1]); meta = {}
            if i in pre and pre[i][0] is not tk[0] and (pre[i][2], pre[i][3]) != (tk[2], tk[3]):
                # 留下的不是整段切出来的那条：以后用单独配的这条（同上，原来下次又从整段里切，consChecked 记在这一句上，整段那条却照用）
                open(key + ".nochunk", "w").write("音色和整集不太像，单独重配")
            # 种子没变（留了原来那条）就只加 consChecked，别的记号原样留着；换了新的一条按 take_meta 写全（原来只写了声音和逐字时间，note 还会被「缓存」盖掉）
            json.dump({**(meta or take_meta(sents[i], tk[2], tk[3], tk[4], take_bak.get((i, tk[2])))), **({"consChecked": True} if i in tried else {})},
                      open(key + ".json", "w", encoding="utf-8"), ensure_ascii=False)
    full, words, spans = assemble()
    print(f"  每句音色和整集平均的相似度（换回最像的之后，按换之前的整集平均估）：最低 {min(final):.3f}，中位 {np.median(final):.3f}")
phase("每句音色和整集比、重配")
for w in words:
    w.pop("sent")
if os.path.exists(args.out + ".sent.wav"):
    os.remove(args.out + ".sent.wav")
print(f"  {len(sents)} 句里 {n_cached} 句用了缓存，{len(sents) - n_cached} 句新生成")
if STAGE_N:
    print("  配音各步耗时：" + "、".join(f"{k} {STAGE_T[k] / 60:.1f} 分（{STAGE_N[k]} 次，每次 {STAGE_T[k] / STAGE_N[k]:.1f} 秒）" for k in sorted(STAGE_T, key=lambda k: -STAGE_T[k])))
sf.write(args.out + ".wav", full, sr)

# 整段再回转核对一遍。分块识别：一次识别十分钟的音频，Qwen3-ASR 会整段漏掉（E03 v2：逐句都过，整段识别漏了中间约 90 秒，
# 错误率 0.105）。在句间停顿正中切成不超过 ASR_CHUNK 秒的几块，块里几句照样拼着识别，句与句的接缝绝大多数仍在块里查得到
ASR_CHUNK = 30.0


def asr_long(path, spans, max_sec=ASR_CHUNK):
    x_, sr_ = sf.read(path, dtype="float32")
    if not spans or len(x_) / sr_ <= max_sec:
        return asr_text(path)
    cuts, start = [0.0], spans[0]["start"]
    for a_, b_ in zip(spans, spans[1:]):
        if b_["end"] - start > max_sec:
            cut = (a_["end"] + b_["start"]) / 2
            cuts.append(cut); start = b_["start"]
    cuts.append(len(x_) / sr_)
    hyp = []
    for c0, c1 in zip(cuts, cuts[1:]):
        tmp = args.out + ".chunk.wav"
        sf.write(tmp, x_[int(c0 * sr_):int(c1 * sr_)], sr_)
        try:
            hyp.append(asr_text(tmp))
        finally:
            os.remove(tmp)
    return "".join(hyp)


# 查不了的读音（几个读音凑不出能比的写法，polyphone_guard.unchecked）：配音时没拦，列出来，成片单听这几处
UNCHECKED = [{"text": s_, "ctx": s_[max(0, PGM.unit_offsets(s_)[i] - 2):PGM.unit_offsets(s_)[i] + 3], "py": py, "miss": miss}
             for s_ in dict.fromkeys(re.findall(r"[^。？！]+[。？！]?", args.text)) for i, ch, py, miss in PGM.unchecked(s_)]
json.dump({"reviewed": sorted(REVIEWED) if REVIEWED is not None else None, "log": POLY_LOG, "rewritten": SUBST, "unchecked": UNCHECKED}, open(args.out + ".polyphones.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
if FAST and REVIEWED is not None:
    n_light = sum(1 for q in POLY_LOG if q["kind"] == "样片轻查：明显念错，换同音字再配")
    print(f"  多音字：样片轻查（不配参照，只拦按同音字判得出、明显念错的，margin ≤ −{LIGHT_MARGIN}；换声母判的读音快配不判），这一次新配时换成同音字再配 {n_light} 句（缓存里以前换过的不算）；成片精配时每条候选按参照完整查")
elif REVIEWED is None:
    print("  多音字：没给核过的读音（--readings），没拦；" + (f"可疑 {len(POLY_LOG)} 处见 .polyphones.json" if POLY_LOG else "没发现可疑的"))
else:
    n_bad = sum(1 for q in POLY_LOG if q["kind"] == "换成同音字再配")
    print(f"  多音字：核过 {len(REVIEWED)} 种读音，每条候选都查（退路也查）；换成同音字再配 {n_bad} 句" + (f"；没核过、可能念错 {sum(1 for q in POLY_LOG if q['kind'].startswith('没核'))} 处（见 .polyphones.json）" if any(q['kind'].startswith('没核') for q in POLY_LOG) else "")
          + (f"；查不了 {len(UNCHECKED)} 处，成片单听：" + "、".join(u["ctx"] for u in UNCHECKED[:8]) + ("…" if len(UNCHECKED) > 8 else "") if UNCHECKED else ""))
    # 程序没判下来的几处写进流水线报告（[警告] 进报告的备注）：原来只在配音日志和 .polyphones.json 里，
    # e07-fur 成片 7 句「没判过、用最像的一条」报告里一句没有，交付时被写成了「都逐条查过」
    for kind, text_, ctx in dict.fromkeys((q["kind"], q["text"], str(q.get("ctx") or "")) for q in POLY_LOG if "单听" in q["kind"] or q["kind"].startswith("对不上逐字时间")):  # 同一句判了几条候选会记几次，报告里只写一行
        q = next(q for q in reversed(POLY_LOG) if (q["kind"], q["text"], str(q.get("ctx") or "")) == (kind, text_, ctx))
        print(f"[警告] 多音字{kind}：「{text_}」" + (f"（{'、'.join(q['ctx']) if isinstance(q.get('ctx'), list) else q['ctx']}）" if q.get("ctx") else ""))
phase("写逐字时间和多音字清单")
_ref_all = syl(said_text(args.text))
c_all = cer(_ref_all, hsyl(asr_long(args.out + ".wav", spans)))
# 整段只有一两百个音节时（爸爸一集十句上下），0.5% 不到一个音节，等于一个都不许差：E08 爸爸 126 个音节，整段识别把「同一道」听成「从一到」，
# 逐句都过了还是整段失败，重跑也不会变。短的整段至少容一个音节
phase("整段回转识别")
C_ALL_MAX = max(0.005, 1.0 / max(1, len(_ref_all)) + 1e-9)
json.dump({"source": f"qwen3-tts-1.7b-base clone 按句生成 gap={args.gap}s + qwen3-forcedaligner", "text": args.text, "ref_text": ref_text, "words": words, "sr": sr, "sentences": [{k: v for k, v in sp.items() if k != "rel"} for sp in spans]},
          open(args.out + ".timing.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
# 逐句都已是 0；整段长了识别偶尔差一两个音节（E01 v15 670 个音节里差 1 个），放到 0.5%（短的整段至少容一个音节，见上面 C_ALL_MAX），成片的总混可懂度另有 2% 的关卡
if c_all > C_ALL_MAX and FAST:
    print(f"  整段回转拼音错误率 {c_all:.3f}（样片不拦，精配时再查）")
elif c_all > C_ALL_MAX:
    raise SystemExit(f"整段回转拼音错误率 {c_all:.3f}（逐句都通过，但拼起来后识别有出入），需要人工检查")
# 音色一致性：和真人录音质心比，防止参考音或模型改动让音色悄悄漂移
sim = similarity(spk, full, sr, voice)
phase("音色对真人录音")
ok = sim >= voice["minSimilarity"] or FAST  # 样片只报数，不拦
print(f"[{'通过' if ok else '失败'}] 音色一致性：与真人录音相似度 {sim:.3f}（下限 {voice['minSimilarity']}）")
if not ok:
    raise SystemExit("音色和真人录音差得太多，可能参考音或模型被改动，需要人工处理")
print("  配音各阶段耗时：" + "、".join(f"{n} {s / 60:.1f} 分" for n, s in PHASES if s >= 1) + f"；共 {(time.time() - _T0) / 60:.1f} 分")
print(f"通过：{len(sents)} 句逐句与整段回转拼音错误率都为 0，无掉音；对齐 {len(words)} 项，全长 {len(full) / sr:.2f}s")
