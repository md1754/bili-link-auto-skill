#!/usr/bin/env python3
"""B站链接统一处理脚本（现成工具，模型只调用、不改写）。

用法:
  python3 bili_run.py "<链接或包含链接的消息>"           # 简单看：字幕优先 -> 本地免费ASR -> 必要时拼图
  python3 bili_run.py --full "<链接或包含链接的消息>"     # 认真看：下全原片所有分P/分段 -> 切<=80MB小段清单

约定: stdout 只输出一个紧凑 JSON 结果；过程日志全部走 stderr。
"""
import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import zipfile
from pathlib import Path

import numpy as np
import requests

UA_LIST = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
]
REF_HOME = "https://www.bilibili.com/"
CACHE_DIR = Path("/tmp/bili_cache")
ASR_DEPS = CACHE_DIR / "asr_deps"
ASR_MODEL = CACHE_DIR / "sensevoice_model"
RUNS_DIR = CACHE_DIR / "runs"
ASSET_DIR = Path(__file__).resolve().parent.parent / "assets"
VAD_MODEL = ASSET_DIR / "silero_vad.onnx"
DENOISE_MODEL = ASSET_DIR / "dpdfnet_baseline.onnx"
SPECIAL_MODELS = {
    "ja": {
        "repo": "csukuangfj2/sherpa-onnx-moonshine-base-ja-quantized-2026-02-27",
        "dirname": "moonshine_ja",
        "files": {"encoder_model.ort": 31326816, "decoder_model_merged.ort": 109424424, "tokens.txt": 549350},
    },
    "en": {
        "repo": "csukuangfj/sherpa-onnx-moonshine-base-en-int8",
        "dirname": "moonshine_en",
        "files": {"preprocess.onnx": 14077290, "encode.int8.onnx": 50311494,
                  "uncached_decode.int8.onnx": 122120451, "cached_decode.int8.onnx": 99983837,
                  "tokens.txt": 436688},
    },
}

MIXIN_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 34, 6, 11, 56, 20, 36, 21, 44, 57,
    59, 52, 54, 62, 63,
]


def log(msg):
    print(f"[bili] {msg}", file=sys.stderr, flush=True)


def extract_input(text):
    text = text.strip()
    m_p = re.search(r"[?&]p=(\d+)", text)
    pnum = int(m_p.group(1)) if m_p else None
    m_url = re.search(r"https?://[^\s<>\"'）)\]]+", text)
    url = m_url.group(0) if m_url else None
    b23 = re.search(r"b23\.tv/[A-Za-z0-9]+", text)
    if url and "b23.tv" in url:
        return url, None, pnum
    m_bv = re.search(r"BV[0-9A-Za-z]{10}", text)
    bvid = m_bv.group(0) if m_bv else None
    if b23 and (not bvid):
        return b23.group(0) if b23.group(0).startswith("http") else "https://" + b23.group(0), None, pnum
    return url, bvid, pnum


class BiliClient:
    def __init__(self, bvid_hint=""):
        self.bvid_hint = bvid_hint
        self.ua_idx = 0
        self.s = None
        self._img_key = ""
        self._sub_key = ""
        self._wbi_ts = 0
        self._new_session()

    def _new_session(self):
        if self.s is not None:
            try:
                self.s.close()
            except Exception:
                pass
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA_LIST[self.ua_idx % len(UA_LIST)],
            "Referer": REF_HOME,
            "Origin": "https://www.bilibili.com",
            "Accept": "application/json, text/plain, */*",
        })
        self.ua_idx += 1
        self._wbi_ts = 0
        try:
            self.s.get("https://www.bilibili.com/", timeout=(6, 15))
        except Exception as e:
            log(f"warmup home warn: {e}")

    def get_json(self, url, params=None, signed=False, retries=3):
        last_err = None
        for attempt in range(retries):
            try:
                if signed:
                    self._ensure_wbi()
                    params = self._sign(params or {})
                r = self.s.get(url, params=params, timeout=(8, 20))
                if r.status_code in (412, 403, 429):
                    last_err = f"HTTP {r.status_code}"
                    log(f"{url} -> {last_err}, refresh session (try {attempt+1})")
                    time.sleep(1.5 * (attempt + 1))
                    self._new_session()
                    continue
                r.raise_for_status()
                d = r.json()
                if d.get("code") == -352:
                    last_err = "code=-352 risk control"
                    self._new_session()
                    continue
                return d
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
                log(f"api err {url}: {last_err}")
                time.sleep(1.2 * (attempt + 1))
                if attempt == 1:
                    self._new_session()
        raise RuntimeError(f"API 多次重试仍失败 ({url}): {last_err}")

    def _ensure_wbi(self):
        if self._img_key and (time.time() - self._wbi_ts) < 1800:
            return
        d = self.get_json("https://api.bilibili.com/x/web-interface/nav")
        wi = (d.get("data") or {}).get("wbi_img") or {}
        self._img_key = wi.get("img_url", "").rsplit("/", 1)[-1].split(".")[0]
        self._sub_key = wi.get("sub_url", "").rsplit("/", 1)[-1].split(".")[0]
        if len(self._img_key) < 32 or len(self._sub_key) < 32:
            raise RuntimeError("获取 WBI 密钥失败")
        self._wbi_ts = time.time()

    def _sign(self, params):
        raw = self._img_key + self._sub_key
        mixin = "".join(raw[i] for i in MIXIN_TAB if i < len(raw))[:32]
        p = dict(params)
        p["wts"] = str(int(time.time()))
        sp = {k: re.sub(r"[!'()*]", "", str(p[k])) for k in sorted(p)}
        q = urllib.parse.urlencode(sp)
        sp["w_rid"] = hashlib.md5((q + mixin).encode()).hexdigest()
        return sp

    def resolve_b23(self, url):
        try:
            r = self.s.get(url, allow_redirects=False, stream=True, timeout=(6, 15))
            loc = r.headers.get("Location", "")
            r.close()
            if loc and ("bilibili.com" in loc or loc.startswith("BV")):
                return loc
        except Exception as e:
            log(f"b23 redirect failed: {e}")
        r = self.s.get(url, allow_redirects=True, stream=True, timeout=(6, 15))
        final = r.url
        r.close()
        return final


