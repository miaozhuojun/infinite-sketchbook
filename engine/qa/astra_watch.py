"""看样片：让能看视频、听声音的大模型（默认 GPT-6.3 Astra，经本机 Codex 命令行）像零基础的观众那样把粗样片看一遍，
按时间记下哪里没看懂、哪里说的和画的对不上，给内容那一轮（make-episode 第 4、5 步）当意见。

为什么要它：静帧审稿看的是每句画完那一刻的图，看不到笔跟不跟得上话、镜头动得晕不晕、一段连着看跟不跟得上；
理解度测试者读的是截图和旁白原文，也不是真看片。它是真看、真听的那一个。2026-12-12 拿 E09 成片的 70 秒试：
「报五个答案，有一个对就算对」只说没画、换节时镜头又移又放大，两处已知的小毛病它都点到了；也有几条是只看一段、没有前文造成的，
所以这里每段都给它前面几段的旁白原文。

不拦片子：样片阶段不设质量关卡（2026-11-21），这里只出意见，退出码总是 0。

用法：python qa/astra_watch.py <样片.mp4> <样片时间线.json> <分镜.beats.json> <输出目录> [--jobs 4] [--seg 150] [--only 1,3] [--plan]
  - 按节切成两分钟上下一段（--seg 秒；节太长就在句子开头切，最后剩一小截并进前一段），片尾资料卡不看；最多 --jobs 段同时看。
    每段给它这一集要回答的问题、前面几段的旁白原文（当作它已经看过）、这一段的字幕原文和时间
  - 让它用 Codex 的看视频工具（video_understanding）按顺序 2 帧/秒、画面和声音一起看完，只在起疑的地方放慢细看，次数有上限：
    不限的话它会把每一秒都按 10 帧/秒复查一遍（70 秒用掉 160 万输入 token）
  - 从 codex 的输出里核它真看了哪几秒、听没听声音：画面或声音看了不到八成的段，记成「没看全」
  - 输出目录里写 notes.json（逐条意见，带全片时间和那一句旁白）、notes.md（给人和审稿 agent 读）。
    同一段画面、同一份提示看过就用缓存（engine/out/astra-watch/）
  - --plan 只打切段的结果，不送；--only 只看第几段（试的时候用）
  - 没装 codex、连不上、额度用完：记一条 [警告]、写明原因
联网和审听（tts/astra_listen.py）一样：默认把代理环境变量去掉再跑 codex，要保留设 ASTRA_KEEP_PROXY=1。
送出去的是样片的画面和声音、旁白原文和这一集要回答的问题。要用别的模型设 ASTRA_MODEL，codex 不在 PATH 上设 ASTRA_CODEX。
"""
import argparse
import atexit
import hashlib
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import imageio_ffmpeg

PROMPT_VERSION = 2  # 改了提示或判法就加一，缓存跟着作废
CONTENT_KINDS = ["没懂", "靠猜", "前后矛盾", "说写对不上", "画面落后", "画面抢先", "太快", "太满", "拖"]
PROXY_VARS = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy")
FF = imageio_ffmpeg.get_ffmpeg_exe()

ap = argparse.ArgumentParser()
ap.add_argument("video")
ap.add_argument("timeline")
ap.add_argument("beats")
ap.add_argument("outdir")
ap.add_argument("--jobs", type=int, default=int(os.environ.get("ASTRA_JOBS", 4)))
ap.add_argument("--seg", type=float, default=150, help="一段大约多少秒（按节切，节太长在句子开头切）")
ap.add_argument("--timeout", type=float, default=25 * 60, help="一段最多等几秒")
ap.add_argument("--budget", type=float, default=float(os.environ.get("ASTRA_WATCH_BUDGET", 45)) * 60, help="整步最多等几秒：过了就不再送新的段")
ap.add_argument("--model", default=os.environ.get("ASTRA_MODEL", "gpt-6.3-astra"))
ap.add_argument("--cache", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "out", "astra-watch"))
ap.add_argument("--only", default="", help="只看这几段（从 1 数，逗号隔开）")
ap.add_argument("--plan", action="store_true", help="只打切段的结果，不送")
args = ap.parse_args()

