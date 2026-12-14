"""音色是作品身份：配置在 voice.json，一致性度量只在这里定义——说话人嵌入（Qwen3-TTS 自带的说话人编码器）与真人录音质心的余弦相似度。
配音生成（qwen_clone.py）和旁白检查（speech_check.py）都用它，低于 voice.json 的下限即失败。
掉嗓子（pitch_drops）也在这里定义：浊音连续低于这个人最低自然音高，两边用同一条规则。"""
import json
from pathlib import Path

import mlx.core as mx
import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

HERE = Path(__file__).parent


def load_voice(path=HERE / "voice.json"):
    v = json.loads(Path(path).read_text(encoding="utf-8"))
    v["ref"] = str(HERE / v["ref"])
    v["ref_text"] = Path(v["ref"]).with_suffix(".txt").read_text(encoding="utf-8").strip()
    return v


def embedding(tts, x, sr):
    x = x.mean(1) if x.ndim > 1 else x
    x = (resample_poly(x, 24000, sr) if sr != 24000 else x).astype(np.float32)
    e = np.array(tts.extract_speaker_embedding(mx.array(x))).reshape(-1)
    return e / np.linalg.norm(e)


def similarity(tts, x, sr, voice):
    real = [embedding(tts, *sf.read(str(HERE / p), dtype="float32")) for p in voice["real"]]
    c = np.mean(real, 0)
    return float(embedding(tts, x, sr) @ (c / np.linalg.norm(c)))