def ffprobe_duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=30,
    ).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def download_stream(session, url, dest: Path, referer, expected_size=0, retries=3):
    tmp = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(retries):
        try:
            headers = {"Referer": referer, "User-Agent": session.headers.get("User-Agent")}
            with session.get(url, headers=headers, stream=True, timeout=(10, 90)) as r:
                if r.status_code not in (200, 206):
                    raise RuntimeError(f"CDN HTTP {r.status_code}")
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(1024 * 512):
                        if chunk:
                            f.write(chunk)
            sz = tmp.stat().st_size
            if sz < 1024:
                raise RuntimeError(f"文件过小({sz}B)")
            if expected_size and abs(sz - expected_size) > max(1024, expected_size * 0.02):
                raise RuntimeError(f"大小不符: {sz} vs {expected_size}")
            os.replace(tmp, dest)
            return dest
        except Exception as e:
            log(f"download retry {attempt+1} ({dest.name}): {e}")
            if tmp.exists():
                tmp.unlink()
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"下载多次失败: {dest.name}")


def get_view(client: BiliClient, bvid):
    try:
        d = client.get_json("https://api.bilibili.com/x/web-interface/view", params={"bvid": bvid})
        if d.get("code") == 0 and d.get("data"):
            return d["data"], None
        err = f"view code={d.get('code')}"
    except Exception as e:
        err = str(e)
    log(f"view 接口失败，尝试 pagelist 兜底: {err}")
    pl = client.get_json("https://api.bilibili.com/x/player/pagelist", params={"bvid": bvid})
    pages = pl.get("data") or []
    if not pages:
        raise RuntimeError(f"view 与 pagelist 均失败: {err}")
    data = {
        "bvid": bvid,
        "title": (pages[0].get("part") or bvid),
        "duration": sum(p.get("duration", 0) for p in pages),
        "owner": {"name": "未知(接口受限)"},
        "pages": pages,
        "videos": len(pages),
        "cid": pages[0]["cid"],
        "desc": "",
        "_partial": True,
    }
    return data, f"主信息接口受限，已用分P兜底接口拿到全部 {len(pages)} 个分P"


def get_play_durl(client: BiliClient, bvid, cid, ref_url):
    d = client.get_json(
        "https://api.bilibili.com/x/player/playurl",
        params={"bvid": bvid, "cid": cid, "qn": 16, "type": "mp4", "platform": "html5", "high_quality": 1},
    )
    data = d.get("data") or {}
    durl = data.get("durl") or []
    if d.get("code") != 0 or not durl:
        raise RuntimeError(f"获取视频播放地址失败 code={d.get('code')} msg={d.get('message')}")
    return durl


def download_concat_mp4(client: BiliClient, bvid, cid, pages_meta, workdir: Path):
    ref_url = f"https://www.bilibili.com/video/{bvid}?p={pages_meta.get('page', 1)}"
    last_err = None
    for attempt in range(3):
        try:
            durl = get_play_durl(client, bvid, cid, ref_url)
            seg_paths = []
            for i, seg in enumerate(durl):
                sp = workdir / f"seg_{cid}_{i:03d}.mp4"
                if not sp.exists():
                    download_stream(client.s, seg["url"], sp, ref_url, seg.get("size", 0))
                seg_paths.append(sp)
            if len(seg_paths) == 1:
                full_mp4 = seg_paths[0]
            else:
                full_mp4 = workdir / f"concat_{cid}.mp4"
                list_file = workdir / f"concat_{cid}.txt"
                list_file.write_text("".join(f"file '{p.resolve()}'\n" for p in seg_paths), encoding="utf-8")
                r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(list_file), "-c", "copy", str(full_mp4)], capture_output=True, text=True)
                if r.returncode != 0:
                    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(list_file), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-c:a", "aac", str(full_mp4)], check=True)
            actual = ffprobe_duration(full_mp4)
            if actual <= 0:
                raise RuntimeError("拼接后视频时长为0")
            return full_mp4, actual, None
        except Exception as e:
            last_err = str(e)
            log(f"mp4 下载尝试 {attempt+1} 失败: {last_err}")
            time.sleep(2)
    log("mp4 接口多次失败，尝试 DASH 合并兜底")
    d = client.get_json("https://api.bilibili.com/x/player/playurl", params={"bvid": bvid, "cid": cid, "fnval": 16, "qn": 16})
    dash = (d.get("data") or {}).get("dash") or {}
    vs = dash.get("video") or []
    aus = dash.get("audio") or []
    if not vs or not aus:
        raise RuntimeError(f"DASH 兜底也无流可下: {last_err}")
    v0 = sorted(vs, key=lambda v: (v.get("height", 9999), v.get("bandwidth", 999999)))[0]
    a0 = sorted(aus, key=lambda a: a.get("bandwidth", 999999))[0]
    vp = workdir / f"dash_v_{cid}.m4s"
    ap = workdir / f"dash_a_{cid}.m4s"
    download_stream(client.s, v0.get("baseUrl") or v0.get("base_url"), vp, ref_url)
    download_stream(client.s, a0.get("baseUrl") or a0.get("base_url"), ap, ref_url)
    out_mp4 = workdir / f"dash_{cid}.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(vp), "-i", str(ap), "-c", "copy", str(out_mp4)], check=True)
    actual = ffprobe_duration(out_mp4)
    if actual <= 0:
        raise RuntimeError("DASH 合并后视频时长为0")
    return out_mp4, actual, "mp4接口受限，改用DASH音视频合并"