def _crash(kind, exc, tb):
    """出了意外（时间线缺字段、ffmpeg 不在……）也不拦样片：记一条警告、写明原因，退出码 0。到这里时 finally 已经杀掉还在跑的 codex"""
    import traceback
    sys.stderr.write("".join(traceback.format_exception(kind, exc, tb)))
    print(f"[警告] 看样片出错，没看完：{exc!r}"[:300], flush=True)
    sys.stderr.flush()
    shutil.rmtree(globals().get("work") or "/nonexistent", ignore_errors=True)
    os._exit(0)


sys.excepthook = _crash
for _sig in (signal.SIGTERM, signal.SIGHUP):  # 被 kill 时也走 finally：codex 在自己的进程组里，收不到发给流水线的信号，要这边去杀
    signal.signal(_sig, lambda *_: sys.exit(0))


def num(x, dflt):
    """模型写的秒数：不是数、NaN、无穷都当没写"""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return dflt
    return v if math.isfinite(v) else dflt


PROMPT = """当前目录里的 clip.mp4 是一集科普视频的第 {k}/{n} 段（全片 {total} 里的 {a}–{b}）。视频是纸上手绘：一支笔边说边画，旁白是一个八岁的男孩，底下有字幕。
这一集要回答的问题：{question}

你扮演第一次看这个系列的成年观众：零基础，但看得认真，会拿前面的数和说法去核后面的话。把这一段真正看完、听完，诚实地说出哪里没看懂、哪里对不上。
看不懂就照实说，不要用自己的知识把片子没讲的步骤补上；看懂了的地方不用夸。

怎么看（用 video_understanding 工具，先 get_metadata）：
- 从头到尾按顺序看：每次一个 10 到 15 秒的窗口，fps 2、resolution 360、modalities 同时要 frames 和 audio，看完一个接着看下一个，不跳过，不只看几帧就猜。
- 只在起了疑心的地方（比如笔好像没跟上旁白、镜头好像晃）放慢细看：fps 不超过 6、窗口不超过 3 秒，整段最多细看 {zooms} 次。
- 只看 clip.mp4，不打开别的文件，不上网。

前面的内容（你已经看过；这里是那几段的旁白原文）：
{before}

这一段的字幕原文（前面是这一段里的秒数；只供你核对听到的，不能代替看和听）：
{lines}

要找的问题，kind 只用这几个词：
- 没懂：从哪一秒开始跟不上，卡在哪个词、哪一步；
- 靠猜：能往下看，但有一步是你自己猜的；
- 前后矛盾：这里说的、画的，和前面说过的对不上（写出前面的原话）；
- 说写对不上：旁白说到的东西画面上没有，或者画面上亮着、写着的和旁白说的不是一回事；
- 画面落后：说到一样东西，笔过了 1.5 秒以上才画到它；画得比说得早很多写「画面抢先」；
- 太快：上一步还没消化，就到了下一步；
- 太满：一屏东西太多，找不到说的是哪个；
- 拖：重复，或者半天没有新东西；
- 制作：镜头晃得晕、字看不清、声音怪（单列，不算内容问题）。
severity 只分两档，「重要」要少而准：
- 重要：这一处会让你对这一集要回答的问题、或者这一段的主要道理看不懂、理解错，或者前后说法真的打架；
- 次要：细节上要自己停下来想一想、补一步，画面早或晚了几秒，说法不够顺。
这是给大众看的科普，不是论文：措辞上的小毛病、你想多知道一点的，不算问题。

只输出一个 JSON 对象，不要别的文字：
{{"notes":[{{"t":开始的秒数,"t2":结束的秒数,"kind":"…","severity":"重要或次要","what":"看到、听到了什么","why":"为什么是问题"}}],
 "learned":"用你自己的话，只用这一段里讲过、画过的，说这一段讲了什么（三四句）",
 "stuck":"看完这一段还没弄懂的问题；没有就写空字符串",
 "watched":"你实际看了哪些秒、听没听到声音；哪样没拿到就直说"}}
没有问题 notes 写空数组。"""


