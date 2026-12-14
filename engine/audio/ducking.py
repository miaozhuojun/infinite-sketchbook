"""说话时书写声让一让：算书写声每个采样压低多少 dB（mix.py 用它；qa/selftest.mjs 有单元检查）。

- 说话时压低 foleyDuck 倍的 duckDb（duck_raw：说话的地方是 duckDb，句间短停顿按 duckHoldGap 也算），和音乐一样做 0.25 秒平滑；
- foleyLead（秒）：平滑前把压低的区间前后各放宽这么多，开口那一刻已经压满。代价是短停顿里笔声回不满：停不到约 0.5 秒
  （2 × foleyLead + 0.25 秒平滑）的地方笔声比原来低（合成数据：停 0.4 秒最多 -3.6dB、停 0.3 秒 -7.2dB）；私有配置的 duckHoldGap
  比这长时，这些停顿本来就整段压着，没有差别。原来平滑窗以开口时刻为中心，开口时书写声只压下去一半，
  句首的辅音最弱，正好被盖住（E10 成片总混回转一轮轮点名约十处干声对、总混错的字，
  都在句首或紧跟逗号、正好在写字；分镜一改笔画挪了位置，配音没动的句子又被点名，一次重跑 35 分钟）；
- foleyOnset {db, sec, quietSec}：每次开口（人声 10ms 电平高于全片峰值 -40dB 算在发声，前面至少静了 quietSec 秒；句首、逗号后重新开口都算）
  从开口前 0.03 秒到开口后 sec 秒，书写声再压 db，30ms 平滑过渡。说话中间、长停顿里不受影响，笔声整体还在。
  foleyDuck 写 0（说话时书写声不让）时这一项也不做；文件开头 quietSec 秒以内的开口不算（前面没有够长的静音可比）。

拿 E10 定稿的分镜试（2026-12-14，笔画整体挪 0/±30/+70 帧，各混一遍）：正在写字时的开口（每种 80–110 处），前 0.15 秒 1–8kHz（辅音所在）
人声比书写声高的中位从 30–31dB 到 36–37dB、10% 分位从 15–19dB 到 21–25dB，低于 15dB 的从 5–10 处到 2–3 处；书写声全片响度（相对人声）
-35.8 → -36.0 LU，说话时 -36.0 → -36.3，停顿里不变。逐句回转在这几份总混上原来就几乎不错（书写声正常和加 6dB 都是 0–1 句），改了没有变差。
"""
import numpy as np
from scipy.ndimage import minimum_filter1d, uniform_filter1d


def onsets(voice, sr, quiet_sec=0.15):
    """人声每次开口的采样号：从不发声变成发声，而且前面至少静了 quiet_sec 秒"""
    h = int(0.01 * sr)
    lv = 10 * np.log10(uniform_filter1d(np.asarray(voice, dtype=np.float64) ** 2, h) + 1e-12)
    act = lv > lv.max() - 40
    qn = int(quiet_sec * sr)
    cs = np.concatenate([[0], np.cumsum(~act)])
    rise = np.flatnonzero(act[1:] & ~act[:-1]) + 1
    return rise[(rise >= qn) & (cs[rise] - cs[np.maximum(0, rise - qn)] == qn)]


def foley_db(voice, duck_raw, au, sr):
    """→ (书写声每个采样压低多少 dB, 开口次数)。duck_raw：说话处是 duckDb、别处是 0（未平滑）"""
    k = int(0.25 * sr)
    lead = float(au.get("foleyLead") or 0)
    d = minimum_filter1d(duck_raw, 2 * int(lead * sr) + 1) if lead > 0 else duck_raw
    out = uniform_filter1d(d, k, mode="constant") * au["foleyDuck"]
    on = au.get("foleyOnset") or {}
    if not (on.get("db") and on.get("sec") and au["foleyDuck"]):
        return out, 0
    idx = onsets(voice, sr, float(on.get("quietSec", 0.15)))
    dip = np.zeros(len(out))
    for i in idx:
        dip[max(0, i - int(0.03 * sr)):min(len(out), i + int(float(on["sec"]) * sr))] = float(on["db"])
    return out + uniform_filter1d(dip, int(0.03 * sr), mode="constant"), len(idx)