def fetch_subtitles(client: BiliClient, bvid, cid, prefer_lang=None):
    candidates = []
    try:
        w = client.get_json("https://api.bilibili.com/x/player/wbi/v2", params={"bvid": bvid, "cid": cid}, signed=True)
        subs = ((w.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
        candidates.extend(subs)
    except Exception as e:
        log(f"wbi subtitle err: {e}")
    if not any(s.get("subtitle_url") for s in candidates):
        try:
            p2 = client.get_json("https://api.bilibili.com/x/player/v2", params={"bvid": bvid, "cid": cid})
            subs2 = ((p2.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
            candidates.extend(subs2)
        except Exception as e:
            log(f"player/v2 subtitle err: {e}")

    avail_lans = sorted(set(s.get("lan", "") for s in candidates if s.get("lan")))
    order = [prefer_lang, "zh", "en", "ja"] if prefer_lang in ("zh", "en", "ja") else ["zh", "en", "ja"]

    def rank(s):
        lan = s.get("lan", "")
        for i, want in enumerate(order):
            if want and lan == want:
                return i
        for i, want in enumerate(order):
            if want and want in lan:
                return i + 10
        return 99

    valid = sorted([s for s in candidates if s.get("subtitle_url")], key=rank)
    for s in valid:
        su = s["subtitle_url"]
        if su.startswith("//"):
            su = "https:" + su
        try:
            r = client.s.get(su, timeout=(8, 20))
            body = (r.json().get("body")) or []
            lines = [re.sub(r"\s+", " ", (b.get("content") or "").strip()) for b in body if (b.get("content") or "").strip()]
            txt = "\n".join(lines).strip()
            if len(txt) >= 10:
                return txt, f"subtitle({s.get('lan', '')})", avail_lans
        except Exception as e:
            log(f"subtitle download err: {e}")
    return "", "", avail_lans


ASR_REPOS = [
    "sofarsogood001/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8",
    "chriscrs/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17",
]


def _ms_download_file(repo, file_path, dest: Path):
    url = f"https://www.modelscope.cn/api/v1/models/{repo}/repo?Revision=master&FilePath={urllib.parse.quote(file_path)}"
    r = requests.get(url, stream=True, timeout=(15, 180))
    if r.status_code != 200:
        raise RuntimeError(f"ModelScope 下载失败 HTTP {r.status_code} ({file_path})")
    tmp = dest.with_suffix(dest.suffix + ".part")
    with open(tmp, "wb") as f:
        for chunk in r.iter_content(1024 * 512):
            if chunk:
                f.write(chunk)
    os.replace(tmp, dest)


def ensure_asr_env():
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ASR_DEPS.mkdir(parents=True, exist_ok=True)
    ASR_MODEL.mkdir(parents=True, exist_ok=True)
    lock_file = open(CACHE_DIR / "asr_setup.lock", "w")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        marker = ASR_DEPS / ".deps_ready"
        if not marker.exists() or not (ASR_DEPS / "sherpa_onnx").exists():
            log("安装本地转写依赖 sherpa-onnx (--no-deps, 不动系统包)...")
            r = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--no-deps", "--disable-pip-version-check",
                 "--no-input", "--quiet", "--target", str(ASR_DEPS), "sherpa-onnx==2.0.4", "sherpa-onnx-core==2.0.4"],
                capture_output=True, text=True, timeout=300,
            )
            if r.returncode != 0:
                raise RuntimeError(f"转写库安装失败: {r.stderr[-300:]}")
            marker.write_text("ok")

        m_onnx = ASR_MODEL / "model.int8.onnx"
        m_tok = ASR_MODEL / "tokens.txt"
        if not (m_onnx.exists() and m_onnx.stat().st_size > 200_000_000 and m_tok.exists()):
            log("准备本地语音识别模型(首次约32秒)...")
            last_err = None
            for repo in ASR_REPOS:
                try:
                    api = f"https://www.modelscope.cn/api/v1/models/{repo}/repo/files?Revision=master&Root="
                    files = (requests.get(api, timeout=(8, 20)).json().get("Data") or {}).get("Files") or []
                    blobs = [f for f in files if f.get("Type") == "blob"]
                    zips = [f for f in blobs if f["Path"].endswith(".zip")]
                    if zips:
                        zpath = work_zip = CACHE_DIR / "model_dl.zip"
                        _ms_download_file(repo, zips[0]["Path"], work_zip)
                        with zipfile.ZipFile(work_zip) as z:
                            for member in z.namelist():
                                base = member.rsplit("/", 1)[-1]
                                if base in ("model.int8.onnx", "tokens.txt") and not member.startswith("__MACOSX"):
                                    target = m_onnx if base == "model.int8.onnx" else m_tok
                                    with z.open(member) as src, open(target.with_suffix(target.suffix + ".part"), "wb") as dst:
                                        shutil.copyfileobj(src, dst)
                                    os.replace(target.with_suffix(target.suffix + ".part"), target)
                        work_zip.unlink(missing_ok=True)
                    else:
                        onnx_f = next(f for f in blobs if f["Path"].endswith("model.int8.onnx"))
                        tok_f = next(f for f in blobs if f["Path"].endswith("tokens.txt"))
                        _ms_download_file(repo, onnx_f["Path"], m_onnx)
                        _ms_download_file(repo, tok_f["Path"], m_tok)
                    if m_onnx.exists() and m_onnx.stat().st_size > 200_000_000 and m_tok.exists():
                        break
                    raise RuntimeError("解压后模型文件不完整")
                except Exception as e:
                    last_err = str(e)
                    log(f"模型源 {repo} 失败，换备用源: {last_err}")
                    m_onnx.unlink(missing_ok=True)
                    m_tok.unlink(missing_ok=True)
            else:
                raise RuntimeError(f"所有模型下载源均失败: {last_err}")
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()
        except Exception:
            pass

    if str(ASR_DEPS) not in sys.path:
        sys.path.insert(0, str(ASR_DEPS))
    import sherpa_onnx
    return sherpa_onnx


def _hf_download_file(repo, filename, dest: Path, expected_size):
    """专用语言模型按需下载；优先国内镜像，失败退 Hugging Face。"""
    last_err = None
    for host in ("https://hf-mirror.com", "https://huggingface.co"):
        try:
            url = f"{host}/{repo}/resolve/main/{urllib.parse.quote(filename)}"
            with requests.get(url, stream=True, timeout=(15, 180)) as r:
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}")
                tmp = dest.with_suffix(dest.suffix + ".part")
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(1024 * 512):
                        if chunk:
                            f.write(chunk)
            if not tmp.exists() or tmp.stat().st_size != expected_size:
                raise RuntimeError(f"大小不符 {tmp.stat().st_size if tmp.exists() else 0} != {expected_size}")
            os.replace(tmp, dest)
            return
        except Exception as e:
            last_err = str(e)
            log(f"专用模型下载换源 {host} {filename}: {last_err}")
            dest.with_suffix(dest.suffix + ".part").unlink(missing_ok=True)
    raise RuntimeError(f"专用模型 {filename} 两个下载源均失败: {last_err}")


def ensure_special_recognizer(sherpa_onnx, lang):
    """英/日各自的小专用模型只在需要时下载；中文继续用 SenseVoice。"""
    meta = SPECIAL_MODELS[lang]
    model_dir = CACHE_DIR / meta["dirname"]
    model_dir.mkdir(parents=True, exist_ok=True)
    lock_file = open(CACHE_DIR / "asr_setup.lock", "w")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        missing = [f for f, size in meta["files"].items()
                   if not (model_dir / f).exists() or (model_dir / f).stat().st_size != size]
        if missing:
            log(f"首次准备 {lang} 专用识别模型 {len(missing)} 个文件（只下载，不走会员额度）...")
            for filename in missing:
                _hf_download_file(meta["repo"], filename, model_dir / filename, meta["files"][filename])
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()
        except Exception:
            pass
    if lang == "ja":
        return sherpa_onnx.OfflineRecognizer.from_moonshine_v2(
            encoder=str(model_dir / "encoder_model.ort"),
            decoder=str(model_dir / "decoder_model_merged.ort"),
            tokens=str(model_dir / "tokens.txt"), num_threads=2,
        )
    return sherpa_onnx.OfflineRecognizer.from_moonshine(
        preprocessor=str(model_dir / "preprocess.onnx"),
        encoder=str(model_dir / "encode.int8.onnx"),
        uncached_decoder=str(model_dir / "uncached_decode.int8.onnx"),
        cached_decoder=str(model_dir / "cached_decode.int8.onnx"),
        tokens=str(model_dir / "tokens.txt"), num_threads=2,
    )


def detect_lang_hint(text: str):
    low = text.lower()
    if re.search(r"日语|日文|日本话|\bjapanese\b", low):
        return "ja"
    if re.search(r"英语|英文|\benglish\b", low):
        return "en"
    if re.search(r"中文|汉语|普通话|\bchinese\b", low):
        return "zh"
    return None


def classify_text_lang(txt):
    kana = len(re.findall(r"[\u3040-\u30ff]", txt))
    han = len(re.findall(r"[\u4e00-\u9fff]", txt))
    lat = len(re.findall(r"[A-Za-z]", txt))
    if kana >= 8 and kana * 3 >= han:
        return "ja"
    if lat >= 12 and lat > han * 2:
        return "en"
    if han >= 4:
        return "zh"
    return "other"


def _noise_profile(pcm):
    """用短时音量估计底噪；干净语音不降噪，避免把清晰发音一起洗掉。"""
    frame = 3200
    n = (len(pcm) // frame) * frame
    if n < frame:
        return 0.0, 0.0, False
    frames = pcm[:n].reshape(-1, frame)
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    floor = float(np.percentile(rms, 20))
    speech = float(np.percentile(rms, 90))
    snr = 20.0 * math.log10((speech + 1e-8) / (floor + 1e-8))
    noisy = (snr < 18.0 and floor > 0.0015) or floor > 0.02
    return floor, snr, noisy


def _denoise_pcm(sherpa_onnx, pcm, attenuation=12):
    if not DENOISE_MODEL.exists():
        raise RuntimeError(f"技能内置去噪模型缺失: {DENOISE_MODEL}")
    cfg = sherpa_onnx.OfflineSpeechDenoiserConfig()
    cfg.model.dpdfnet = sherpa_onnx.OfflineSpeechDenoiserDpdfNetModelConfig(
        model=str(DENOISE_MODEL), attenuation_limit_db=attenuation,
    )
    cfg.model.num_threads = 2
    denoiser = sherpa_onnx.OfflineSpeechDenoiser(cfg)
    out = denoiser.run(pcm, 16000)
    return np.asarray(out.samples, dtype=np.float32)


def _split_long_at_quiet(pcm, start, end, max_samples=26 * 16000):
    """连续说太久时，在 15～23 秒范围内找最安静的 0.18 秒切，不拦腰砍词。"""
    if end - start <= max_samples:
        return [(start, end)]
    out = []
    while end - start > max_samples:
        lo, hi = start + 15 * 16000, start + 23 * 16000
        win = int(0.18 * 16000)
        best, best_rms = lo, float("inf")
        for p in range(lo, max(lo + 1, hi - win), 1600):
            rms = float(np.sqrt(np.mean(pcm[p:p + win] ** 2)))
            if rms < best_rms:
                best_rms, best = rms, p + win // 2
        out.append((start, best))
        start = best
    out.append((start, end))
    return out


def _vad_segments(sherpa_onnx, pcm):
    """Silero 检测人声，在停顿处切成最多约 26 秒的块；短停顿保留作上下文。"""
    if not VAD_MODEL.exists():
        raise RuntimeError(f"技能内置人声检测模型缺失: {VAD_MODEL}")
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad = sherpa_onnx.SileroVadModelConfig(
        model=str(VAD_MODEL), threshold=0.35, min_silence_duration=0.4,
        min_speech_duration=0.12, max_speech_duration=22, window_size=512,
    )
    cfg.sample_rate = 16000
    cfg.num_threads = 1
    vad = sherpa_onnx.VadModel.create(cfg)
    mask = []
    for i in range(0, len(pcm), 512):
        w = pcm[i:i + 512]
        if len(w) < 512:
            w = np.pad(w, (0, 512 - len(w)))
        mask.append(vad.is_speech(w))

    runs = []
    start = None
    for i, on in enumerate(mask + [False]):
        if on and start is None:
            start = i * 512
        elif not on and start is not None:
            end = min(i * 512, len(pcm))
            if end - start >= int(0.12 * 16000):
                runs.append([max(0, start - 5600), min(len(pcm), end + 6400)])
            start = None
    if not runs:
        return []

    packed = []
    cur = runs[0]
    for r in runs[1:]:
        if r[0] - cur[1] <= 4 * 16000 and r[1] - cur[0] <= 26 * 16000:
            cur = [cur[0], r[1]]
        else:
            packed.append(cur)
            cur = r
    packed.append(cur)
    out = []
    for a, b in packed:
        out.extend(_split_long_at_quiet(pcm, a, b))
    return out


def _has_repeat_loop(txt):
    s = re.sub(r"\s+", "", txt)
    if len(s) < 24:
        return False
    if re.search(r"(.)\1{11,}", s):
        return True
    for n in (4, 6, 8, 12):
        for i in range(min(24, max(0, len(s) - n))):
            token = s[i:i + n]
            count = s.count(token)
            if count >= 5 and count * n >= len(s) * 0.45:
                return True
    return False


def _normalize_asr_text(txt):
    txt = re.sub(r"\s+", " ", (txt or "")).strip()
    old = None
    while old != txt:
        old = txt
        txt = re.sub(r"(?<=[\u3040-\u30ff\u4e00-\u9fff])\s+(?=[\u3040-\u30ff\u4e00-\u9fff])", "", txt)
    txt = re.sub(r"\s+([，。！？、；：,.!?;:])", r"\1", txt)
    return txt.strip()


def _lang_mismatch(txt, dom):
    kana = len(re.findall(r"[\u3040-\u30ff]", txt))
    han = len(re.findall(r"[\u4e00-\u9fff]", txt))
    lat = len(re.findall(r"[A-Za-z]", txt))
    if dom == "ja":
        return lat >= 20 and lat > kana * 3 and kana < 4
    if dom == "zh":
        return kana >= 8 and kana * 2 >= han
    if dom == "en":
        return (kana >= 6 or han >= 12) and lat < 12
    return False


def _engine_script_suspect(txt, engine):
    kana = len(re.findall(r"[\u3040-\u30ff]", txt))
    han = len(re.findall(r"[\u4e00-\u9fff]", txt))
    lat = len(re.findall(r"[A-Za-z]", txt))
    if engine == "en":
        return kana >= 4 or han >= 8
    if engine == "ja":
        return lat >= 24 and kana < 4
    return False


def _transcribe_one(rec, pcm, start, end, sense_voice=False):
    seg = pcm[start:end]
    if sense_voice:
        seg = np.concatenate([
            np.zeros(1280, dtype=np.float32), seg, np.zeros(1280, dtype=np.float32),
        ])
    st = rec.create_stream()
    st.accept_waveform(16000, seg)
    rec.decode_stream(st)
    return _normalize_asr_text(st.result.text)


def _dominant_language(texts, lang_hint=None):
    scores = {}
    for txt in texts:
        lang = classify_text_lang(txt)
        if lang in ("zh", "en", "ja"):
            scores[lang] = scores.get(lang, 0) + max(1, len(re.sub(r"\s", "", txt)))
    if lang_hint in ("zh", "en", "ja"):
        total = sum(scores.values())
        return lang_hint, (scores.get(lang_hint, 0) / total if total else 1.0)
    if not scores:
        return "auto", 1.0
    dom = max(scores, key=scores.get)
    return dom, scores[dom] / sum(scores.values())


def transcribe_local(audio_media: Path, lang_hint=None):
    sherpa_onnx = ensure_asr_env()
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(audio_media), "-vn",
         "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
        capture_output=True, timeout=180,
    )
    if r.returncode != 0 or len(r.stdout) < 16000:
        raise RuntimeError("音频解码失败或时长过短")
    raw = np.frombuffer(r.stdout, dtype=np.float32).copy()
    dur_s = len(raw) / 16000.0
    noise_floor, snr_db, noisy = _noise_profile(raw)

    sense_rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(ASR_MODEL / "model.int8.onnx"), tokens=str(ASR_MODEL / "tokens.txt"),
        num_threads=2, language="auto", use_itn=True,
    )
    t0 = time.time()
    denoise_s = 0.0
    enhanced = None
    primary = raw
    if noisy:
        td = time.time()
        enhanced = _denoise_pcm(sherpa_onnx, raw, 12)
        denoise_s += time.time() - td
        primary = enhanced
    segments = _vad_segments(sherpa_onnx, primary)
    if not segments and float(np.sqrt(np.mean(raw * raw))) > 0.001:
        segments = [(a, min(a + 25 * 16000, len(raw))) for a in range(0, len(raw), 25 * 16000)]

    ta = time.time()
    probe_cache = {}

    def probe_lang(i):
        if i not in probe_cache:
            a, b = segments[i]
            probe_cache[i] = _transcribe_one(
                sense_rec, primary, a, min(b, a + 6 * 16000), sense_voice=True,
            )
        return probe_cache[i]

    first_text = ""
    for i in range(min(3, len(segments))):
        first_text = probe_lang(i)
        if len(first_text) >= 8:
            break
    default_lang = lang_hint if lang_hint in ("zh", "en", "ja") else classify_text_lang(first_text)
    recs = {"sensevoice": sense_rec}
    texts = []
    wanted_langs = []
    used_engines = []
    engine_counts = {}
    for i, (a, b) in enumerate(segments):
        if lang_hint in ("zh", "en", "ja"):
            wanted = lang_hint
        else:
            pt = probe_lang(i)
            pl = classify_text_lang(pt)
            wanted = pl if pl in ("zh", "en", "ja") and len(pt) >= 4 else default_lang
            if default_lang == "ja" and pl == "zh" and re.search(r"[\u3040-\u30ff]", pt):
                wanted = "ja"
        if wanted in SPECIAL_MODELS:
            if wanted not in recs:
                try:
                    recs[wanted] = ensure_special_recognizer(sherpa_onnx, wanted)
                except Exception as e:
                    log(f"{wanted} 专用模型不可用，该段回退 SenseVoice: {e}")
                    recs[wanted] = sense_rec
            rec = recs[wanted]
            engine = wanted if rec is not sense_rec else "sensevoice"
        else:
            rec = sense_rec
            engine = "sensevoice"
        texts.append(_transcribe_one(rec, primary, a, b, sense_voice=(rec is sense_rec)))
        wanted_langs.append(wanted)
        used_engines.append(engine)
        engine_counts[engine] = engine_counts.get(engine, 0) + 1
    rec = sense_rec
    asr_s = time.time() - ta
    dom, dom_share = _dominant_language(texts, lang_hint)

    retries = 0
    strong = None
    for i, (a, b) in enumerate(segments):
        old = texts[i]
        script_suspect = _engine_script_suspect(old, used_engines[i])
        need = ((not old and b - a > 8000) or _has_repeat_loop(old) or script_suspect or
                (_lang_mismatch(old, dom) and wanted_langs[i] == dom))
        if not need:
            continue
        if script_suspect:
            sense_txt = _transcribe_one(sense_rec, primary, a, b, sense_voice=True)
            if sense_txt and not _has_repeat_loop(sense_txt):
                texts[i] = sense_txt
                retries += 1
                continue
        if enhanced is None:
            td = time.time()
            enhanced = _denoise_pcm(sherpa_onnx, raw, 12)
            denoise_s += time.time() - td
        candidates = [old]
        if rec is not sense_rec:
            candidates.append(_transcribe_one(sense_rec, primary, a, b, sense_voice=True))
        if primary is not raw:
            candidates.append(_transcribe_one(rec, raw, a, b, sense_voice=(rec is sense_rec)))
        candidates.append(_transcribe_one(rec, enhanced, a, b, sense_voice=(rec is sense_rec)))

        def score(txt):
            value = 0.0
            value += 3.0 if txt else -8.0
            value += -10.0 if _has_repeat_loop(txt) else 4.0
            value += -8.0 if _lang_mismatch(txt, dom) else 4.0
            value += min(len(txt), 120) / 240.0
            return value

        best = max(candidates, key=score)
        if score(best) < 7.0:
            if strong is None:
                td = time.time()
                strong = _denoise_pcm(sherpa_onnx, raw, 0)
                denoise_s += time.time() - td
            strong_txt = _transcribe_one(rec, strong, a, b)
            if score(strong_txt) > score(best):
                best = strong_txt
        texts[i] = best
        retries += 1

    dom, dom_share = _dominant_language(texts, lang_hint)
    blocks = []
    for (a, b), txt in zip(segments, texts):
        if txt:
            sec = int(a / 16000)
            blocks.append(f"[{sec//60:02d}:{sec%60:02d}] {txt}")
    full_text = "\n".join(blocks).strip()
    clean_chars = len(re.sub(r"\s|\[.*?\]", "", full_text))
    chars_per_min = clean_chars / max(dur_s / 60.0, 0.2)
    anomalous = [t for t in texts if _lang_mismatch(t, dom)]
    lang_suspect = len(anomalous) >= 2 and dom_share < 0.8
    plain = re.sub(r"\[\d+:\d+\]\s*", "", full_text)
    repeat_loop = _has_repeat_loop(plain)
    low_speech = (chars_per_min < 12) or repeat_loop or len(full_text) < 20
    stats = {
        "noise": "noisy+dpdfnet" if noisy else "clean-or-light",
        "noise_floor": round(noise_floor, 5), "snr_db": round(snr_db, 1),
        "vad_segments": len(segments), "retries": retries, "engines": engine_counts,
        "denoise_s": round(denoise_s, 2), "asr_s": round(asr_s, 2),
        "processing_s": round(time.time() - t0, 2),
    }
    return full_text, low_speech, dur_s, stats["processing_s"], round(chars_per_min, 1), dom, lang_suspect, len(anomalous), stats


