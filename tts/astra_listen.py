"""审听：让能直接听音频的大模型（默认 GPT-6.3 Astra，经本机 Codex 命令行）逐句听源配音，对着稿子找念错的地方。

为什么要它：逐句回转（line_asr.py）用的识别模型会按上下文「改回」正字，多音字念错常常听不出来：
「银行」念成 yín xíng、「还没」念成 huán méi，识别照样写「银行」「还没」，拼音比对就过了。能直接听声音的模型听的是读音本身。
2026-12 用真人童声克隆的旁白盲测 15 句（7 句埋了错）：它抓到 5 处（三处多音字、一处换词、一处数字），漏了吞字和一处轻读；
识别回转抓到 4 处（吞字、换词、数字、一处多音字），漏了另外两处多音字。两样互补，所以它是旁白检查之外加的一道，不替代逐句回转。

用法：python astra_listen.py <旁白 timing.json> <源配音.wav> <结果.json> [--beats <分镜.beats.json>] [--hard] [--jobs 4] [--batch 12]
  - 每句按 timing 的 sentences 切出来；同一段音频、同一句稿子判过就用缓存（tts/out/astra/），只送没判过的句子
  - 没判过的按 --batch 句一组，最多 --jobs 组同时跑 `codex exec`（只读沙箱、不留会话记录）；每组的音频放在自己的临时目录里，
    提示里只给稿子，不给哪句有问题，文件名也不带意思（c01、c02……，盲测时 wrong.wav 这种名字会被它拿去猜）
  - 结果.json：flag（该换种子重配的句子：读音、吞字、多字、换词、数字，且它的把握 ≥ --min-conf）、advice（别的：把握不够的、
    断句、语速、音质）、keys（每句问题的简写，流水线拿它判「换了种子还是同一处」）、unchecked（没判成的句子）、skipped（整步没跑的原因）、
    registry（读音登记可疑的句子，见下）
  - --hard：flag 或 registry 里有句子就以 [错误] 列出、退出码 1（关卡 speech.astra 是 hard 时）；否则列成 [建议]

读音登记可疑（registry）：它每条问题都写「应有的（带拼音）」。拿其中多音字的读音，和多音字围栏（polyphone_guard.py）按拼音库、
readings.json、分镜 narration.readings 登记的读音比；它说的是这个字的另一个常用读音，就是登记的读音可疑。
为什么要它：E09 成片 v3 的「考倒」，拼音库标成 dào，写稿时核读音跟「倒着算」的「倒 dao4」一起收了，多音字围栏一直按错的读音把关，
配出来是「考到」；审听同一条配音听了五次都说「应为 kǎo dǎo」，可把握只有 0.86，不到 --min-conf，只进了建议，谁都没管。
同一批里它还说「蒙过去」该念 mēng（登记是「蒙混」的 méng），这也是登记错。拿 E09 的 699 条审听结论试，只报这两处。
登记错的句子换种子没用（围栏照着错的读音挑），所以只报不重配：人核过以后改分镜 narration.readings（和 readingsReviewed），
重跑时配音缓存里含这个字的句子会按新读音重判、念错的自动重配；登记没错，就把这个词照现在的读音写进 narration.readings，
写进去的词当人核过，不再报。不看它的把握：问的是稿子该念什么，不是这条配音念得怎样。
不比的：它没写成「词（拼音）」的、字数和音节数对不上的、它写的读音不是这个字的常用读音的（多半是听写的误差）、
三声写成二声的（三声连读变调）、轻声；一、不、还这类 SKIP 里的字围栏本来不查，也不比。
  - 没装 codex、连不上、额度用完：这一步记一条 [警告]、写明原因，不拦片子（逐句回转照旧在拦）

联网：默认把代理环境变量去掉再跑 codex（终端里的代理不一定转发 OpenAI）；要保留就设 ASTRA_KEEP_PROXY=1。连不上时 codex 不退出、一直等网络，所以先探一下，跑的时候也盯着。
送出去的是合成的旁白音频和稿子。要用别的模型设 ASTRA_MODEL，codex 不在 PATH 上设 ASTRA_CODEX。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import numpy as np
import soundfile as sf

PROMPT_VERSION = 1  # 改了提示或判法就加一，缓存跟着作废
HARD_KINDS = {"念错", "吞字", "多字", "换词", "数字"}
PROXY_VARS = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy")

ap = argparse.ArgumentParser()
ap.add_argument("timing")
ap.add_argument("audio")
ap.add_argument("out")
ap.add_argument("--beats", default=None, help="分镜 beats.json：取 narration.readings，和多音字围栏用同一套登记的读音比（读音登记可疑）")
ap.add_argument("--hard", action="store_true")
ap.add_argument("--jobs", type=int, default=int(os.environ.get("ASTRA_JOBS", 4)))
ap.add_argument("--batch", type=int, default=int(os.environ.get("ASTRA_BATCH", 12)))
ap.add_argument("--min-conf", type=float, default=0.9)
ap.add_argument("--timeout", type=float, default=30 * 60, help="每组最多等几秒（7 句一组实测约 3 分钟，15 句约 15 分钟）")
ap.add_argument("--budget", type=float, default=float(os.environ.get("ASTRA_BUDGET", 60)) * 60, help="整步最多等几秒：过了就不再送新的组，没送的记成没判成（流水线在等它）")
ap.add_argument("--model", default=os.environ.get("ASTRA_MODEL", "gpt-6.3-astra"))
ap.add_argument("--cache", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "out", "astra"))
args = ap.parse_args()

PROMPT = """你是中文配音的审听员。当前目录里有 {n} 段音频（{first} … {last}），是一个小男孩音色的合成旁白，每段一句。下面是每段「本该念的原文」。