# ---------- 掉嗓子：一段浊音突然掉到这个人最低自然音高以下（童声掉成成人男声的音高） ----------
# 用户在 E01 两次听出「学会」畸变：那两个字的基频掉到 124–171Hz，孩子平时在 240–350Hz。
# 帧间突跳查不出来（是平滑地掉下去的），音色相似度、回转识别也都正常，要直接看音高够不够这个孩子的下限。
def f0_track(x, sr, hop=0.001, win=0.03):
    """每 hop 秒一帧：(时刻, 基频)，不是浊音的帧基频记 0。自相关法，范围 90–600Hz。
    先统一重采样到 16kHz：同一句在 24kHz 的配音原件和 48kHz 的成片旁白上量出来要一样（不统一时同一个「走」一边过一边不过）。
    帧移 1ms（原来 5ms）：同一句在单句配音和成片片段里起点差零点几秒，5ms 分帧落点不同，嘎裂声里的清浊判断时断时续，
    同一处 141Hz 一边连成 90ms（不过）一边断成几小段（过）（E01 v7「主」）；1ms 时落点差别可以忽略。按块用 FFT 算自相关，速度和原来相当。"""
    x = x.mean(1) if x.ndim > 1 else x
    if sr != 16000:
        x, sr = resample_poly(x, 16000, sr), 16000
    x = np.pad(np.asarray(x, dtype=np.float64), (0, int(win * sr)))  # 末尾补一个窗长的静音：句末最后几十毫秒也要量（单句原件到头就截止，成片旁白后面有停顿，不补两边结果不一样）
    W, H = int(win * sr), max(1, int(hop * sr))
    n = max(0, (len(x) - W) // H)
    if n == 0:
        return []
    starts = np.arange(n) * H
    lo, hi = int(sr / 600), int(sr / 90)
    level, f0 = np.empty(n), np.zeros(n)
    peak, lag = np.empty(n), np.empty(n, dtype=int)
    for c in range(0, n, 20000):
        idx = starts[c:c + 20000, None] + np.arange(W)[None, :]
        fr = x[idx]; fr = fr - fr.mean(1, keepdims=True)
        level[c:c + len(fr)] = 20 * np.log10(np.sqrt((fr ** 2).mean(1)) + 1e-9)
        ac = np.fft.irfft(np.abs(np.fft.rfft(fr, 2 * W)) ** 2)[:, :W]
        ac = ac / np.maximum(ac[:, :1], 1e-20)
        k = lo + np.argmax(ac[:, lo:hi], 1)
        lag[c:c + len(fr)], peak[c:c + len(fr)] = k, ac[np.arange(len(fr)), k]
    # 只量听得见的部分：比这段话的正常响度低 20dB 以上的帧不算（原来用绝对 -35dB，同一句音量差 12dB 就一边过一边不过；
    # 句末渐弱的尾巴本来就会掉进气泡音，听不出来，也不该算掉嗓子）
    gate = np.percentile(level, 90) - 20
    ok = (level >= gate) & (peak > 0.5)
    f0[ok] = sr / lag[ok]
    return list(zip((starts / sr).tolist(), f0.tolist()))


def pitch_drops(x, sr, floor_hz, min_sec=0.06, bridge=0.02, hop=0.001):
    """连续至少 min_sec 秒的浊音都低于 floor_hz 的段：[(起, 止, 最低基频)]。
    中间夹着不超过 bridge 秒的清音帧（基频 0）仍算同一段：低沉的嘎裂声里清浊判断时断时续，不连起来就会把一段掉嗓子拆成几段短的放过去。"""
    runs, cur, gap = [], [], 0.0
    for t, f in f0_track(x, sr, hop=hop) + [(None, 1e9)]:
        if f and f < floor_hz:
            cur.append((t, f)); gap = 0.0; continue
        if not f and cur and gap + hop <= bridge:
            gap += hop; continue
        if cur and cur[-1][0] - cur[0][0] + hop >= min_sec:
            runs.append((cur[0][0], cur[-1][0] + 0.03, min(f for _, f in cur)))
        cur, gap = [], 0.0
    return runs


def pitch_range_st(x, sr):
    """一句话的语气起伏：浊音基频 5%–95% 分位之间差几个半音（平铺直叙的念稿小，像孩子说话那样有起有落就大）。
    浊音太少（不到 0.3 秒）返回 None。"""
    f = np.array([v for _, v in f0_track(x, sr) if v])
    if len(f) < 300:
        return None
    lo, hi = np.percentile(f, [5, 95])
    return float(12 * np.log2(hi / lo))


def pitch_median_hz(x, sr):
    f = [v for _, v in f0_track(x, sr) if v]
    return float(np.median(f)) if f else None


def weak_chars(x, sr, items):
    """吞字：items 是 [{"text", "t0", "t1"}]（在 x 上的逐字时间，配音时逐句对齐、回转核对过的那份）。
    返回 [(下标, 说明)]：时长 < 50ms 且不是被对齐器并进邻字的，或时长够但能量比所有字的中位数低 18dB 以上的。
    配音生成（整段拼好后）和成片旁白检查用同一个函数，判断才一致。"""
    def db(seg): return 20 * np.log10(np.sqrt((seg ** 2).mean()) + 1e-12) if len(seg) else -240.0
    x = x.mean(1) if x.ndim > 1 else x
    for it in items:
        it["dur"], it["db"] = it["t1"] - it["t0"], db(x[int(it["t0"] * sr):int(it["t1"] * sr)])
    med = float(np.median([it["db"] for it in items]))
    med_dur = float(np.median([it["dur"] for it in items if len(it["text"]) == 1]))
    w = int(0.01 * sr)

    def merged(k):
        """对齐器偶尔把读得轻快的字压成 0ms、把它的声音算给邻字（实测「亮不亮」：「不」0ms，后一个「亮」0.48s，是中位数的 2 倍）。
        邻字时长 ≥ 1.6 倍中位数、且那一段 80% 以上都在正常响度，就算并进去了；真吞掉的字不会让邻字变长。"""
        for j in (k - 1, k + 1):
            if 0 <= j < len(items) and items[j]["dur"] >= 1.6 * med_dur:
                seg = x[int(items[j]["t0"] * sr):int(items[j]["t1"] * sr)]
                frames = [db(seg[i:i + w]) for i in range(0, max(0, len(seg) - w), w)]
                if frames and sum(f > med - 18 for f in frames) >= 0.8 * len(frames):
                    return True
        return False

    return med, [(k, f"「{it['text']}」@{it['t0']:.2f}s 时长{it['dur'] * 1000:.0f}ms 能量{it['db']:.0f}dB") for k, it in enumerate(items)
                 if (it["dur"] < 0.05 and not merged(k)) or (it["dur"] >= 0.05 and it["db"] < med - 18)]


def zero_dropouts(x, sr, items=(), joints=(), min_sec=0.005, side_db=-40.0):
    """字中间掉音：≥ min_sec 的全零段，两侧 20ms 都在发声（> side_db）。返回 [(起点秒, 时长秒)]。
    TTS 在停顿处本来就输出全零，下面两种不算：
    - 句与句的接缝处（joints：两段配音首尾相接的时刻，前后 10ms）留下的是配音自带的句间静音（E01 第 27/28 句）；
    - 一大半落在两个字之间的（items：x 上的逐字时间 [{"t0", "t1"}]，和吞字检查同一份）：那是字间的停顿。逗号前的字收得快，
      全零段前 20ms 里还剩 -34dB，原来照样算掉音（e03-coldest 成片 v1「皮开尔文，那是」的逗号停顿 294ms，只有 6ms 落在「那」里）。
    对齐的字范围常会多划进停顿，所以只靠逐字时间也不够，两侧发声这一条照留。"""
    def db(seg): return 20 * np.log10(np.sqrt((seg ** 2).mean()) + 1e-12) if len(seg) else -240.0
    x = x.mean(1) if x.ndim > 1 else x
    edge = np.diff(np.concatenate([[0], (np.abs(x) < 1e-7).astype(np.int8), [0]]))
    w2, out = int(0.02 * sr), []
    for i, j in zip(np.flatnonzero(edge == 1), np.flatnonzero(edge == -1)):
        a, b = i / sr, j / sr
        if j - i < int(min_sec * sr) or any(a - 0.01 <= jt <= b + 0.01 for jt in joints):
            continue
        if db(x[max(0, i - w2):i]) <= side_db or db(x[j:j + w2]) <= side_db:
            continue
        inside = sum(max(0.0, min(b, it["t1"]) - max(a, it["t0"])) for it in items)
        if items and inside < 0.5 * (b - a):
            continue
        out.append((a, b - a))
    return out


def voiced_flatness(x, sr):
    """说话时的「沙沙声」：浊音帧 1–4kHz 的谱平坦度中位数（谐波之间被噪声填平时变大）。
    干净的童声真人录音约 0.03–0.045；用户听出「一开口就有背景噪声、说完就没」的配音 0.11–0.18，听着干净的 0.04–0.09。
    DNSMOS 的 BAK 对这种叠在说话声上的噪声不敏感（E01 v7–v14），所以另用这个量。"""
    x = np.asarray(x, dtype=np.float64)
    x = x.mean(1) if x.ndim > 1 else x
    W = int(0.032 * sr); H = W // 2
    if len(x) < 2 * W:
        return 0.0
    win = np.hanning(W)
    fr = np.array([x[i:i + W] * win for i in range(0, len(x) - W, H)])
    S = np.abs(np.fft.rfft(fr, axis=1)) ** 2
    f = np.fft.rfftfreq(W, 1 / sr)
    lv = 10 * np.log10(S.sum(1) + 1e-20)
    Sv = S[lv > lv.max() - 25]
    band = (f > 1000) & (f < 4000)
    return float(np.median([np.exp(np.mean(np.log(s[band] + 1e-20))) / np.mean(s[band]) for s in Sv]))


# ---------- 声音一致：回声、基础响度、频谱明暗（见 VOICE_PIPELINE.md） ----------
def _env_db(x, sr, hop=0.005):
    h = int(hop * sr); n = len(x) // h
    return 20 * np.log10(np.sqrt((x[: n * h].reshape(n, h) ** 2).mean(1)) + 1e-9), hop


def pause_points(words, start=0.0, end=None, min_pause=0.12):
    """一句里的停顿点（相对 start 的秒数）：词尾后面至少 min_pause 秒没有下一个词，再加句末"""
    ws = [w for w in words if w["start"] >= start - 1e-3 and (end is None or w["end"] <= end + 1e-3)]
    offs = [w["end"] - start for a, w in enumerate(ws[:-1]) if ws[a + 1]["start"] - w["end"] >= min_pause]
    return offs + ([ws[-1]["end"] - start] if ws else [])


BREAK_PUNCT = "，、：；,;:"   # 句内该停一下的标点（句号、问号、叹号是句子之间，另有停顿）


def _marks(words, text):
    """marks[i] = 第 i 个词后面跟着的标点（句内停顿和句末标点）；words 和 text 对不上（数字念法、多出的字）时返回 None"""
    import unicodedata
    marks, k, buf = [], 0, ""
    for ch in text:
        if ch in BREAK_PUNCT or ch in "。？！.?!":
            if marks and not buf:
                marks[-1] += ch
            continue
        # 其余标点、符号、空白（引号、括号、书名号、连字符「GPT-3」……）对齐前都去掉了，这里也跳过
        if unicodedata.category(ch)[0] in "PSZ" or not ch.strip() or k >= len(words):
            continue
        buf += ch
        if buf == words[k]["text"]:
            marks.append(""); k += 1; buf = ""
        elif not words[k]["text"].startswith(buf):
            return None
    return marks if k == len(words) else None


def _ctx(words, i):
    return "".join(w["text"] for w in words[max(0, i - 4): i + 1]), "".join(w["text"] for w in words[i + 1: i + 4])


DRAWL = {"minSec": 0.42, "ratio": 2.2}   # 字拖长的默认门槛，voice.json 的 drawl 可以改（minSec 填 0 表示不查）


def drawls(words, text, min_sec=DRAWL["minSec"], ratio=DRAWL["ratio"]):
    """字拖长：句中一个字后面没有标点，对齐出来的时长 ≥ min_sec 秒，而且 ≥ ratio 倍这条配音单字时长的中位数。返回 [(前文, 后文, 秒)]。
    用户 2026-11-10 听 E04 样片「天黑不天黑都一样」：听着在「黑」后面断开了，其实没有静音（phrasing 的 stray 抓不到），是「黑」拖了 0.56 秒，
    这一段别的字中位 0.24 秒。拖长和停错一样，听着都是断在没有标点的地方。
    只看单字的词（英文、数字连成一个词的时长不能按一个字比）；最后一个字是句末，拖长是正常收尾，不查。
    words 和 text 对不上时返回 []，不拦。"""
    if not min_sec or len(words) < 3:
        return []
    marks = _marks(words, text)
    if marks is None:
        return []
    dur = [w["end"] - w["start"] for w in words]
    single = [d for w, d in zip(words, dur) if len(w["text"]) == 1]
    if len(single) < 3:
        return []
    med = float(np.median(single))
    return [(*_ctx(words, i), round(dur[i], 2)) for i in range(len(words) - 1)
            if not marks[i] and len(words[i]["text"]) == 1 and dur[i] >= min_sec and dur[i] >= ratio * med]


def phrasing(x, sr, words, text, stray=0.26, miss=0.06, floor_db=35.0, drawl=None):
    """断句：一句里每两个字之间最长的一段静音（前一个字的中点到后一个字的中点，比最响处低 floor_db 算静音）。
    返回 (stray, missed)，每项是 [(前文, 后文, 秒, 类)]：
      stray：断在了没有标点的地方，两类——
        「停」：没有标点却停了 ≥ stray 秒（「你还真猜对了……一半」0.29、「原地转圈……圈」0.34）。门槛 0.26：下一个字是 b/d/g/z 这类塞音时，
          闭口那一下也是静音，0.20–0.25 秒常见（PR #59 审查在 989 条缓存上量到）；
        「拖」：没有静音，但字拖长了（drawls，「天黑……不天黑」的「黑」0.56 秒），秒数是这个字的时长。drawl 是 voice.json 的 drawl（minSec、ratio），
          不给时用 DRAWL；
      missed：逗号、顿号、冒号、分号处静音不到 miss 秒，一口气念了过去（「这一句只是他们觉得，并没有证明」逗号处 0），类是「连」。
    用户 2026-11-10 听 E04 样片：该断的地方不断，不该断的地方断了。样片量出来 289 个逗号里 124 个没停，没标点却停了 0.2 秒以上的 9 处。
    words 和 text 对不上（数字念法、多出的字）时返回 ([], [])，不拦。"""
    x = np.asarray(x, dtype=np.float64); x = x.mean(1) if x.ndim > 1 else x
    if not words:
        return [], []
    marks = _marks(words, text)
    if marks is None:
        return [], []
    e, hop = _env_db(x, sr); quiet = e < e.max() - floor_db
    mid = lambda w: (w["start"] + w["end"]) / 2

    def longest(t0, t1):
        best = cur = 0
        for q in quiet[max(0, int(t0 / hop)): int(t1 / hop)]:
            cur = cur + 1 if q else 0; best = max(best, cur)
        return best * hop

    st, ms = [], []
    for i in range(len(words) - 1):
        g = longest(mid(words[i]), mid(words[i + 1]))
        if not marks[i] and g >= stray:
            st.append((*_ctx(words, i), round(g, 2), "停"))
        elif marks[i] and marks[i][-1] in BREAK_PUNCT and g < miss:
            ms.append((*_ctx(words, i), round(g, 2), "连"))
    d = {**DRAWL, **(drawl or {})}
    seen = {a for a, _, _, _ in st}
    st += [(a, b, g, "拖") for a, b, g in drawls(words, text, d["minSec"], d["ratio"]) if a not in seen]  # 同一处又停又拖只记一次
    return st, ms


def stray_text(items):
    """断错地方的说明：「天黑|不天」拖长 0.56s、「猜对了|一半」停了 0.29s"""
    return "、".join(f"「{a}|{b}」{'拖长' if k == '拖' else '停了'} {g:.2f}s" for a, b, g, k in items)


def stray_excess(items, stray=0.26, drawl=None):
    """断错得多厉害：每处秒数除以它那一类的门槛，取最大。试满都断错时挑它最小的一条当退路"""
    lim = {"停": stray, "拖": {**DRAWL, **(drawl or {})}["minSec"] or 1.0}
    return max(g / lim[k] for _, _, g, k in items)


def echo_ms(x, sr, offsets, drop=20.0):
    """回声：每个停顿点声音从最响处衰减 drop dB 要多少毫秒，取中位数（干声约 60–90ms，录在有回声的房间里 150–300ms）。
    用户听 E01 v16：一句有回音一句没有——参考音录在有回声的房间，每句学到的回声多少不一"""
    x = np.asarray(x, dtype=np.float64); x = x.mean(1) if x.ndim > 1 else x
    e, hop = _env_db(x, sr); out = []
    for t in offsets:
        i0, i1 = max(0, int((t - 0.08) / hop)), min(len(e), int((t + 0.03) / hop))
        if i1 <= i0:
            continue
        pk = i0 + int(np.argmax(e[i0:i1])); lim = min(len(e), pk + int(0.3 / hop))
        below = np.where(e[pk:lim] < e[pk] - drop)[0]
        out.append(300.0 if not len(below) else below[0] * hop * 1000)
    return float(np.median(out)) if out else 0.0


def active_level_db(x, sr):
    """基础响度：发声部分（比最响的 10ms 低 26dB 以内）的均方根，dBFS。句内轻重不影响它"""
    x = np.asarray(x, dtype=np.float64); x = x.mean(1) if x.ndim > 1 else x
    h = int(0.01 * sr); n = len(x) // h
    if n == 0:
        return -120.0
    lv = np.sqrt((x[: n * h].reshape(n, h) ** 2).mean(1)); a = lv > lv.max() * 10 ** (-26 / 20)
    return float(20 * np.log10(np.sqrt((lv[a] ** 2).mean()) + 1e-12))


BANDS = [(80, 160), (160, 315), (315, 630), (630, 1250), (1250, 2500), (2500, 5000), (5000, 10000)]


def ltas(x, sr):
    """长期平均频谱（倍频程，dB，相对总能量）：句与句的明暗差就看它"""
    x = np.asarray(x, dtype=np.float64); x = x.mean(1) if x.ndim > 1 else x
    S = np.abs(np.fft.rfft(x)) ** 2; f = np.fft.rfftfreq(len(x), 1 / sr); tot = S.sum() + 1e-20
    return np.array([10 * np.log10(S[(f >= a) & (f < b)].sum() / tot + 1e-20) for a, b in BANDS])


def spectral_match(x, sr, target, max_db=2.0):
    """把一句的长期平均频谱轻轻拉向 target（倍频程平滑增益，每带最多 ±max_db），消掉残余的明暗差"""
    x = np.asarray(x, dtype=np.float64)
    g_db = np.clip(np.asarray(target) - ltas(x, sr), -max_db, max_db)
    X = np.fft.rfft(x); f = np.fft.rfftfreq(len(x), 1 / sr)
    centers = np.array([np.sqrt(a * b) for a, b in BANDS])
    g = 10 ** (np.interp(np.log2(np.maximum(f, 1)), np.log2(centers), g_db) / 20)
    y = np.fft.irfft(X * g, len(x))
    return (y * np.sqrt((x ** 2).mean() / ((y ** 2).mean() + 1e-20))).astype(np.float32)  # 总能量不变（响度另外统一）


# ---------- 语气：韵律量和按语气目标打分（每句候选里挑一条） ----------
def prosody(x, sr, words):
    """音区（中位基频 Hz）、句内起伏（半音）、语速（字/秒，按对齐算）、句末升降（最后 0.4 秒浊音基频斜率，半音/秒）"""
    x = np.asarray(x, dtype=np.float32); x = x.mean(1) if x.ndim > 1 else x
    tr = [(t, f) for t, f in f0_track(x, sr) if f]
    f0 = np.array([f for _, f in tr]) if tr else np.array([0.0])
    med = float(np.median(f0)) if tr else 0.0
    rng = float(12 * np.log2(np.percentile(f0, 95) / np.percentile(f0, 5))) if len(f0) > 60 else 0.0
    chars = sum(len(w["text"]) for w in words); span = (words[-1]["end"] - words[0]["start"]) if words else 1.0
    tail = [(t, 12 * np.log2(f / med)) for t, f in tr if words and t >= words[-1]["end"] - 0.4] if med else []
    slope = float(np.polyfit([t for t, _ in tail], [s for _, s in tail], 1)[0]) if len(tail) > 20 else 0.0
    # 句首、句尾 0.3 秒浊音的中位基频：量句与句之间的音高「重新起头」有多大（E01 句首比上一句句尾平均高 6 个半音，听着像一句一句分开说）
    start = float(np.median([f for t, f in tr if t < tr[0][0] + 0.3])) if tr else 0.0
    endf0 = float(np.median([f for t, f in tr if t > tr[-1][0] - 0.3])) if tr else 0.0
    return {"f0": med, "range": rng, "rate": chars / max(span, 0.3), "end": slope, "start": start, "endf0": endf0, "artRate": art_rate(words)}


def flow_cost(p, prev, flow, base_rate, tone_rate=None):
    """和上一句接不接得上（越小越好）：句首比上一句句尾高出多少半音（超过 maxReset 才罚），
    语速离这一集的基准多远（语气目标里没写语速的句子，超过 rateTol 才罚）。flow 是 voice.json 的 flow"""
    if not flow:
        return 0.0
    c = 0.0
    if prev and prev.get("endf0") and p.get("start"):
        reset = abs(12 * np.log2(p["start"] / prev["endf0"]))
        c += flow.get("resetWeight", 1.0) * (max(0.0, reset - flow.get("maxReset", 4.0)) / 2.0) ** 2
    if base_rate and tone_rate is None and p.get("rate"):
        dev = abs(p["rate"] / base_rate - 1)
        c += flow.get("rateWeight", 1.0) * (max(0.0, dev - flow.get("rateTol", 0.12)) / 0.1) ** 2
    return float(c)


def rate_cost(p, prev, rate):
    """挑候选时的语速分（越小越好）：离这个声音的目标语速多远，和上一句选定那条差多少。rate 是 voice.json 的 rate，
    写了 pickWeight 才算。离目标超过 takeTol 的候选前面已经拒掉了；原来过关的候选在语速上一视同仁，挑哪条全看语气分和音色，
    相邻两句一句 3.5 一句 4.5 也算都过（样片快配不挑，各句 2.8–5.4 字/秒、相邻差 20% 以上 26 处，用户：「突然很快很赶，突然又很慢很拖」）。
    - 离目标：(偏差 / pickScale)²，偏差 5% 记 1 分；
    - 和上一句：相差超过 jumpTol 的部分同样按 pickScale 记分（上一句是别人说的，prev 为空，不比）"""
    w = (rate or {}).get("pickWeight", 0)
    if not (w and rate.get("target") and p.get("artRate")):
        return 0.0
    s = rate.get("pickScale", 0.05)
    c = ((p["artRate"] / rate["target"] - 1) / s) ** 2
    if prev and prev.get("artRate"):
        c += (max(0.0, abs(p["artRate"] / prev["artRate"] - 1) - rate.get("jumpTol", 0.06)) / s) ** 2
    return float(w * c)


def tone_cost(p, target, base_f0, base_rate):
    """离语气目标多远（越小越好）：音区偏移（半音）、起伏下限、语速比例、句末上扬/下降"""
    c = 0.0
    if p["f0"] and base_f0 and "register" in target:
        c += ((12 * np.log2(p["f0"] / base_f0) - target["register"]) / 1.5) ** 2
    if "rangeMin" in target:
        c += (max(0.0, target["rangeMin"] - p["range"]) / 2.0) ** 2
    if "rate" in target and base_rate:
        c += ((p["rate"] / base_rate - target["rate"]) / 0.1) ** 2
    if target.get("end") == "rise":
        c += (max(0.0, 2.0 - p["end"]) / 2.0) ** 2
    if target.get("end") == "fall":
        c += (max(0.0, p["end"] + 1.0) / 2.0) ** 2
    return float(c)


_D = "零一二三四五六七八九"


def _cn(n):
    """0–9999 的中文读法（五十、一百零三、一千二百）"""
    if n < 10:
        return _D[n]
    if n < 20:
        return "十" + (_D[n % 10] if n % 10 else "")
    if n < 100:
        return _D[n // 10] + "十" + (_D[n % 10] if n % 10 else "")
    if n < 1000:
        r = n % 100
        return _D[n // 100] + "百" + ("" if r == 0 else ("零" + _D[r] if r < 10 else (_D[r // 10] + "十" + (_D[r % 10] if r % 10 else ""))))
    r = n % 1000
    return _D[n // 1000] + "千" + ("" if r == 0 else ("零" + _cn(r) if r < 100 else _cn(r)))


def read_numbers(s):
    """把阿拉伯数字换成念出来的汉字，回转比对用（ASR 会把念出的数写成汉字或阿拉伯数字）：
    像年份的四位数（1000–2099）一个个念（一九五八），其余按数念（50 → 五十；原来一个个换成「五零」，「试了50次」怎么配都过不了）。
    小数：整数部分照上面念，加「点」，小数部分一位一位念（0.62 → 零点六二）。原来小数点两边各算一个数（0.62 → 零.六十二），
    稿子念「零点六二」、识别写「0.62」就对不上，e10-words 成片两句试满种子都过不了（总混识别写阿拉伯数字，干声写汉字）"""
    import re as _re
    s = _re.sub(r"(\d+)\.(\d+)", lambda m: read_numbers(m[1]) + "点" + "".join(_D[int(c)] for c in m[2]), s)
    return _re.sub(r"\d+", lambda m: "".join(_D[int(c)] for c in m[0]) if len(m[0]) == 4 and 1000 <= int(m[0]) <= 2099 or len(m[0]) > 4 or m[0].startswith("0") and len(m[0]) > 1
                   else _cn(int(m[0])), s)


def pinyin_syllables(s):
    """回转比对用：逐字转拼音（不带声调），拉丁字母原样。同音字（成/乘）算一致，读错的音仍算错，
    只有前后鼻音不分（以 ng 结尾的都去掉 g 再比：in/ing、en/eng、an/ang、ian/iang、uan/uang 按前鼻音算一样；ong/iong 也折成 on/ion，没有真音节是这样，只和自己相等）：用户 2026-11-16「南方孩子本来就不太分得清前后鼻音，
    偶尔的瑕疵还能带来真实感和童真感」。E07 成片「考零格」听成「考林格」，一句试满 30 个种子都没过，配音白等了几个小时。"""
    from pypinyin import lazy_pinyin
    return [_fold_ng(x) for x in lazy_pinyin(read_numbers(s.lower()), errors=lambda x: list(x))]


def _fold_ng(x):
    return x[:-1] if len(x) > 2 and x.endswith("ng") else x


class Heard(str):
    """识别出来的一个字的拼音：本身是按上下文的读音（和 pinyin_syllables 一样），alts 是这个字在词表里用到过的读音（phrase_readings，同样去声调、前后鼻音不分）。
    和稿子的拼音比时（==、!=、两串比），稿子那个字的读音落在 alts 里就算对上。只放宽识别这一边：稿子写的字照上下文定一个读音。
    右边是 str 的子类、又改了比较，Python 先用它的比较，所以 r != h、h == r 都走这里。只拿来比，别放进集合、当字典的键（哈希按本身的读音）"""
    __slots__ = ("alts",)

    def __new__(cls, default, alts=()):
        h = super().__new__(cls, default)
        h.alts = frozenset(alts) | {default}
        return h

    def __eq__(self, other):
        if isinstance(other, Heard):
            return bool(self.alts & other.alts)
        return isinstance(other, str) and str.__str__(other) in self.alts

    def __ne__(self, other):
        return not self.__eq__(other)

    __hash__ = str.__hash__


# 识别那一边不放宽的字：高频虚词。配音把一个字念糊了，识别最常写成这几个字，它们的另一个读音又正好是常用字的音
# （稿子「第一」念糊成 de、识别写「的一」，的有 dí 这个音；「一块儿」写成「一会儿」，会计的会念 kuài）。
# 再加几个另一个读音很少用、识别几乎不会照它写的常用字（不 fǒu、大 dài、说 shuì、数 shuò、度 duó、提 dī、给 jǐ、从 zòng）：
# 放宽它们没有好处，只会放过送气不送气、韵母念短这类念糊（「带着」写成「大着」、「是否」写成「是不」）。这些字照上下文的读音比
HEARD_STRICT = set("的了着地得和还会都么呢哪吗吧啊呀不大说数度提给从")
_PHRASE_READINGS = None


def phrase_readings(ch):
    """这个字在拼音库词表里真用到过的读音（去声调、前后鼻音不分）。字典里收的古旧、生僻读音（也 yì、有 wěi、儿 rén、年 níng）词表里没有用到，不算"""
    global _PHRASE_READINGS
    if _PHRASE_READINGS is None:
        try:
            from pypinyin.constants import PHRASES_DICT
            from pypinyin.contrib.tone_convert import to_normal
        except ImportError:  # 自测的假配音环境里 pypinyin 是桩（qa/fixtures/fake_voice.py）：没有词表，不放宽
            PHRASES_DICT, to_normal = {}, None
        idx = {}
        for w, pys in PHRASES_DICT.items():
            if len(w) == len(pys):
                for c, py in zip(w, pys):
                    idx.setdefault(c, set()).add(_fold_ng(to_normal(py[0])))
        _PHRASE_READINGS = idx
    return _PHRASE_READINGS.get(ch, set())


def heard_syllables(s):
    """回转比对时识别出来的那一边转拼音：和 pinyin_syllables 一样逐字转、数字按念法、前后鼻音不分，另外多音字的常用读音都算。
    识别写出来的同音别字如果是多音字，按上下文挑的读音可能和稿子不一样：e07-fur 稿子写「黏成」nián，识别写「粘成」，粘按上下文念 zhān，
    种子试满也过不了。只放宽「识别出来的字是多音字、其中一个读音和稿子的字一样」这一种：读音只认拼音库词表里真用到过的（phrase_readings），
    高频虚词不放宽（HEARD_STRICT）；不是多音字的照旧按读音比（一成 / 一层仍算错），稿子那一边照上下文定一个读音"""
    from pypinyin import lazy_pinyin
    text = read_numbers(s.lower())
    out = [_fold_ng(x) for x in lazy_pinyin(text, errors=lambda x: list(x))]
    if len(out) != len(text):  # 一个字一个音节对不上（不该发生）：不放宽，照 pinyin_syllables 比
        return out
    res = []
    for ch, d in zip(text, out):
        alts = phrase_readings(ch) if "一" <= ch <= "鿿" and ch not in HEARD_STRICT else set()
        res.append(Heard(d, alts) if alts - {d} else d)
    return res


# 书名号、引号这些也去掉：回转识别会自己加（E04「书名就叫感知机。」听成「书名就叫《感知机》」，字全对，30 个种子却都按念错算）
SAID_PUNCT = r"[，。；：！？、,.;:!?\"“”'‘’（）()《》〈〉「」『』【】…·—\s-]"


def said_text(s):
    """回转比对用的「念出来的字」：先按念法换数字，再去标点（顺序不能反：先去标点「1、1、0」会连成 110，念成「一百一十」；E02 v6 两次栽在这里）。
    配音生成的逐句比对、整段比对和成片旁白检查都用它，口径只有一处"""
    import re as _re
    return _re.sub(SAID_PUNCT, "", read_numbers(str(s).lower()))


def pitch_breaks(x, sr, min_st=14.0, merge=0.05):
    """破音：浊音里相邻两帧（1ms）音高突然跳 min_st 半音以上、又不是正好一个或两个八度（八度跳多半是基频估错，不是声音坏了）。
    用户听 E02 v3「好几处声音畸变」：E02 每分钟 1.9 处，E01 只有 0.3 处，原来没有一项检查管它。返回 [(时刻, 跳了几个半音)]"""
    tr = f0_track(x, sr)
    out, prev = [], None
    for t, f in tr:
        if f and prev and prev[1] and t - prev[0] < 0.012:
            j = abs(12 * np.log2(f / prev[1]))
            if j > min_st and abs(j - 12) > 1.5 and abs(j - 24) > 1.5 and (not out or t - out[-1][0] > merge):
                out.append((round(float(t), 3), round(float(j), 1)))
        prev = (t, f)
    return out


# ---------- 起音收音不硬切、语速一致（用户听 E02 v5：「1:20 有个突兀的声音」「有的地方突然加快语速」） ----------
def hard_edges(x, sr, silent_db=-60.0, loud_db=-35.0, look=0.03):
    """硬切：声音从纯静音一下子起来（前 look 秒都低于 silent_db，下一个 2ms 就到 loud_db 以上），或者说着说着一下子掉进纯静音。
    正常的字头字尾要十几毫秒才起来、落下（「投」从 -56 到 -30 用了 16ms）；E02 v5「权重越大」的「权」2ms 里从静音跳到 -20dB，
    是剪掉开头串进来的多余字时切在了发声处、又没淡入。返回 [(起/收, 时刻, 那 2ms 的峰值 dB)]"""
    x = np.asarray(x, dtype=np.float64); x = x.mean(1) if x.ndim > 1 else x
    w = max(1, int(0.002 * sr)); n = len(x) // w
    if n < 3:
        return []
    db = 20 * np.log10(np.abs(x[: n * w]).reshape(n, w).max(1) + 1e-9)
    k = max(1, int(look / 0.002)); out = []
    for i in range(k, n - k):
        if db[i] > loud_db and db[i - k:i].max() < silent_db:
            out.append(("起", round(i * w / sr, 3), round(float(db[i]), 1)))
        if db[i] > loud_db and db[i + 1:i + 1 + k].max() < silent_db:
            out.append(("收", round((i + 1) * w / sr, 3), round(float(db[i]), 1)))
    return out


def soften_edges(x, sr, ms=10.0):
    """两头各做 ms 毫秒的升余弦淡入淡出：一条配音不管在哪里被剪开，接进成片时都不会「咔」一声"""
    x = np.array(x, dtype=np.float32, copy=True); n = min(len(x) // 4, int(ms / 1000 * sr))
    if n > 1:
        r = (0.5 - 0.5 * np.cos(np.linspace(0, np.pi, n))).astype(np.float32)
        x[:n] *= r; x[-n:] *= r[::-1]
    return x


def art_span(words, gap_cap=0.12):
    """(字数, 嘴在动的秒数)：art_rate 的分子分母"""
    ws = [w for w in words if w.get("text")]
    if not ws:
        return 0, 0.0
    t = sum(w["end"] - w["start"] for w in ws) + sum(min(gap_cap, max(0.0, b["start"] - a["end"])) for a, b in zip(ws, ws[1:]))
    return sum(len(w["text"]) for w in ws), t


def art_rate(words, gap_cap=0.12):
    """说话的语速（字/秒）：只算嘴在动的时间，字间停顿最多算 gap_cap 秒。逗号处的停顿不算进去，
    长句、短句、带逗号和不带逗号的句子才能放在一起比（原来的「字数 / 首字到末字」把停顿算进去，带逗号的句子显得慢）"""
    n, t = art_span(words, gap_cap)
    return n / max(t, 0.3) if n else 0.0


# 短句的语速按区间量（2026-12-14）。对齐器的时间戳是 80ms 一格（Qwen3-ForcedAligner 每个字的时长都是 0.08 秒的整数倍），
# 字少的句子量出来的语速跟着格子跳：同一条配音句首多垫 0/20/40/60ms 静音再对齐，art_rate 最快最慢差多少（缓存里 2026-11-30 以后 238 条）：
# 3–6 个字中位 6.0%、最多 9.3%；7–9 个字 4.0%；10–11 个字 2.9%；21 个字以上 2% 上下。差的一半（±3%）在 6 个字、1.5 秒的句子上约 ±0.045 秒。
# 所以不到 rate.shortChars（默认 10）个字的句子，嘴在动的时长按 ± rate.shortSlack 秒（默认 0.04）的区间算，区间里有一个语速落在容差里就算过：
# 量不准的那一截不算到句子头上（E10 成片一句 7 个字的问句为音色一致重配了两次，每次前 15 个种子里 9 个是「语速不对」，各试满 30 个没配出来）。
# 容差（takeTol、maxDev）不变，长句照原样量；相邻两句差多少（maxJump）、挑候选的语速分（rate_cost）也照原样量，不放宽
def rate_dev(words, rate):
    """语速离 rate.target 差多少（比例，≥0）：art_rate 和目标的偏差；不到 shortChars 个字的句子按 ±shortSlack 秒的时长区间取最接近目标的那一头"""
    n, t = art_span(words)
    T = rate["target"]
    slack = rate.get("shortSlack", 0.04) if n < rate.get("shortChars", 10) else 0.0
    lo, hi = n / max(t + slack, 0.3), n / max(t - slack, 0.3)
    if slack > 0 and lo <= T <= hi:
        return 0.0
    return min(abs(lo / T - 1), abs(hi / T - 1))


# 多音字明显念错（配音挑「判不过、只好用最像的一条」时不要它；旁白检查拦它，speech_check.py 的 0n）：三条都占才算。
# 按同音字判得出（换声母判的不算）；该念的读音比最像的别的读音低 CLEAR_LOW 以上（对数概率）；同一个音色照该念读音配的参照比实测高 CLEAR_GAP 以上
# （参照把识别模型对这个词本来的偏差扣掉）。e07-fur 成片 v1：「长到」实测 −11.5、参照 +4.5，算；「薄薄」实测 −7.7、参照 −6.0（念对的也这样），不算。
# 放在这里不放 polyphone_guard.py：那个文件一改，缓存里所有句子的多音字记号都作废、要重判
CLEAR_LOW, CLEAR_GAP = 5.0, 8.0


def clearly_wrong(r):
    """polyphone_guard.check_sentence 的一条结果是不是明显念错（要带参照判过，没有参照的不算）"""
    return bool(r.get("reviewed", True) and r.get("how") == "同音" and r.get("margin") is not None and r["margin"] <= -CLEAR_LOW
                and r.get("ref") is not None and r["ref"] - r["margin"] >= CLEAR_GAP)


def line_defects(x, sr, words, voice, floor_hz=None):
    """一句配音会被成片旁白检查点名、要换种子重配的几项：掉嗓子、破音、硬切、语速（speech_check.py 0b、0j、0k、0l，同一套函数、同一套阈值）。
    配音生成时每个候选、退路和缓存复查都拿它验收，坏句子在生成时就换种子，不等到混音后的旁白检查（E03 内容定稿后每轮退回都是这几类）。
    words 是这一句的逐字时间（相对这一句）；floor_hz 默认这个声音的 pitchFloorHz，生成时传更严的 GEN_FLOOR。返回问题描述的列表，空 = 都过"""
    out = []
    floor = voice.get("pitchFloorHz", 0) if floor_hz is None else floor_hz
    if floor and (d := pitch_drops(x, sr, floor)):
        out.append("掉嗓子 " + "、".join(f"{a:.2f}–{b:.2f}s 低到 {f:.0f}Hz" for a, b, f in d) + f"（下限 {floor:.0f}Hz）")
    if voice.get("takeNoBreaks") and (b := pitch_breaks(x, sr)):
        out.append("破音 " + "、".join(f"{t:.2f}s 跳 {j:.0f} 半音" for t, j in b))
    if (h := hard_edges(x, sr)):
        out.append("硬切 " + "、".join(f"{k}音 {t:.2f}s {d:.0f}dB" for k, t, d in h))
    R = voice.get("rate") or {}
    if R.get("target") and sum(len(w["text"]) for w in words) >= R.get("minChars", 3):
        if rate_dev(words, R) > R.get("maxDev", 0.10):  # 短句按时长区间量（见 rate_dev）
            out.append(f"语速 {art_rate(words):.2f} 字/秒（目标 {R['target']}，最多差 {R.get('maxDev', 0.10):.0%}）")
    return out


# ---------- 句尾响声 ----------
def _frame_db(x, sr, win=0.04, hop=0.01):
    n, h = int(win * sr), int(hop * sr)
    if len(x) < n:
        return np.zeros(0), np.zeros(0)
    idx = np.arange(0, len(x) - n + 1, h)
    c = np.concatenate([[0.0], np.cumsum(np.asarray(x, dtype=np.float64) ** 2)])
    return idx / sr, 10 * np.log10((c[idx + n] - c[idx]) / n + 1e-12)


def tail_burst(x, sr, words, after=0.05, win=0.04, margin_db=4.0):
    """句尾响声：最后一个字说完 after 秒以后，有没有一段 win 秒比这句说话时的中位响度还高 margin_db。
    E07 成片 7:04：爸爸「合着乙能只投个零头了」最后一个字说完以后一下响声，用户听成咳嗽；别的关卡（回转识别、掉音、硬切）都不看字说完以后的那一段。
    x 是这一句的声音（到下一句开口之前），words 是这一句的逐字时间（相对 x）。返回 (时刻, 比说话中位响度高几 dB)，没有返回 None"""
    if not words:
        return None
    t, lv = _frame_db(x, sr, win)
    if not len(t):
        return None
    a, b = words[0]["start"], words[-1]["end"]
    sp = lv[(t >= a) & (t + win <= b)]
    sp = sp[sp > sp.max() - 35] if len(sp) else sp   # 只算嘴在动的帧
    tail = (t >= b + after)
    if not len(sp) or not tail.any():
        return None
    med = float(np.median(sp))
    k = np.where(tail & (lv > med + margin_db))[0]
    return (round(float(t[k[0]]), 3), round(float(lv[k].max() - med), 1)) if len(k) else None


def trim_tail(x, sr, words, keep=0.12, fade=0.04):
    """把句尾剪到最后一个字说完 keep 秒，末尾 fade 秒淡出（句间停顿拼接时另补）"""
    end = min(len(x), int((words[-1]["end"] + keep) * sr))
    y = np.array(x[:end], dtype=x.dtype, copy=True)
    n = min(len(y), int(fade * sr))
    if n:
        y[-n:] = y[-n:] * np.linspace(1.0, 0.0, n, dtype=np.float32)
    return y


# ---------- 变速不变调（旁白检查自测的注入用它造「换了个嗓子」的声音；VOICE_PIPELINE.md「像同一个人」） ----------
def stretch(x, rate, sr, frame=0.03, tol=0.012):
    """WSOLA 变速不变调：rate > 1 变快（时长 ÷ rate），< 1 变慢。frame 秒汉宁窗、半帧重叠，每帧在 ±tol 秒里找和上一帧接得最顺的位置。
    试过拿它把每句语速拉齐（±12% 以内 DNSMOS 和沙沙声都不变差），但盲听输给了原样，配音流程里不用；现在只给自测注入用"""
    x = np.asarray(x, dtype=np.float64)
    if abs(rate - 1) < 1e-3 or len(x) < int(0.2 * sr):
        return x.astype(np.float32)
    N = int(frame * sr) // 2 * 2; Hs = N // 2; Ha = Hs * rate; T = int(tol * sr)
    win = np.hanning(N)
    y = np.zeros(int(len(x) / rate) + 2 * N); wsum = np.zeros_like(y)
    xp = np.pad(x, (T, N + T + int(Ha) + 2))
    prev, k = 0, 0
    while True:
        out_pos, nominal = k * Hs, int(round(k * Ha))
        if nominal + N > len(x) + N // 2 or out_pos + N > len(y):
            break
        best = 0
        if k:
            nat = xp[T + prev + Hs:T + prev + Hs + N]  # 上一帧顺着往后走半帧的那段（自然延续）
            seg = xp[nominal:nominal + 2 * T + N]
            if len(seg) < N + 2 * T or len(nat) < N:
                break
            c = np.correlate(seg, nat, mode="valid") / (np.sqrt(np.convolve(seg ** 2, np.ones(N), "valid")) + 1e-9)
            best = int(np.argmax(c)) - T
        start = nominal + best
        y[out_pos:out_pos + N] += xp[T + start:T + start + N] * win; wsum[out_pos:out_pos + N] += win
        prev = start; k += 1
    return (y / np.maximum(wsum, 1e-3))[:int(len(x) / rate)].astype(np.float32)