def download_dash_audio(client: BiliClient, bvid, cid, page_num, workdir: Path):
    ref_url = f"https://www.bilibili.com/video/{bvid}?p={page_num}"
    try:
        d = client.get_json("https://api.bilibili.com/x/player/playurl", params={"bvid": bvid, "cid": cid, "fnval": 16, "qn": 16})
        aus = ((d.get("data") or {}).get("dash") or {}).get("audio") or []
        if aus:
            a0 = sorted(aus, key=lambda a: a.get("bandwidth", 999999))[0]
            ap = workdir / f"audio_{cid}.m4s"
            if not ap.exists():
                download_stream(client.s, a0.get("baseUrl") or a0.get("base_url"), ap, ref_url)
            return ap
    except Exception as e:
        log(f"dash audio failed, fallback mp4 audio: {e}")
    mp4, _, _ = download_concat_mp4(client, bvid, cid, {"page": page_num}, workdir)
    return mp4


def make_contact_sheet(mp4_path: Path, duration_s: float, out_jpg: Path):
    dur = max(duration_s, 5.0)
    vf = f"fps={12.0/dur:.5f},scale=480:-1,tile=4x3"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(mp4_path), "-vf", vf, "-frames:v", "1", "-q:v", "3", str(out_jpg)],
        check=True, timeout=120,
    )
    return out_jpg if out_jpg.exists() and out_jpg.stat().st_size > 0 else None