请逐个真正去听每一段（不要只看原文推测），每段先完整听一遍，只在可疑的地方切出来放慢复听。把听到的和原文对照，找出这些问题：
- 念错读音（尤其多音字：听到的拼音和这句里应有的拼音不一样）
- 吞字、漏字、多出字
- 换了字或词、数字念错
- 明显的断句错、怪停顿、语速突然变快或变慢
- 破音、杂音、怪声
不算问题的：南方口音前后鼻音不分；正常变调（一、不、三声连读）；轻声；儿化。
只看当前目录里的这些音频，不要打开别的文件。

原文：
{texts}

只输出一个 JSON 数组，每段一项，不要别的文字：
[{{"clip":"{first}","ok":true或false,"issues":[{{"where":"原文里的字或词","heard":"你听到的（带拼音）","expected":"应有的（带拼音）","kind":"念错|吞字|多字|换词|数字|断句|语速|音质"}}],"confidence":0到1}}]
没问题的段 issues 写空数组。听不到某段就把那段 ok 写 null。"""


def say(line):
    print(line, flush=True)


def finish(result, code=0):
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    sys.exit(code)


empty = {"model": args.model, "flag": {}, "advice": {}, "keys": {}, "registry": {}, "unchecked": [], "skipped": None, "checked": 0, "cached": 0}
codex = os.environ.get("ASTRA_CODEX") or shutil.which("codex")
if not codex:
    say("[警告] 审听没跑：本机没有 Codex 命令行（codex），旁白只经过逐句回转")
    finish({**empty, "skipped": "没有 codex"})

timing = json.load(open(args.timing, encoding="utf-8"))
sents = [s for s in timing.get("sentences") or [] if re.sub(r"\W", "", s.get("text", ""))]
if not sents:
    say("[警告] 审听没跑：旁白 timing 里没有逐句的时间（sentences）")
    finish({**empty, "skipped": "timing 没有 sentences"})
audio, sr = sf.read(args.audio, dtype="float32", always_2d=False)
if audio.ndim > 1:
    audio = audio.mean(axis=1)


def clip_of(i):
    """这一句的音频：前面多留 0.08 秒、后面 0.15 秒，不切进相邻的句子"""
    s = sents[i]
    a = max(s["start"] - 0.08, sents[i - 1]["end"] if i else 0.0)
    b = min(s["end"] + 0.15, sents[i + 1]["start"] if i + 1 < len(sents) else len(audio) / sr)
    return audio[max(0, int(a * sr)):max(0, int(b * sr))]


PAIR = re.compile(r"([一-鿿]+)\s*[（(]\s*([^（）()]*?)\s*[）)]")  # 「考倒（kǎo dǎo）」：词和括号里的拼音
SYLLABLE = re.compile(r"[a-zāáǎàēéěèīíǐìōóǒòūúǔùǖǘǚǜüê]+")


NOT_THIS = re.compile(r"(不是|不念|不读|而非|别念|别读)[^（）()]*$")  # 「应念考倒（kǎo dǎo），不是考到（kǎo dào）」：后面那个是它说不对的读法


def said_readings(expected):
    """它写的「应有的」里的 [(词, [每个字的读音 TONE3])]：括号里有好几种写法（「kǎo dǎo，连读为 káo dǎo」）只取第一种。
    音节数要和字数一样（「各配各的（第一个各）」这种说明不算）；字比音节多时取最后几个字（「应读作考倒（kǎo dǎo）」）；
    前面说「不是、不念」的那一对不算"""
    from pypinyin.contrib.tone_convert import to_tone3
    text, out, last = str(expected or ""), [], 0
    for m in PAIR.finditer(text):
        word, inner = m.group(1), m.group(2)
        before, last = text[last:m.start()] + word, m.end()
        if NOT_THIS.search(before):
            continue
        syl = re.split(r"[，,；;／/、]|或", inner)[0].lower().split()
        if syl and len(word) > len(syl):
            word = word[-len(syl):]
        if len(syl) == len(word) and all(SYLLABLE.fullmatch(x) for x in syl):
            out.append((word, [to_tone3(x.replace("ü", "v"), neutral_tone_with_five=True) for x in syl]))
    return out


def registry_conflicts(text, issues, confirmed):
    """这句里它说的读音和登记的读音对不上的多音字：[{"word", "ch", "py"（登记的）, "said"（它说的）, "fix"（照它说的改好的一条 narration.readings）}]。
    confirmed：分镜 narration.readings 的词（人核过，不比）。词在句子里出现几次就比几次，有一处对得上就不算（位置不同、按词注的音也可能不同）"""
    import polyphone_guard as PG
    us = PG.units(text)
    poly = {i: (ch, py) for i, ch, py, _ in PG.polyphones(text)}
    unit_at = {o: i for i, o in enumerate(PG.unit_offsets(text))}
    sure = {p for w in confirmed if w for m in re.finditer(re.escape(w), text) for p in range(m.start(), m.end())}
    out = []
    for x in issues:
        where = str(x.get("where") or "")
        for word, said in said_readings(x.get("expected")):
            each = []
            for m in re.finditer(re.escape(word), text):
                bad = {}
                for k, s in enumerate(said):
                    u = unit_at.get(m.start() + k)
                    if u not in poly or m.start() + k in sure:
                        continue
                    ch, py = poly[u]
                    if s == py or s.endswith("5") or (py.endswith("3") and s == py[:-1] + "2"):  # 轻声、三声连读变调
                        continue
                    if s in PG.readings_of(ch):
                        bad[m.start() + k] = (ch, py, s)
                each.append((m.start(), bad))
            if not each or not all(b for _, b in each):
                continue
            at, bad = each[0]
            # 建议的写法：单字写进 readings 会改掉全集这个字，所以用它标的「哪里」（「蒙过去」）当词，没有更长的就用这个词
            span = (at, at + len(word))
            if word in where and len(where) > len(word):
                for m in re.finditer(re.escape(where), text):
                    if m.start() <= at and at + len(word) <= m.end():
                        span = (m.start(), m.end())
                        break
            pys = []
            for p in range(*span):
                u = unit_at.get(p)
                if u is None or us[u][1] is None or len(us[u][0]) != 1:
                    pys = None
                    break
                pys.append(bad[p][2] if p in bad else us[u][1])
            fix = {text[span[0]:span[1]]: " ".join(pys)} if pys else None
            for ch, py, s in bad.values():
                c = {"word": word, "ch": ch, "py": py, "said": s, "fix": fix}
                if c not in out:
                    out.append(c)
    return out


def key_of(text, pcm):
    h = hashlib.sha1(f"{args.model}|{PROMPT_VERSION}|{text}|{sr}|".encode())
    h.update(np.round(np.clip(pcm, -1, 1) * 32767).astype("<i2").tobytes())
    return h.hexdigest()


os.makedirs(args.cache, exist_ok=True)
for d in os.listdir(args.cache):  # 没判成的组留着 codex 的输出（fail-*.jsonl）备查，放三天
    f = os.path.join(args.cache, d)
    if (d.startswith("fail-") or d.startswith("batch-")) and time.time() - os.path.getmtime(f) > 3 * 86400:
        shutil.rmtree(f, ignore_errors=True) if os.path.isdir(f) else os.remove(f)
items = []  # (句子, 缓存键, 音频)；太短切不出来的句子缓存键是 None，记成没判成
for i, s in enumerate(sents):
    pcm, text = clip_of(i), s["text"].strip()
    items.append((text, key_of(text, pcm) if len(pcm) >= 0.1 * sr else None, pcm))
verdict, todo = {}, []
for text, k, pcm in items:
    if k is None:
        continue
    try:
        with open(os.path.join(args.cache, k + ".json"), encoding="utf-8") as f:
            verdict[k] = json.load(f)
    except (OSError, ValueError):
        todo.append((text, k, pcm))
todo = list({k: (t, k, p) for t, k, p in todo}.values())  # 同一句同一段音频只送一次
n_cached = sum(1 for _, k, _ in items if k in verdict)
say(f"审听（{args.model}）：{len(items)} 句，缓存里判过 {n_cached} 句，这次送 {len(todo)} 句（{args.batch} 句一组，最多 {args.jobs} 组同时跑）")

env = dict(os.environ)
KEEP_PROXY = os.environ.get("ASTRA_KEEP_PROXY") == "1"
if not KEEP_PROXY:
    for v in PROXY_VARS:
        env.pop(v, None)
afconvert = shutil.which("afconvert")


def reachable():
    """连得上 OpenAI 吗（和 codex 走同一条路：默认不走代理）。连不上时 codex 不报错退出，而是一直「waiting for network」，一组要等到超时"""
    import ssl
    import urllib.error
    import urllib.request
    opener = urllib.request.build_opener() if KEEP_PROXY else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for url in ("https://chatgpt.com/", "https://api.openai.com/v1/models"):
        try:
            opener.open(urllib.request.Request(url, method="HEAD"), timeout=10)
            return True
        except urllib.error.HTTPError:
            return True  # 服务器回了话（401、403 也算连上了）
        except ssl.SSLCertVerificationError:
            return True  # 握手到了对面，只是这个 Python 没装根证书
        except Exception:
            continue
    return False


offline = bool(todo) and not reachable()
if offline:  # 判过的照旧用缓存，没判过的记成没判成
    say("[警告] 审听：连不上 OpenAI（chatgpt.com、api.openai.com 都不通），这次只用缓存里判过的")
    todo = []


def start(batch, tries):
    """起一组：音频和提示放进仓库外的临时目录（codex 只读那个目录），起不来返回带 why 的空任务"""
    d = tempfile.mkdtemp(prefix="astra-batch-")
    job = {"p": None, "d": d, "log": None, "batch": batch, "names": [], "t0": time.time(), "tries": tries, "size": -1}
    try:
        for j, (text, k, pcm) in enumerate(batch, 1):
            # 送 16kHz 的 WAV：先试过 32kbps 的 m4a（体积小十倍），E09 整集 13 组里 5 组报「We couldn't read the audio input」整组作废，
            # 同一组换成 WAV 就都听出来了；token 差不多（大头是 codex 自己的上下文，不在音频）
            c = f"c{j:02d}"
            wav = os.path.join(d, c + ".wav")
            sf.write(wav, pcm, sr, subtype="PCM_16")
            if afconvert and sr != 16000:
                low = os.path.join(d, c + ".16k.wav")
                if subprocess.run([afconvert, "-f", "WAVE", "-d", "LEI16@16000", wav, low], capture_output=True).returncode == 0:
                    os.replace(low, wav)
            job["names"].append(c + ".wav")
        names = job["names"]
        prompt = PROMPT.format(n=len(batch), first=names[0], last=names[-1], texts="\n".join(f"{n}：{t}" for n, (t, _, _) in zip(names, batch)))
        job["log"] = open(os.path.join(d, "codex.jsonl"), "w")
        job["p"] = subprocess.Popen([codex, "exec", "--json", "--ephemeral", "-m", args.model, "--skip-git-repo-check", "-s", "read-only", "-C", d,
                                     "-o", os.path.join(d, "answer.txt"), "-"], stdin=subprocess.PIPE, stdout=job["log"], stderr=subprocess.STDOUT,
                                    env=env, text=True, start_new_session=True)  # 自己一个进程组：杀的时候连它起的 ffmpeg 一起杀
        job["p"].stdin.write(prompt)
        job["p"].stdin.close()
    except (OSError, ValueError) as e:  # codex 起不来、一起来就退出（写提示时管道断了）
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


def parse(job):
    """这一组的答案 → {缓存键: 判定}；答案不成样子返回 None"""
    try:
        raw = open(os.path.join(job["d"], "answer.txt"), encoding="utf-8").read()
        arr = json.loads(raw[raw.index("["):raw.rindex("]") + 1])
    except (OSError, ValueError):
        return None
    by = {str(a.get("clip", "")).split(".")[0]: a for a in arr if isinstance(a, dict)}
    out = {}
    for n, (text, k, _) in zip(job["names"], job["batch"]):
        a = by.get(n.split(".")[0])
        if a is None or not isinstance(a.get("ok"), bool):
            continue
        issues = [x for x in a.get("issues") or [] if isinstance(x, dict)]
        out[k] = {"text": text, "ok": a["ok"] and not issues, "issues": issues, "confidence": a.get("confidence"),
                  "model": args.model, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    return out


def why_failed(job):
    """codex 那边出了什么事：从它的 json 输出里找错误，找不到就给最后一行"""
    try:
        lines = open(os.path.join(job["d"], "codex.jsonl"), encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        return "没有输出"
    errs = []
    for l in lines:
        try:
            e = json.loads(l)
        except ValueError:
            continue
        if e.get("type") in ("error", "turn.failed"):
            errs.append(str(e.get("message") or e.get("error"))[:200])
    return (errs[-1] if errs else (lines[-1][:200] if lines else "没有输出"))


def stalled(job):
    """半分钟看一眼：codex 连不上时不退出，只是一直等网络。输出这半分钟没长、最后还在等网络，才算卡住（一时断网又连上的不杀）"""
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


batches = [todo[i:i + args.batch] for i in range(0, len(todo), args.batch)]
queue, running, failed, t_all = [(b, 0) for b in batches], [], [], time.time()
deadline = t_all + args.budget
try:
    while queue or running:
        while queue and len(running) < max(1, args.jobs) and time.time() < deadline:
            running.append(start(*queue.pop(0)))
        if not running:  # 过了总时限，排着的不再送
            break
        time.sleep(2)
        for job in list(running):
            now = time.time()
            if job.get("why"):
                late = False  # 没起来
            elif job["p"].poll() is not None:
                late = False
            elif now - job["t0"] > args.timeout or now > deadline + 600:
                late, job["why"] = True, "超时" if now - job["t0"] > args.timeout else "超了审听的总时限"
            elif stalled(job):
                late, job["why"] = True, "连不上 OpenAI（codex 一直在等网络）"
            else:
                continue
            stop(job)
            running.remove(job)
            got = None if job.get("why") else parse(job)
            mins = (now - job["t0"]) / 60
            if got:
                for k, v in got.items():
                    verdict[k] = v
                    with open(os.path.join(args.cache, k + ".json"), "w", encoding="utf-8") as f:
                        json.dump(v, f, ensure_ascii=False)
                say(f"  一组 {len(job['batch'])} 句判好 {len(got)} 句（{mins:.1f} 分）")
                shutil.rmtree(job["d"], ignore_errors=True)
                rest = [x for x in job["batch"] if x[1] not in got]
                if rest and job["tries"] < 1:
                    queue.append((rest, job["tries"] + 1))
                continue
            why = job.get("why") or why_failed(job)
            retry = job["tries"] < 1 and not late and time.time() < deadline  # 超时说明它慢，不是偶尔出错，不再试；过了总时限也不再试
            say(f"  一组 {len(job['batch'])} 句没判成（{mins:.1f} 分）：{why}" + ("，再试一次" if retry else ""))
            if retry and "couldn't read the audio" in why and len(job["batch"]) > 1:  # 有一段读不了整组作废：拆成两半再试，坏的那段只连累半组
                h = len(job["batch"]) // 2
                queue += [(job["batch"][:h], job["tries"] + 1), (job["batch"][h:], job["tries"] + 1)]
            elif retry:
                queue.append((job["batch"], job["tries"] + 1))
            else:
                keep = os.path.join(args.cache, f"fail-{time.strftime('%Y%m%d-%H%M%S')}-{len(failed)}.jsonl")
                try:
                    shutil.copy(os.path.join(job["d"], "codex.jsonl"), keep)
                except OSError:
                    keep = None
                failed.append((keep, why))
            shutil.rmtree(job["d"], ignore_errors=True)
finally:  # 出了意外也不留下还在跑的 codex
    for job in running:
        stop(job)
        shutil.rmtree(job["d"], ignore_errors=True)
if queue:
    say(f"[警告] 审听超了总时限（{args.budget / 60:.0f} 分），还有 {sum(len(b) for b, _ in queue)} 句没送")

res = {**empty, "checked": len(todo), "cached": n_cached}
for text, k, _ in items:
    v = verdict.get(k) if k else None
    if v is None:
        if text not in res["unchecked"]:
            res["unchecked"].append(text)
        continue
    if v["ok"]:
        continue
    conf = v.get("confidence") if isinstance(v.get("confidence"), (int, float)) else 0
    if not v["issues"]:
        res["advice"].setdefault(text, []).append(f"它判这句有问题，但没说是哪里（把握 {conf:.2f}）")
    for x in v["issues"]:
        kind, where = str(x.get("kind", "")), str(x.get("where", ""))
        msg = f"{kind}「{where}」：听到 {x.get('heard', '?')}，应为 {x.get('expected', '?')}"
        hard = kind in HARD_KINDS and conf >= args.min_conf
        bucket = res["flag"] if hard else res["advice"]
        if msg not in bucket.setdefault(text, []):
            bucket[text].append(msg)
        if hard and f"审听:{kind}" not in res["keys"].setdefault(text, []):
            res["keys"][text].append(f"审听:{kind}")  # 只记哪一类：它写的「哪里」每次措辞不一样（还 / 还没），按字比会认不出是同一处
    if text in res["advice"] and text not in res["flag"] and conf < args.min_conf:
        res["advice"][text] = [m + f"（把握 {conf:.2f}）" for m in res["advice"][text]]

# 读音登记可疑：拿它写的应有读音和多音字围栏登记的读音比（缓存里的结论也比：登记是这次的，比的是稿子，不是配音）
try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import polyphone_guard as PG
    from tone_check import load_readings
    load_readings(os.path.join(os.path.dirname(os.path.abspath(__file__)), "readings.json"))
    confirmed = {}
    if args.beats:
        confirmed = (json.load(open(args.beats, encoding="utf-8")).get("narration") or {}).get("readings") or {}
        PG.apply_readings(confirmed)
    lost = []
    for text, k, _ in items:
        v = verdict.get(k) if k else None
        if not v or v["ok"] or text in res["registry"]:
            continue
        try:
            found = registry_conflicts(text, v["issues"], confirmed)
        except Exception as e:  # 一句的结论不成样子：只少这一句
            lost.append(f"「{text[:14]}」{e!r}"[:120])
            continue
        for c in found:
            what = f"「{c['ch']}」" if c["word"] == c["ch"] else f"「{c['word']}」的「{c['ch']}」"
            one = c["fix"] and len(next(iter(c["fix"]))) == 1  # 单字写进 readings 会改掉全集这个字
            fix = (f"（照它说的写：{json.dumps(c['fix'], ensure_ascii=False)}" + ("，这是单字，会改掉全集每个「" + c["ch"] + "」，最好连着前后的字写成词" if one else "") + "）") if c["fix"] else ""
            res["registry"].setdefault(text, []).append(f"{what}登记念 {c['py']}，审听说该念 {c['said']}{fix}")
    if lost:
        say(f"[警告] 审听：{len(lost)} 句的读音登记没比成：" + "；".join(lost[:3]))
except Exception as e:  # 拼音库、分镜读不了：只少这一项，审听照旧
    say(f"[警告] 审听：读音登记没比成（{e!r}"[:200] + "）")

mins = (time.time() - t_all) / 60
if res["unchecked"] and len(res["unchecked"]) == len({t for t, _, _ in items}):
    res["skipped"] = "连不上 OpenAI" if offline else f"一句都没判成：{failed[-1][1] if failed else '没有答案'}"
for keep, why in failed:
    say(f"[警告] 审听有一组没判成：{why}" + (f"（codex 的输出留在 {keep}）" if keep else ""))
if res["unchecked"]:
    say(f"[警告] 审听：{len(res['unchecked'])} 句没判成，这几句只经过逐句回转：" + "".join(f"「{t[:14]}」" for t in res["unchecked"][:8]))
n_judged = len({t for t, _, _ in items}) - len(res["unchecked"])
for t, ms in res["flag"].items():
    say(f"[{'错误' if args.hard else '建议'}] 审听「{t}」：" + "；".join(ms))
for t, ms in res["advice"].items():
    say(f"[建议] 审听「{t}」：" + "；".join(ms))
for t, ms in res["registry"].items():
    say(f"[{'错误' if args.hard else '建议'}] 读音登记可疑「{t}」：" + "；".join(ms) + "。换种子没用（多音字围栏照登记的读音挑）："
        "核对后在分镜 narration.readings 写对、readingsReviewed 跟着改，重跑时含它的句子按新读音重判、念错的自动重配；"
        "登记没错就把这个词照现在的读音写进 narration.readings，不再报")
detail = (f"{n_judged} 句里 {len(res['flag'])} 句听出该重配的问题、{len(res['advice'])} 句只给建议"
          + (f"、{len(res['registry'])} 句读音登记可疑" if res["registry"] else "") + f"（新听 {len(todo)} 句、缓存 {n_cached} 句，{mins:.1f} 分）")
if res["skipped"]:
    say(f"审听没判成（{res['skipped']}）：{detail}")  # 不写「通过」：一句都没听
else:
    say(f"[{'失败' if (res['flag'] or res['registry']) and args.hard else '通过'}] 审听（{args.model}）：{detail}")
finish(res, 1 if (res["flag"] or res["registry"]) and args.hard else 0)