def say(line):
    print(line, flush=True)


def mmss(t):
    return f"{int(t // 60)}:{t % 60:04.1f}"


tl = json.load(open(args.timeline, encoding="utf-8"))
beats = json.load(open(args.beats, encoding="utf-8"))
isnum = lambda v: isinstance(v, (int, float)) and math.isfinite(v)
phrases = sorted((p for p in (tl.get("report") or {}).get("phrases") or [] if p.get("text") and isnum(p.get("at"))), key=lambda p: p["at"])
chapters = sorted((c for c in tl.get("chapters") or [] if isnum(c.get("t"))), key=lambda c: c["t"]) or [{"title": "", "t": 0}]
end = min(float(tl.get("duration") or 0), float((tl.get("endCard") or {}).get("t0") or 1e9))  # 片尾资料卡不看
question = (beats.get("brief") or {}).get("question") or "（没写）"
# 给它看的旁白用字幕（带标点、按屏切好）；没有字幕就用句子（分镜短语连起来，不带标点）
subs = sorted(({"at": float(x["t0"]), "text": x["text"]} for x in tl.get("subtitles") or [] if x.get("text") and isnum(x.get("t0"))), key=lambda x: x["at"]) or phrases
os.makedirs(args.outdir, exist_ok=True)
empty = {"model": args.model, "segments": [], "notes": [], "skipped": None, "tokens": {}}