def run_simple(client: BiliClient, bvid, pnum, run_dir: Path, lang_hint=None):
    view, meta_warn = get_view(client, bvid)
    pages = view.get("pages") or [{"cid": view["cid"], "page": 1, "part": "", "duration": view.get("duration", 0)}]
    target_page = pnum if pnum and 1 <= pnum <= len(pages) else (pages[0].get("page", 1) if pnum is None else 1)
    pg = next((p for p in pages if p.get("page") == target_page), pages[0])
    cid = pg["cid"]
    ref_url = f"https://www.bilibili.com/video/{bvid}?p={pg.get('page', 1)}"

    sub_text, sub_type, avail_subs = fetch_subtitles(client, bvid, cid, prefer_lang=lang_hint)
    text_path = run_dir / "transcript.txt"
    contact_sheet = None
    low_speech = False
    lang_suspect = False
    anom_count = 0
    asr_stats = {}

    if sub_text and len(sub_text) >= 10:
        body_text = sub_text
        source = "subtitle"
        asr_lang = sub_type
        chars = len(sub_text)
        extra_note = ""
    else:
        log("无可用匿名字幕，走本地免费语音转写")
        audio_media = download_dash_audio(client, bvid, cid, pg.get("page", 1), run_dir)
        asr_text, low_speech, dur_s, decode_s, cpm, asr_lang, lang_suspect, anom_count, asr_stats = transcribe_local(audio_media, lang_hint)
        source = "asr"
        body_text = asr_text if asr_text else "(未识别到清晰人声)"
        chars = len(asr_text)
        log(f"本地转写完成: {dur_s:.0f}s 音频处理 {decode_s:.1f}s, 字数 {chars}, 字/分钟 {cpm}, 统计 {asr_stats}")
        extra_note = (
            f"本地处理总耗时 {decode_s:.1f} 秒（识别 {asr_stats.get('asr_s', 0)} 秒、"
            f"去噪 {asr_stats.get('denoise_s', 0)} 秒、人声分段 {asr_stats.get('vad_segments', 0)} 段、"
            f"异常重听 {asr_stats.get('retries', 0)} 段；底噪模式 {asr_stats.get('noise', '')}）。"
        )
        if low_speech:
            mp4_path = None
            try:
                mp4_path, mp4_dur, _ = download_concat_mp4(client, bvid, cid, pg, run_dir)
            except Exception as e:
                log(f"拼图下载mp4失败: {e}")
            if mp4_path:
                cs = make_contact_sheet(mp4_path, ffprobe_duration(mp4_path) or mp4_dur, run_dir / "contact_sheet.jpg")
                contact_sheet = str(cs) if cs else None

    desc = re.sub(r"\s+", " ", view.get("desc") or "").strip()[:1000]
    context_header = (
        f"【视频标题】{view.get('title') or bvid}\n"
        f"【UP主】{(view.get('owner') or {}).get('name', '')}\n"
        f"【视频简介】{desc or '(无)'}\n"
        "【转写正文】\n"
    )
    text_path.write_text(context_header + body_text, encoding="utf-8")

    notes = []
    if avail_subs:
        notes.append(f"该视频官方字幕轨有: {','.join(avail_subs)}")
    if lang_suspect:
        notes.append(f"提示：识别文字中约 {anom_count} 个时间段与主导语种（{asr_lang}）不一致，可能是个别片段自动语种识别串台或背景音干扰，遇到对应处语句不通请如实说明存在识别噪声，不要硬编意思")
    if meta_warn:
        notes.append(meta_warn)
    if extra_note:
        notes.append(extra_note)
    if low_speech:
        notes.append("检测到解说人声极少或疑似背景音乐/循环误识别，已附12宫格画面拼图；请结合拼图说明判断依据，不要假装听清了所有内容。")
    if len(pages) > 1:
        notes.append(f"该视频共 {len(pages)} 个分P，本次为第 {pg.get('page', target_page)} 分P（其他分P可带 ?p= 序号发链接）。")

    next_guide = (
        f"用read_file读取text_path完整文字稿（本次语种/字幕类型为 {asr_lang}）。无论文字稿是中文、英文还是日文，你都必须完整读懂，"
        "默认用中文大白话向用户总结内容（用户明确要求保留外文原文或逐句翻译时才照做），严禁以‘英文/日文看不懂’为借口拒绝或只给标题概括。注明来源（subtitle=官方字幕，asr=本地语音转写可能有个别错字）；"
        "稿子开头的标题/简介只用于核对专名和有明显上下文依据的同音错字，没把握就保留不确定，不得借纠错编造视频没有的内容；"
        "若contact_sheet非空则用read_file一并查看该图。low_speech=true时须明确说明主要靠画面拼图判断、没听清解说，禁止装懂。"
    )
    return {
        "ok": True,
        "mode": "simple",
        "bvid": bvid,
        "cid": cid,
        "title": view.get("title") or bvid,
        "author": (view.get("owner") or {}).get("name", ""),
        "duration_s": pg.get("duration") or view.get("duration"),
        "source": source,
        "text_path": str(text_path),
        "chars": chars,
        "low_speech": low_speech,
        "contact_sheet": contact_sheet,
        "asr_lang": asr_lang,
        "asr_stats": asr_stats,
        "note": "；".join(notes),
        "next": next_guide,
    }


def split_under_80mb(mp4_path: Path, dur_s: float, out_dir: Path, prefix: str):
    out_dir.mkdir(parents=True, exist_ok=True)
    size_mb = mp4_path.stat().st_size / 1e6
    if size_mb <= 78.0:
        final = out_dir / f"{prefix}.mp4"
        if mp4_path.resolve() != final.resolve():
            os.replace(mp4_path, final)
        return [final]

    n_parts = max(2, math.ceil(size_mb / 70.0))
    seg_time = max(30, math.ceil(dur_s / n_parts))

    def _seg(reencode=False):
        for old in out_dir.glob(f"{prefix}_part*.mp4"):
            old.unlink()
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(mp4_path)]
        if reencode:
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-c:a", "aac", "-b:a", "96k"]
        else:
            cmd += ["-c", "copy"]
        cmd += ["-f", "segment", "-segment_time", str(seg_time), "-reset_timestamps", "1", str(out_dir / f"{prefix}_part%03d.mp4")]
        subprocess.run(cmd, check=True, timeout=900)
        parts = sorted(out_dir.glob(f"{prefix}_part*.mp4"))
        if not parts:
            return [], 0.0, 0.0
        durs = [ffprobe_duration(p) for p in parts]
        max_mb = max(p.stat().st_size for p in parts) / 1e6
        return parts, sum(durs), max_mb

    parts, sum_dur, max_mb = _seg(False)
    if not parts or max_mb > 95.0 or abs(sum_dur - dur_s) > max(8.0, dur_s * 0.06):
        log("无损切分不满足大小/时长校验，改用重编码切分保证边界精确")
        parts, sum_dur, max_mb = _seg(True)
    return parts