def finish(res):
    with open(os.path.join(args.outdir, "notes.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    sys.exit(0)


if end <= 1 or not phrases:
    say("[警告] 看样片没跑：时间线里没有时长或逐句的时间（report.phrases）")
    finish({**empty, "skipped": "时间线不全"})


def cut_points():
    """切成两分钟上下一段：先在节的开头切，节太长再在句子开头切；最后剩不到一分钟：并进前一段，并了太长就把这两段在中间的句子开头重切"""
    lo, hi = 60, max(args.seg * 1.4, 90)
    starts = [c["t"] for c in chapters if 0 < c["t"] < end]
    pstarts = [p["at"] for p in phrases if 0 < p["at"] < end]
    cuts, cur = [0.0], 0.0
    while end - cur > hi:
        near = lambda xs: min((x for x in xs if cur + lo <= x <= cur + hi), key=lambda x: abs(x - cur - args.seg), default=None)
        nxt = near(starts) or near(pstarts) or cur + args.seg
        cuts.append(nxt)
        cur = nxt
    if end - cur < lo and len(cuts) > 1:
        prev = cuts[-2]
        mid = min((x for x in pstarts if prev + lo <= x <= end - lo), key=lambda x: abs(x - (prev + end) / 2), default=None)
        if end - prev > hi and mid is not None:
            cuts[-1] = mid
        else:
            cuts.pop()
    return list(zip(cuts, cuts[1:] + [end]))


segs = cut_points()


def at(xs, t):
    """t 落在哪一条（句子或字幕）：开始得最晚、又不晚于 t 的那条"""
    hit = None
    for i, x in enumerate(xs):
        if x["at"] <= t + 0.05:
            hit = i
    return hit


def chap_titles(a, b):
    return [c["title"] for i, c in enumerate(chapters) if c.get("title") and c["t"] < b and (chapters[i + 1]["t"] if i + 1 < len(chapters) else end) > a]


plan = []
for k, (a, b) in enumerate(segs, 1):
    before = "".join(x["text"] for x in subs if x["at"] < a - 0.05)
    if len(before) > 8000:
        before = "……" + before[-8000:]
    mine = [x for x in subs if a - 0.05 <= x["at"] < b]
    lines = "\n".join(f"{max(0.0, x['at'] - a):.1f}：{x['text']}" for x in mine)
    prompt = PROMPT.format(k=k, n=len(segs), total=mmss(end), a=mmss(a), b=mmss(b), question=question, zooms=8,
                           before=before or "（没有，这是开头）", lines=lines or "（这一段没有旁白）")
    plan.append({"k": k, "a": a, "b": b, "chapters": chap_titles(a, b), "prompt": prompt, "lines": len(mine)})
say(f"看样片（{args.model}）：{mmss(end)}，切成 {len(plan)} 段：" + "；".join(f"{p['k']}）{mmss(p['a'])}–{mmss(p['b'])}" + (" " + "、".join(p["chapters"]) if p["chapters"] else "") for p in plan))
if args.plan:
    sys.exit(0)
only = {int(x) for x in args.only.split(",") if x.strip()}
plan = [p for p in plan if not only or p["k"] in only]

codex = shutil.which(os.environ.get("ASTRA_CODEX") or "codex")  # 写了路径也核一下能不能跑
if not codex:
    say("[警告] 看样片没跑：本机没有 Codex 命令行（codex）")
    finish({**empty, "skipped": "没有 codex"})
env = dict(os.environ)
KEEP_PROXY = os.environ.get("ASTRA_KEEP_PROXY") == "1"
if not KEEP_PROXY:
    for v in PROXY_VARS:
        env.pop(v, None)


def reachable():
    """连得上 OpenAI 吗（和 codex 走同一条路：默认不走代理）。连不上时 codex 不报错退出，而是一直「waiting for network」"""
    import ssl
    import urllib.error
    import urllib.request
    opener = urllib.request.build_opener() if KEEP_PROXY else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for url in ("https://chatgpt.com/", "https://api.openai.com/v1/models"):
        try:
            opener.open(urllib.request.Request(url, method="HEAD"), timeout=10)
            return True
        except urllib.error.HTTPError:
            return True
        except ssl.SSLCertVerificationError:
            return True
        except Exception:
            continue
    return False


os.makedirs(args.cache, exist_ok=True)
for d in os.listdir(args.cache):  # 没看成的段留着 codex 的输出（fail-*.jsonl）备查，放三天
    f = os.path.join(args.cache, d)
    if d.startswith("fail-") and time.time() - os.path.getmtime(f) > 3 * 86400:
        os.remove(f)
work = tempfile.mkdtemp(prefix="astra-watch-")
atexit.register(shutil.rmtree, work, True)


def cut(p):
    """这一段截出来、缩到 640 宽、10 帧/秒（看的时候它只取 2 帧/秒，原样送 960×540 只是多传）；返回文件和缓存键"""
    f = os.path.join(work, f"seg{p['k']:02d}.mp4")
    subprocess.run([FF, "-y", "-loglevel", "error", "-ss", f"{p['a']:.3f}", "-i", args.video, "-t", f"{p['b'] - p['a']:.3f}",
                    "-vf", "scale=640:-2", "-r", "10", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                    "-c:a", "aac", "-b:a", "64k", "-ac", "1", f], check=True)
    h = hashlib.sha1(f"{args.model}|{PROMPT_VERSION}|{p['prompt']}|".encode())
    with open(f, "rb") as fh:
        h.update(fh.read())
    return f, h.hexdigest()


results, todo = {}, []
try:
    for p in plan:
        p["file"], p["key"] = cut(p)
        try:
            with open(os.path.join(args.cache, p["key"] + ".json"), encoding="utf-8") as fh:
                results[p["k"]] = json.load(fh)
        except (OSError, ValueError):
            todo.append(p)
except subprocess.CalledProcessError as e:
    shutil.rmtree(work, ignore_errors=True)
    say(f"[警告] 看样片没跑：截不出片段（{e}）")
    finish({**empty, "skipped": "截不出片段"})
n_cached = len(results)
offline = bool(todo) and not reachable()
if offline:
    say("[警告] 看样片：连不上 OpenAI（chatgpt.com、api.openai.com 都不通），这次只用缓存里看过的段")
    todo = []
say(f"  缓存里看过 {n_cached} 段，这次送 {len(todo)} 段（最多 {args.jobs} 段同时看）")


def start(p, tries):
    d = tempfile.mkdtemp(prefix=f"seg{p['k']:02d}-", dir=work)
    job = {"p": None, "d": d, "log": None, "plan": p, "t0": time.time(), "tries": tries, "size": -1}
    try:
        shutil.copy(p["file"], os.path.join(d, "clip.mp4"))
        job["log"] = open(os.path.join(d, "codex.jsonl"), "w")
        job["p"] = subprocess.Popen([codex, "exec", "--json", "--ephemeral", "-m", args.model, "--skip-git-repo-check", "-s", "read-only", "-C", d,
                                     "-o", os.path.join(d, "answer.txt"), "-"], stdin=subprocess.PIPE, stdout=job["log"], stderr=subprocess.STDOUT,
                                    env=env, text=True, start_new_session=True)
        job["p"].stdin.write(p["prompt"])
        job["p"].stdin.close()
    except (OSError, ValueError) as e:
        job["why"] = f"codex 没起来：{e!r}"[:200]
    return job


def stop(job):
    p = job["p"]
    if p is not None and p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            p.kill()
        p.wait()
    if job["log"]:
        job["log"].close()


def stalled(job):
    """半分钟看一眼：输出这半分钟没长、最后还在等网络，才算卡住"""
    if time.time() - job.setdefault("seen", job["t0"]) < 30:
        return False
    job["seen"] = time.time()
    f = os.path.join(job["d"], "codex.jsonl")
    try:
        size = os.path.getsize(f)
        with open(f, "rb") as fh:
            fh.seek(max(0, size - 4000))
            waiting = b"waiting for network" in fh.read()
    except OSError:
        return False
    grew, job["size"] = size != job["size"], size
    return waiting and not grew


def union(spans):
    tot, cur = 0.0, None
    for a, b in sorted(spans):
        if cur and a <= cur[1]:
            cur[1] = max(cur[1], b)
        else:
            if cur:
                tot += cur[1] - cur[0]
            cur = [a, b]
    return tot + (cur[1] - cur[0] if cur else 0)


def read_log(job):
    """从 codex 的输出里读：看视频工具调了哪些窗口（画面、声音各覆盖几秒）、用了多少 token、出了什么错"""
    frames, audio, tokens, errs, calls = [], [], {}, [], 0
    dur = job["plan"]["b"] - job["plan"]["a"]
    try:
        lines = open(os.path.join(job["d"], "codex.jsonl"), encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        lines = []
    for l in lines:
        try:
            e = json.loads(l)
        except ValueError:
            continue
        it = e.get("item") or {}
        if e.get("type") == "item.completed" and it.get("type") == "mcp_tool_call" and str(it.get("tool", "")).endswith("video_view") and not it.get("error"):
            a = it.get("arguments") or {}
            s, t = min(max(num(a.get("start"), 0.0), 0.0), dur), min(max(num(a.get("end"), 0.0), 0.0), dur)  # 只算这一段里面的
            calls += 1
            if t <= s:
                continue
            mods = a.get("modalities") or ["frames", "audio"]
            if "frames" in mods:
                frames.append((s, t))
            if "audio" in mods:
                audio.append((s, t))
        elif e.get("type") == "turn.completed":
            for k, v in (e.get("usage") or {}).items():
                if isinstance(v, (int, float)):
                    tokens[k] = tokens.get(k, 0) + v
        elif e.get("type") in ("error", "turn.failed"):
            errs.append(str(e.get("message") or e.get("error"))[:200])
    return {"frames": union(frames), "audio": union(audio), "calls": calls, "tokens": tokens, "err": errs[-1] if errs else (lines[-1][:200] if lines else "没有输出")}


def parse(job):
    try:
        raw = open(os.path.join(job["d"], "answer.txt"), encoding="utf-8").read()
        obj = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
    except (OSError, ValueError):
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("notes"), list):
        return None
    return obj


queue, running, failed, t_all = [(p, 0) for p in todo], [], [], time.time()
deadline = t_all + args.budget
try:
    while queue or running:
        while queue and len(running) < max(1, args.jobs) and time.time() < deadline:
            running.append(start(*queue.pop(0)))
        if not running:
            break
        time.sleep(2)
        for job in list(running):
            now = time.time()
            if job.get("why"):
                late = False
            elif job["p"].poll() is not None:
                late = False
            elif now - job["t0"] > args.timeout or now > deadline + 600:
                late, job["why"] = True, "超时" if now - job["t0"] > args.timeout else "超了看样片的总时限"
            elif stalled(job):
                late, job["why"] = True, "连不上 OpenAI（codex 一直在等网络）"
            else:
                continue
            stop(job)
            running.remove(job)
            p, mins, log = job["plan"], (now - job["t0"]) / 60, read_log(job)
            got = None if job.get("why") else parse(job)
            if got is not None:
                got.update({"seen": {"frames": round(log["frames"], 1), "audio": round(log["audio"], 1), "calls": log["calls"]},
                            "tokens": log["tokens"], "mins": round(mins, 1), "model": args.model, "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
                results[p["k"]] = got
                dur = p["b"] - p["a"]
                if log["frames"] >= 0.8 * dur and log["audio"] >= 0.8 * dur:  # 没看全的这次照用、不进缓存，下次重看
                    with open(os.path.join(args.cache, p["key"] + ".json"), "w", encoding="utf-8") as fh:
                        json.dump(got, fh, ensure_ascii=False)
                say(f"  第 {p['k']} 段看完（{mins:.1f} 分，看了 {log['calls']} 次，输入 {log['tokens'].get('input_tokens', 0) / 1e6:.2f}M token）：{len(got['notes'])} 条意见")
                shutil.rmtree(job["d"], ignore_errors=True)
                continue
            why = job.get("why") or (log["err"] if job["p"].returncode else "答案不是要的 JSON")
            retry = job["tries"] < 1 and not late and time.time() < deadline
            say(f"  第 {p['k']} 段没看成（{mins:.1f} 分）：{why}" + ("，再试一次" if retry else ""))
            if retry:
                queue.append((p, job["tries"] + 1))
            else:
                keep = os.path.join(args.cache, f"fail-{time.strftime('%Y%m%d-%H%M%S')}-{p['k']}.jsonl")
                try:
                    shutil.copy(os.path.join(job["d"], "codex.jsonl"), keep)
                except OSError:
                    keep = None
                failed.append((p["k"], keep, why))
            shutil.rmtree(job["d"], ignore_errors=True)
finally:
    for job in running:
        stop(job)
    shutil.rmtree(work, ignore_errors=True)
if queue:
    say(f"[警告] 看样片超了总时限（{args.budget / 60:.0f} 分），还有 {len(queue)} 段没送")

# 汇总：每条意见换成全片时间，接上那一句旁白
res = {**empty, "cached": n_cached, "sent": len(todo)}
for p in plan:
    r = results.get(p["k"])
    seg = {"k": p["k"], "a": round(p["a"], 2), "b": round(p["b"], 2), "chapters": p["chapters"], "ok": r is not None}
    if r is None:
        res["segments"].append(seg)
        continue
    dur = p["b"] - p["a"]
    seen = r.get("seen") or {}
    seg.update({"learned": r.get("learned", ""), "stuck": r.get("stuck", ""), "watched": r.get("watched", ""), "seen": seen, "mins": r.get("mins")})
    seg["full"] = seen.get("frames", 0) >= 0.8 * dur and seen.get("audio", 0) >= 0.8 * dur
    for k, v in (r.get("tokens") or {}).items():
        res["tokens"][k] = res["tokens"].get(k, 0) + v
    for n in r.get("notes") or []:
        if not isinstance(n, dict):
            continue
        lt = min(max(num(n.get("t"), 0.0), 0.0), max(dur - 0.1, 0.0))  # 落在这一段里：写出界的不能挂到下一段的句子上
        lt2 = min(max(num(n.get("t2"), lt), lt), dur)
        t, t2 = p["a"] + lt, p["a"] + lt2
        i, j = at(phrases, t), at(subs, t)
        kind = str(n.get("kind", ""))
        res["notes"].append({"t": round(t, 1), "t2": round(t2, 1), "seg": p["k"], "kind": kind, "content": kind in CONTENT_KINDS,
                             "severity": "重要" if str(n.get("severity", "")).startswith("重要") else "次要",
                             "what": str(n.get("what", "")), "why": str(n.get("why", "")), "line": i, "text": subs[j]["text"] if j is not None else ""})
    res["segments"].append(seg)
res["notes"].sort(key=lambda n: n["t"])
if not any(s["ok"] for s in res["segments"]):
    res["skipped"] = "连不上 OpenAI" if offline else f"一段都没看成：{failed[-1][2] if failed else '没有答案'}"

# notes.md：内容上的意见按时间排，重要的在前面单列；制作上的另列（样片不改）
md = [f"# 看样片（{args.model}）", "", f"- 样片：{args.video}", f"- 切成 {len(plan)} 段；问题：{question}",
      f"- 输入 {res['tokens'].get('input_tokens', 0) / 1e6:.2f}M token（缓存命中 {res['tokens'].get('cached_input_tokens', 0) / 1e6:.2f}M），输出 {res['tokens'].get('output_tokens', 0) / 1e3:.1f}K", ""]
content = [n for n in res["notes"] if n["content"]]
other = [n for n in res["notes"] if not n["content"]]


def row(n):
    where = f"{mmss(n['t'])}" + (f"–{mmss(n['t2'])}" if n["t2"] - n["t"] >= 1 else "")
    said = f"（第 {n['line'] + 1} 句，字幕「{n['text'][:30]}」）" if n["line"] is not None else ""
    return f"- **{where}** {said}【{n['kind']}·{n['severity']}】{n['what']} —— {n['why']}"


for title, rows in (("内容：重要", [n for n in content if n["severity"] == "重要"]), ("内容：次要", [n for n in content if n["severity"] != "重要"]),
                    ("制作（样片不改，成片阶段再看）", other)):
    md += [f"## {title}（{len(rows)}）", ""] + ([row(n) for n in rows] or ["- 没有"]) + [""]
md += ["## 每段它看懂了什么、还卡在哪", ""]
for s in res["segments"]:
    head = f"### 第 {s['k']} 段 {mmss(s['a'])}–{mmss(s['b'])}" + (f"（{'、'.join(s['chapters'])}）" if s["chapters"] else "")
    if not s["ok"]:
        md += [head, "", "没看成。", ""]
        continue
    seen = s.get("seen") or {}
    md += [head, "", f"- 看懂的：{s.get('learned', '')}", f"- 还卡在：{s.get('stuck') or '没有'}",
           f"- 看了画面 {seen.get('frames', 0):.0f} 秒、听了 {seen.get('audio', 0):.0f} 秒（这段 {s['b'] - s['a']:.0f} 秒）" + ("" if s.get("full") else "，**没看全**"), ""]
with open(os.path.join(args.outdir, "notes.md"), "w", encoding="utf-8") as f:
    f.write("\n".join(md))

mins = (time.time() - t_all) / 60
for k, keep, why in failed:
    say(f"[警告] 看样片第 {k} 段没看成：{why}" + (f"（codex 的输出留在 {keep}）" if keep else ""))
part = [s["k"] for s in res["segments"] if s["ok"] and not s.get("full")]
if part:
    say(f"[警告] 看样片第 {'、'.join(map(str, part))} 段没看全（画面或声音看了不到八成），这几段的意见只能参考")
for n in content:
    if n["severity"] == "重要":
        say(f"[建议] 看样片 {mmss(n['t'])}【{n['kind']}】{n['what'][:80]}")
ok_n = sum(1 for s in res["segments"] if s["ok"])
detail = (f"{len(plan)} 段看完 {ok_n} 段：内容重要 {sum(1 for n in content if n['severity'] == '重要')} 条、次要 {sum(1 for n in content if n['severity'] != '重要')} 条，"
          f"制作 {len(other)} 条（新看 {len(todo)} 段、缓存 {n_cached} 段，{mins:.1f} 分），见 {os.path.join(args.outdir, 'notes.md')}")
if not res["skipped"]:
    say(f"看样片意见：{os.path.abspath(os.path.join(args.outdir, 'notes.md'))}")
say(f"看样片没看成（{res['skipped']}）：{detail}" if res["skipped"] else f"[通过] 看样片（{args.model}）：{detail}")
finish(res)