def run_full(client: BiliClient, bvid, pnum, run_dir: Path):
    view, meta_warn = get_view(client, bvid)
    pages = view.get("pages") or [{"cid": view["cid"], "page": 1, "part": "", "duration": view.get("duration", 0)}]
    if pnum and 1 <= pnum <= len(pages):
        target_pages = [p for p in pages if p.get("page") == pnum]
        page_note = f"链接指定了 ?p={pnum}，本次完整处理第 {pnum} 分P（共 {len(pages)} 个分P）。"
    else:
        target_pages = sorted(pages, key=lambda p: p.get("page", 0))
        page_note = f"本次完整处理全部 {len(target_pages)} 个分P。"

    all_chunks = []
    warns = [page_note]
    if meta_warn:
        warns.append(meta_warn)
    for pg in target_pages:
        cid = pg["cid"]
        pno = pg.get("page", 1)
        log(f"完整下载第 {pno} 分P (cid={cid})...")
        mp4, actual_dur, d_warn = download_concat_mp4(client, bvid, cid, pg, run_dir)
        if d_warn:
            warns.append(f"P{pno}: {d_warn}")
        exp_dur = pg.get("duration") or 0
        if exp_dur and abs(actual_dur - exp_dur) > max(6.0, exp_dur * 0.08):
            warns.append(f"P{pno} 时长校验有偏差：接口标称 {exp_dur}s，下载实际 {actual_dur:.1f}s（已按实际完整文件切分）")
        dur_for_split = ffprobe_duration(mp4) or actual_dur
        parts = split_under_80mb(mp4, dur_for_split, run_dir, f"bili_{bvid}_P{pno:02d}")
        for idx, p in enumerate(parts, 1):
            pd = ffprobe_duration(p)
            all_chunks.append({
                "index": len(all_chunks) + 1,
                "page": pno,
                "chunk": idx,
                "path": str(p),
                "dur_s": round(pd, 1),
                "size_mb": round(p.stat().st_size / 1e6, 1),
            })
        log(f"P{pno} 完成，共切为 {len(parts)} 个文件")

    warns = [w.rstrip("。") for w in warns]
    manifest = {
        "bvid": bvid,
        "title": view.get("title") or bvid,
        "author": (view.get("owner") or {}).get("name", ""),
        "pages_total": len(pages),
        "pages_processed": len(target_pages),
        "chunk_count": len(all_chunks),
        "total_duration_s": round(sum(c["dur_s"] for c in all_chunks), 1),
        "expected_duration_s": sum(p.get("duration", 0) for p in target_pages),
        "chunks": all_chunks,
        "notes": warns,
    }
    mpath = run_dir / "full_manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "ok": True,
        "mode": "full",
        "bvid": bvid,
        "title": manifest["title"],
        "chunk_count": manifest["chunk_count"],
        "total_duration_s": manifest["total_duration_s"],
        "expected_duration_s": manifest["expected_duration_s"],
        "manifest_path": str(mpath),
        "note": "；".join(warns),
        "next": "先用read_file读manifest_path拿到chunks列表，按index顺序对每个path调用read_file（每批2~3个按序读），清单全部读完才准总结回答，严禁只读部分或抽帧代替。若中途工具或上下文报错/超限，立即停下并如实报告只完整看到第几段、几分几秒。",
    }


def decide_full(text: str, explicit_flag: bool = False) -> bool:
    """代码写死模式判定：带“认真看/仔细看/完整看”进原片模式；“默认看/简单看”强制简单看；单独的“看完”不算。"""
    if explicit_flag:
        return True
    if "默认看" in text or "简单看" in text:
        return False
    return bool(re.search(r"认真看|仔细看|完整看", text))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input", help="B站链接、BV号或包含链接的消息原文")
    ap.add_argument("--full", action="store_true", help="认真看/完整看完原片模式")
    args = ap.parse_args()

    raw_url, bvid, pnum = extract_input(args.input)
    client = BiliClient(bvid_hint=bvid or "")
    if raw_url and "b23.tv" in raw_url:
        real = client.resolve_b23(raw_url)
        m_bv = re.search(r"BV[0-9A-Za-z]{10}", real)
        if m_bv:
            bvid = m_bv.group(0)
        m_p2 = re.search(r"[?&]p=(\d+)", real)
        if pnum is None and m_p2:
            pnum = int(m_p2.group(1))
    if not bvid:
        raise RuntimeError(f"未能从输入中解析出 BV 号或 b23.tv 短链: {args.input[:80]}")

    run_dir = RUNS_DIR / f"{bvid}_{int(time.time())}"
    run_dir.mkdir(parents=True, exist_ok=True)
    log(f"处理 BV={bvid} p={pnum} work={run_dir}")

    is_full = decide_full(args.input, args.full)
    log(f"模式判定结果: {'full' if is_full else 'simple'}")
    lang_hint = detect_lang_hint(args.input)
    result = run_full(client, bvid, pnum, run_dir) if is_full else run_simple(client, bvid, pnum, run_dir, lang_hint)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        log(err)
        print(json.dumps({"ok": False, "error": err}, ensure_ascii=False))
        sys.exit(1)
