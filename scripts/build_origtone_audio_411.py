#!/usr/bin/env python3
"""
4:11 全片（0:00–4:11.5 · shot05c–shot21）原片语气复刻 + Seed-VC 纯音色替换音频母带管线：
1. 对原片 0.00–252.00s 执行 Demucs (htdemucs --two-stems=vocals) 分离：
   - orig_vocals.wav：100% 保留焦晃/佟国维/张廷玉原片老戏骨干声
   - orig_bgm.wav：100% 保留原片清宫紧张弦乐伴奏与殿堂环境声
2. 按每句短窗运行 faster-whisper (CPU int8) 精确字级对齐，对 100% 原句直通、对改编专有名词用
   IndexTTS-2（以原片老戏骨本尊干声为 spk_audio_prompt + 同句干声为 emo_audio_prompt）无缝局部补丁。
3. 整句送入 Seed-VC（零样本 Speech-to-Speech 音色转换），锁死原片老戏骨全部停顿与戏腔起伏，
   仅将声带音色替换为特朗普 (trump) / 鲁比奥 (marco_rubio) / 贝森特 (scott_bessent) 本尊声音。
4. 严格执行句间防重叠保护（>=0.08s 间距），铺回原片清宫配乐，落盘全片干声、配乐与混音母带
   至 5TB Google Drive `outputs/audio_411/`，供下一阶段 MiniMax H3 Ref2VA 全片画面批处理直接绑定。
"""

from __future__ import annotations

import argparse
import gc
import importlib.metadata
import inspect
import json
import math
import os
os.environ.setdefault("USE_TF", "0")
os.environ.setdefault("TRANSFORMERS_NO_TF", "1")
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf


SR = 32000


# =============================================================================
# 全片 0:00–4:11.5 (shot05c–shot21) 局部原语气补丁配置表
# - mode == "passthrough": 100% 保留原片老戏骨干声直通 Seed-VC
# - mode == "patch": 保留原片老戏骨主干，仅对 replacements 指定的原词区间做原声线/原语气局部补丁
# - mode == "rewrite": 整句高度改编，用 IndexTTS-2 以原片老戏骨声线+同句情感整句生成后再走 Seed-VC
# =============================================================================
LINE_SPECS: list[dict[str, Any]] = [
    {
        "id": "shot05c",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 1.45,
        "end": 4.65,
        "mode": "patch",
        "orig_prompt": "为什么没有二阿哥胤礽的荐章啊？",
        "adapted_text": "为什么没有黄仁勋的荐章啊？",
        "replacements": [
            {"orig_keys": ["二阿哥胤礽", "二阿哥英人", "二阿哥应仍", "二阿哥", "阿哥"], "new_word": "黄仁勋", "context": "为什么没有，黄仁勋的荐章啊？", "match_keys": ["黄仁勋", "仁勋"], "fallback_span": (2.53, 4.03)},
        ],
    },
    {
        "id": "shot06a",
        "speaker": "marco_rubio",
        "orig_role": "tongguowei",
        "start": 5.90,
        "end": 9.00,
        "mode": "patch",
        "orig_prompt": "皇上这话奴才不明白",
        "adapted_text": "总统这话，奴才不明白。",
        "replacements": [
            {"orig_keys": ["皇上", "皇"], "new_word": "总统", "context": "总统这话，奴才不明白。", "match_keys": ["总统"], "fallback_span": (5.90, 6.44)},
        ],
    },
    {
        "id": "shot06b",
        "speaker": "marco_rubio",
        "orig_role": "tongguowei",
        "start": 9.45,
        "end": 11.65,
        "mode": "patch",
        "orig_prompt": "因为废二阿哥",
        "adapted_text": "因为废黄仁勋，",
        "replacements": [
            {"orig_keys": ["二阿哥", "阿哥"], "new_word": "黄仁勋", "context": "因为废黄仁勋，", "match_keys": ["黄仁勋", "仁勋"], "fallback_span": (10.76, 11.50)},
        ],
    },
    {
        "id": "shot06c",
        "speaker": "marco_rubio",
        "orig_role": "tongguowei",
        "start": 11.75,
        "end": 13.95,
        "mode": "patch",
        "orig_prompt": "所以才推荐新太子",
        "adapted_text": "所以才推荐新CEO，",
        "replacements": [
            {"orig_keys": ["新太子", "太子"], "new_word": "新CEO", "context": "所以才推荐新CEO，", "match_keys": ["新CEO", "新ceo", "CEO", "ceo"], "fallback_span": (12.96, 13.72)},
        ],
    },
    {
        "id": "shot06d",
        "speaker": "marco_rubio",
        "orig_role": "tongguowei",
        "start": 14.30,
        "end": 17.05,
        "mode": "patch",
        "orig_prompt": "怎么还会有推举二阿哥的荐章",
        "adapted_text": "怎么还会有推举黄仁勋的荐章？",
        "replacements": [
            {"orig_keys": ["二阿哥", "阿哥"], "new_word": "黄仁勋", "context": "怎么还会有推举黄仁勋的荐章？", "match_keys": ["黄仁勋", "仁勋"], "fallback_span": (15.88, 16.42)},
        ],
    },
    {
        "id": "shot07",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 17.20,
        "end": 29.30,
        "mode": "patch",
        "orig_prompt": "朕现在不是问你应不应该推举二阿哥，而是问你有没有人推举二阿哥",
        "adapted_text": "朕现在不是问你应不应该推举黄仁勋，而是问你有没有人推举黄仁勋！",
        "replacements": [
            {"orig_keys": ["二阿哥", "阿哥"], "new_word": "黄仁勋", "context": "不是问你应不应该推举黄仁勋，", "match_keys": ["黄仁勋", "仁勋"], "occurrence": 0},
            {"orig_keys": ["二阿哥", "阿哥"], "new_word": "黄仁勋", "context": "而是问你有没有人推举黄仁勋！", "match_keys": ["黄仁勋", "仁勋"], "occurrence": 1},
        ],
    },
    {
        "id": "shot08",
        "speaker": "marco_rubio",
        "orig_role": "tongguowei",
        "start": 29.40,
        "end": 42.80,
        "mode": "patch",
        "orig_prompt": "有倒是有，不过多数是废太子一党的人，像托合齐、耿索图、凌普等，他们写的荐章当然不能作数",
        "adapted_text": "有倒是有，不过多数是前CEO一党的人，像科莱特·克雷斯、马拉科夫斯基、杰伊·普里等，他们写的荐章当然不能作数。",
        "replacements": [
            {"orig_keys": ["废太子", "太子"], "new_word": "前CEO", "context": "不过多数是前CEO一党的人，", "match_keys": ["前CEO", "前ceo", "CEO"]},
            {"orig_keys": ["托合齐耿索图凌普", "托合齐", "索图凌普", "凌普"], "expand_to": ["等"], "new_word": "科莱特克雷斯、马拉科夫斯基、杰伊普里", "context": "像科莱特克雷斯、马拉科夫斯基、杰伊普里等，", "match_keys": ["科莱特", "克雷斯"]},
        ],
    },
    {
        "id": "shot09a",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 42.85,
        "end": 45.60,
        "mode": "patch",
        "orig_prompt": "那么王掞呢",
        "adapted_text": "那么马斯克呢？",
        "replacements": [
            {"orig_keys": ["王掞", "王琰", "王闪", "王山", "王先", "王"], "new_word": "马斯克", "context": "那么马斯克呢？", "match_keys": ["马斯克"]},
        ],
    },
    {
        "id": "shot09b",
        "speaker": "marco_rubio",
        "orig_role": "tongguowei",
        "start": 45.65,
        "end": 48.50,
        "mode": "patch",
        "orig_prompt": "王掞的荐章也不能作数",
        "adapted_text": "马斯克的荐章也不能作数。",
        "replacements": [
            {"orig_keys": ["王掞", "王琰", "王闪", "王山", "王先", "王"], "new_word": "马斯克", "context": "马斯克的荐章也不能作数。", "match_keys": ["马斯克"]},
        ],
    },
    {
        "id": "shot10",
        "speaker": "marco_rubio",
        "orig_role": "tongguowei",
        "start": 48.55,
        "end": 58.50,
        "mode": "patch",
        "orig_prompt": "王掞十一月一日在乾清宫狂悖犯上，当时就被皇上驳斥了，所以他写的荐章也不能作数",
        "adapted_text": "马斯克十一月十二日在白宫椭圆形办公室狂悖犯上，当时就被总统驳斥了，所以他写的荐章也不能作数。",
        "replacements": [
            {"orig_keys": ["王掞十一月一日在乾清宫", "王掞", "乾清宫"], "expand_from_start": True, "expand_to": ["狂"], "new_word": "马斯克十一月十二日在白宫椭圆形办公室", "context": "马斯克十一月十二日在白宫椭圆形办公室狂悖犯上，", "match_keys": ["马斯克"]},
            {"orig_keys": ["皇上", "皇"], "new_word": "总统", "context": "当时就被总统驳斥了，", "match_keys": ["总统"]},
        ],
    },
    {
        "id": "shot11a",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 58.60,
        "end": 69.90,
        "mode": "patch",
        "orig_prompt": "你们你们，你们中间有没有人推举二阿哥的",
        "adapted_text": "你们、你们……你们中间，有没有人推举黄仁勋的？",
        "replacements": [
            {"orig_keys": ["二阿哥", "阿哥"], "new_word": "黄仁勋", "context": "有没有人推举黄仁勋的？", "match_keys": ["黄仁勋", "仁勋"]},
        ],
    },
    {
        "id": "shot11b",
        "speaker": "scott_bessent",
        "orig_role": "zhangtingyu",
        "start": 69.95,
        "end": 79.00,
        "mode": "patch",
        "orig_prompt": "有，臣推举的就是二阿哥胤礽",
        "adapted_text": "有，臣推举的就是黄仁勋。",
        "replacements": [
            {"orig_keys": ["二阿哥胤礽", "二阿哥英人", "二阿哥", "阿哥"], "new_word": "黄仁勋", "context": "有，臣推举的就是黄仁勋。", "match_keys": ["黄仁勋", "仁勋"]},
        ],
    },
    {
        "id": "shot12",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 104.60,
        "end": 118.05,
        "mode": "passthrough",
        "orig_prompt": "你们有些事啊，可能会觉得很奇怪，甚至有人会认为朕是出尔反尔，这里朕要说明一下",
        "adapted_text": "你们有些事啊，可能会觉得很奇怪，甚至有人会认为朕是出尔反尔。这里，朕要说明一下：",
        "replacements": [],
    },
    {
        "id": "shot13",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 118.10,
        "end": 130.65,
        "mode": "patch",
        "orig_prompt": "废黜太子，是朕一人独断专行，事先没有和你们商量，这有几个原因",
        "adapted_text": "废黜CEO，是英伟达董事会独断专行，事先没有和你们商量。这有几个原因：",
        "replacements": [
            {"orig_keys": ["太子"], "new_word": "CEO", "context": "废黜CEO，", "match_keys": ["CEO", "ceo"]},
            {"orig_keys": ["朕一人", "一人"], "new_word": "英伟达董事会", "context": "是英伟达董事会独断专行，", "match_keys": ["英伟达董事会", "英伟达"]},
        ],
    },
    {
        "id": "shot14",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 130.70,
        "end": 147.35,
        "mode": "patch",
        "orig_prompt": "一是朕当时驻跸热河，事起肘腋之间许多情形晦暗不明，为天下想，为列祖列宗想，也不得不乾纲独断",
        "adapted_text": "一是朕当时驻跸海湖庄园，事起肘腋之间，许多情形晦暗不明，为美股与AI霸权想、为美利坚国运想，也不得不先稳大局；",
        "replacements": [
            {"orig_keys": ["热河", "河"], "new_word": "海湖庄园", "context": "一是朕当时驻跸海湖庄园，", "match_keys": ["海湖庄园", "海湖"]},
            {"orig_keys": ["为天下想", "天下想", "列祖列宗"], "expand_to_end": True, "new_word": "为美股与AI霸权想、为美利坚国运想，也不得不先稳大局", "context": "为美股与AI霸权想、为美利坚国运想，也不得不先稳大局。", "match_keys": ["为美股", "美股"]},
        ],
    },
    {
        "id": "shot15",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 147.40,
        "end": 164.65,
        "mode": "patch",
        "orig_prompt": "二是当时胤礽的荒诞不经，实在是叫人不可忍，也不可解",
        "adapted_text": "二是当时黄仁勋的荒诞不经，实在是叫人不可忍，也不可解。",
        "replacements": [
            {"orig_keys": ["胤礽", "英人", "应仍", "太子", "二阿哥"], "new_word": "黄仁勋", "context": "二是当时黄仁勋的荒诞不经，", "match_keys": ["黄仁勋", "仁勋"]},
        ],
    },
    {
        "id": "shot16",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 164.70,
        "end": 191.40,
        "mode": "patch",
        "orig_prompt": "但事后看来，他的那些事情，有些是捕风捉影纯属子虚，有的则是着了别人的魇镇，张廷玉的折子写得好啊",
        "adapted_text": "但事后看来，他的那些事情，有些是捕风捉影、纯属子虚，有的则是著了别人的暗算，才使得一时失察、进退失据。贝森特的折子写得好啊：",
        "replacements": [
            {"orig_keys": ["魇镇", "暗算", "演阵", "眼镇"], "new_word": "暗算，才使得一时失察、进退失据", "context": "有的则是著了别人的暗算，才使得一时失察、进退失据。", "match_keys": ["暗算"]},
            {"orig_keys": ["张廷玉", "廷玉"], "new_word": "贝森特", "context": "贝森特的折子写得好啊！", "match_keys": ["贝森特"]},
        ],
    },
    {
        "id": "shot17",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 191.45,
        "end": 197.15,
        "mode": "rewrite",
        "orig_prompt": "所谓无心为恶，虽恶不罚，况太子之过因心疾所致",
        "adapted_text": "所谓无心为恶，虽恶不罚。况且黄仁勋之过因风波所致，如今既已辞职退居外部，正合外部寻帅之规。",
        "replacements": [],
    },
    {
        "id": "shot18",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 197.20,
        "end": 205.85,
        "mode": "rewrite",
        "orig_prompt": "伏祈陛下念父子之情，施德化之道，外则延良医以药石治其病，内则教诲以圣德感其心",
        "adapted_text": "伏祈总统念昔日知遇之情、施宽容之道，外则增设首席合规官以制度治其弊，内则礼聘归位以圣意感其心，",
        "replacements": [],
    },
    {
        "id": "shot19a",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 205.90,
        "end": 217.35,
        "mode": "rewrite",
        "orig_prompt": "倘能使太子病去身健，修心向善，则不仅为天家之福，亦天下臣民之福。张廷玉！",
        "adapted_text": "倘能使黄仁勋重振英伟达、修心向善，则不仅为硅谷之福，亦美利坚与天下股民之福。——贝森特！",
        "replacements": [],
    },
    {
        "id": "shot19b",
        "speaker": "scott_bessent",
        "orig_role": "zhangtingyu",
        "start": 217.35,
        "end": 218.55,
        "mode": "passthrough",
        "orig_prompt": "臣在",
        "adapted_text": "臣在！",
        "replacements": [],
    },
    {
        "id": "shot20",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 218.60,
        "end": 236.25,
        "mode": "patch",
        "orig_prompt": "你这个书读得好啊，好就好在时刻不忘圣人的忠恕之道，与人为善，好就好在时刻以江山社稷为重",
        "adapted_text": "你这个书读得好啊！好就好在，时刻不忘大局的忠恕之道，与人为善；好就好在，时刻以美利坚AI江山社稷为重，",
        "replacements": [
            {"orig_keys": ["圣人"], "new_word": "大局", "context": "时刻不忘大局的忠恕之道，", "match_keys": ["大局"]},
            {"orig_keys": ["江山社稷"], "new_word": "美利坚AI江山社稷", "context": "好就好在时刻以美利坚AI江山社稷为重，", "match_keys": ["美利坚"]},
        ],
    },
    {
        "id": "shot21",
        "speaker": "trump",
        "orig_role": "kangxi",
        "start": 236.30,
        "end": 250.90,
        "mode": "patch",
        "orig_prompt": "而不像有些人，趋红踩黑，见风使舵，想的不是江山社稷，而是他自己的禄位",
        "adapted_text": "而不像有些人，趋红踩黑、见风使舵，想的不是江山社稷，而是他自己的选票与禄位！",
        "replacements": [
            {"orig_keys": ["禄位", "路位", "鹿位"], "new_word": "选票与禄位", "context": "而是他自己的选票与禄位！", "match_keys": ["选票"]},
        ],
    },
]


def run_cmd(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    print("[CMD]", " ".join(str(c) for c in cmd), flush=True)
    return subprocess.run([str(c) for c in cmd], cwd=str(cwd) if cwd else None, check=check, text=True)


def load_mono(path: Path, sr: int = SR) -> np.ndarray:
    tmp = path.with_suffix(".tmp_mono.wav")
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(path), "-ac", "1", "-ar", str(sr), "-acodec", "pcm_s16le", str(tmp)],
        check=True,
    )
    data, _ = sf.read(str(tmp), dtype="float32")
    tmp.unlink(missing_ok=True)
    if data.ndim > 1:
        data = data.mean(axis=1)
    return data.astype(np.float32)


def save_wav(path: Path, data: np.ndarray, sr: int = SR) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.clip(data, -0.98, 0.98), sr, subtype="PCM_16")
    return path


def rms_db(arr: np.ndarray) -> float:
    if len(arr) == 0:
        return -90.0
    val = float(np.sqrt(np.mean(arr.astype(np.float64) ** 2)))
    return 20.0 * math.log10(max(val, 1e-6))


def match_rms(src: np.ndarray, ref: np.ndarray, max_gain: float = 2.5) -> np.ndarray:
    if len(src) == 0 or len(ref) == 0:
        return src
    r_src = float(np.sqrt(np.mean(src.astype(np.float64) ** 2))) + 1e-6
    r_ref = float(np.sqrt(np.mean(ref.astype(np.float64) ** 2))) + 1e-6
    gain = min(max_gain, max(1.0 / max_gain, r_ref / r_src))
    return (src * gain).astype(np.float32)


def crossfade_concat(parts: list[np.ndarray], xfade_sec: float = 0.022, sr: int = SR) -> np.ndarray:
    parts = [p for p in parts if len(p) > 0]
    if not parts:
        return np.zeros(0, dtype=np.float32)
    out = parts[0].copy()
    xf = int(round(xfade_sec * sr))
    for nxt in parts[1:]:
        n = min(xf, len(out) // 3, len(nxt) // 3)
        if n <= 1:
            out = np.concatenate([out, nxt])
        else:
            w_out = np.linspace(1.0, 0.0, n, dtype=np.float32)
            w_in = np.linspace(0.0, 1.0, n, dtype=np.float32)
            blend = out[-n:] * w_out + nxt[:n] * w_in
            out = np.concatenate([out[:-n], blend, nxt[n:]])
    return out


def trim_silence(arr: np.ndarray, thresh_db: float = -42.0, pad_sec: float = 0.03, sr: int = SR) -> np.ndarray:
    win = int(0.02 * sr)
    if len(arr) <= win:
        return arr
    thresh = 10.0 ** (thresh_db / 20.0)
    active = []
    for i in range(0, len(arr) - win, win // 2):
        seg = arr[i:i + win]
        if float(np.sqrt(np.mean(seg ** 2))) > thresh:
            active.append(i)
    if not active:
        return arr
    pad = int(pad_sec * sr)
    s = max(0, active[0] - pad)
    e = min(len(arr), active[-1] + win + pad)
    return arr[s:e].copy()


def time_stretch(arr: np.ndarray, target_dur: float, min_rate: float = 0.90, max_rate: float = 1.18, sr: int = SR) -> np.ndarray:
    cur_dur = len(arr) / sr
    if cur_dur <= 0.05 or target_dur <= 0.05:
        return arr
    rate = cur_dur / target_dur
    if 0.96 <= rate <= 1.04:
        return arr
    rate = max(min_rate, min(max_rate, rate))
    tmp_in = Path("/tmp/_ts411_in.wav")
    tmp_out = Path("/tmp/_ts411_out.wav")
    save_wav(tmp_in, arr, sr)
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(tmp_in), "-af", f"atempo={rate:.4f}", "-ac", "1", "-ar", str(sr), "-acodec", "pcm_s16le", str(tmp_out)],
        check=True,
    )
    res, _ = sf.read(str(tmp_out), dtype="float32")
    tmp_in.unlink(missing_ok=True)
    tmp_out.unlink(missing_ok=True)
    return res.astype(np.float32)


def transcribe_chars(whisper_model: Any, wav_path: Path, initial_prompt: str = "") -> list[dict[str, Any]]:
    audio_16k = load_mono(wav_path, sr=16000)
    segments, _ = whisper_model.transcribe(
        audio_16k,
        language="zh",
        word_timestamps=True,
        vad_filter=False,
        initial_prompt=initial_prompt,
    )
    chars: list[dict[str, Any]] = []
    for seg in segments:
        for w in (seg.words or []):
            token = w.word.strip()
            clean_chars = [c for c in token if not c.isspace()]
            if not clean_chars:
                continue
            dt = max(0.02, float(w.end) - float(w.start)) / len(clean_chars)
            for idx, ch in enumerate(clean_chars):
                chars.append({
                    "ch": ch,
                    "start": float(w.start) + idx * dt,
                    "end": float(w.start) + (idx + 1) * dt,
                })
    return chars


def find_span_occ(chars: list[dict[str, Any]], targets: list[str], occurrence: int = 0) -> tuple[float, float] | None:
    text = "".join(c["ch"] for c in chars)
    for tgt in targets:
        start_pos = 0
        found = -1
        for _ in range(occurrence + 1):
            pos = text.find(tgt, start_pos)
            if pos == -1:
                found = -1
                break
            found = pos
            start_pos = pos + len(tgt)
        if found != -1:
            return chars[found]["start"], chars[found + len(tgt) - 1]["end"]
    return None


def ensure_deps(seed_vc_dir: Path, indextts_dir: Path) -> None:
    for pkg, mod in [
        ("demucs", "demucs"),
        ("faster-whisper", "faster_whisper"),
        ("soundfile", "soundfile"),
        ("librosa", "librosa"),
        ("munch", "munch"),
        ("einops", "einops"),
        ("hf_xet", "hf_xet"),
    ]:
        try:
            __import__(mod)
        except Exception:
            run_cmd([sys.executable, "-m", "pip", "install", "-q", pkg])

    if not (seed_vc_dir / "inference.py").is_file():
        if seed_vc_dir.exists():
            shutil.rmtree(seed_vc_dir)
        run_cmd(["git", "clone", "--depth", "1", "https://github.com/Plachtaa/seed-vc.git", str(seed_vc_dir)])

    try:
        __import__("dac")
    except Exception:
        # 用 --no-deps 安装 descript-audio-codec，避免降级 protobuf 破坏 transformers/TF
        run_cmd([sys.executable, "-m", "pip", "install", "-q", "--no-deps", "descript-audio-codec", "argbind"])

    try:
        tf_ver = importlib.metadata.version("transformers")
    except Exception:
        tf_ver = ""
    if not tf_ver.startswith("4.52"):
        run_cmd([sys.executable, "-m", "pip", "install", "-q", "transformers==4.52.1", "huggingface_hub>=0.30,<1.0"])

    for pkg in ("pyyaml", "scipy", "torchaudio", "hydra-core", "omegaconf", "json5"):
        try:
            __import__(pkg.replace("-", "_").split("_")[0])
        except Exception:
            run_cmd([sys.executable, "-m", "pip", "install", "-q", pkg])

    if not (indextts_dir / "indextts" / "infer_v2.py").is_file():
        if indextts_dir.exists():
            shutil.rmtree(indextts_dir)
        run_cmd(["git", "clone", "--depth", "1", "https://github.com/index-tts/index-tts.git", str(indextts_dir)])

    for pkg, mod in [
        ("openai-whisper", "whisper"),
        ("tiktoken", "tiktoken"),
        ("cn2an", "cn2an"),
        ("g2p-en", "g2p_en"),
        ("jieba", "jieba"),
        ("pypinyin", "pypinyin"),
        ("WeTextProcessing", "tn"),
        ("sentencepiece", "sentencepiece"),
        ("safetensors", "safetensors"),
        ("accelerate", "accelerate"),
        ("modelscope", "modelscope"),
    ]:
        try:
            __import__(mod)
        except Exception:
            run_cmd([sys.executable, "-m", "pip", "install", "-q", pkg], check=False)

    try:
        pb_ver = importlib.metadata.version("protobuf")
    except Exception:
        pb_ver = ""
    if pb_ver.startswith("3.") or pb_ver.startswith("4."):
        run_cmd([sys.executable, "-m", "pip", "install", "-q", "protobuf>=5.29.1,<7"], check=False)


def ensure_voice_refs(project_dir: Path, plan_path: Path, work_dir: Path) -> dict[str, Path]:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    refs: dict[str, Path] = {}
    raw_dir = work_dir / "raw_voices"
    raw_dir.mkdir(parents=True, exist_ok=True)
    import urllib.request
    for spk, cfg in plan["voice_sources"].items():
        target = project_dir / cfg["local_rel"]
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and target.stat().st_size > 20_000:
            refs[spk] = target
            print(f"[声纹复用] {spk:14s} -> {target}", flush=True)
            continue
        url = cfg["url"]
        ext = Path(url.split("?")[0]).suffix or ".ogg"
        raw_f = raw_dir / f"{spk}_raw{ext}"
        req = urllib.request.Request(url, headers={"User-Agent": "AI-Video/2.0"})
        with urllib.request.urlopen(req, timeout=120) as resp, raw_f.open("wb") as out:
            shutil.copyfileobj(resp, out)
        run_cmd([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-ss", f"{float(cfg.get('clip_start_sec', 8.0)):.2f}",
            "-t", f"{float(cfg.get('clip_duration_sec', 12.0)):.2f}",
            "-i", str(raw_f),
            "-af", "highpass=f=85,lowpass=f=11000,loudnorm=I=-18:TP=-1.5:LRA=8",
            "-ac", "1", "-ar", "24000", "-acodec", "pcm_s16le",
            str(target),
        ])
        refs[spk] = target
        print(f"[声纹就绪] {spk:14s} -> {target}", flush=True)
    return refs


def run_seed_vc(
    seed_vc_dir: Path,
    source_wav: Path,
    target_wav: Path,
    out_dir: Path,
    diffusion_steps: int = 35,
    cfg_rate: float = 0.7,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    existing = sorted(out_dir.glob("vc_*.wav"), key=lambda p: p.stat().st_mtime)
    if existing and existing[-1].stat().st_size > 4000:
        return existing[-1]
    before = set(out_dir.glob("*.wav"))
    run_cmd(
        [
            sys.executable,
            str(seed_vc_dir / "inference.py"),
            "--source", str(source_wav),
            "--target", str(target_wav),
            "--output", str(out_dir),
            "--diffusion-steps", str(diffusion_steps),
            "--length-adjust", "1.0",
            "--inference-cfg-rate", str(cfg_rate),
            "--f0-condition", "False",
            "--semi-tone-shift", "0",
            "--fp16", "True",
        ],
        cwd=seed_vc_dir,
    )
    after = sorted(set(out_dir.glob("*.wav")) - before, key=lambda p: p.stat().st_mtime)
    if not after:
        after = sorted(out_dir.glob("*.wav"), key=lambda p: p.stat().st_mtime)
    if not after:
        raise FileNotFoundError(f"Seed-VC 未生成输出: {out_dir}")
    return after[-1]


def synth_word_in_context(
    tts: Any,
    infer_sig: Any,
    wmodel: Any,
    spk_prompt: Path,
    emo_prompt: Path,
    context: str,
    new_word: str,
    match_keys: list[str],
    work_dir: Path,
    tag: str,
) -> np.ndarray:
    raw_wav = work_dir / f"patch_{tag}_full.wav"
    kwargs: dict[str, Any] = {
        "spk_audio_prompt": str(spk_prompt),
        "text": context,
        "output_path": str(raw_wav),
    }
    if "emo_audio_prompt" in infer_sig:
        kwargs["emo_audio_prompt"] = str(emo_prompt)
    if "emo_alpha" in infer_sig:
        kwargs["emo_alpha"] = 0.95
    if "verbose" in infer_sig:
        kwargs["verbose"] = False
    tts.infer(**kwargs)

    # 若整个新词就是整个 context（例如长改编尾句），直接返回整段
    if len(new_word) >= len(context) - 3:
        return trim_silence(load_mono(raw_wav, SR), thresh_db=-42.0, pad_sec=0.025)

    arr = load_mono(raw_wav, SR)
    chars = transcribe_chars(wmodel, raw_wav, initial_prompt=context)
    # 找起点（match_keys 首个匹配）和终点（如果 new_word 较长则匹配尾字或取长度估计）
    span = find_span_occ(chars, match_keys, 0)
    if span is not None:
        s_t = max(0.0, span[0] - 0.03)
        # 如果 new_word 比 match_keys[0] 长，尝试找到 new_word 末尾两字
        e_t = span[1] + 0.04
        tail_key = new_word[-2:] if len(new_word) >= 4 else ""
        if tail_key:
            tail_span = find_span_occ(chars, [tail_key], 0)
            if tail_span is not None and tail_span[1] >= span[0]:
                e_t = tail_span[1] + 0.04
        e_t = min(len(arr) / SR, e_t)
        clip = arr[int(s_t * SR):int(e_t * SR)]
        if len(clip) > int(0.18 * SR):
            print(f"    [补词定位] {tag}: {new_word} -> [{s_t:.2f}s-{e_t:.2f}s] ({len(clip)/SR:.2f}s)", flush=True)
            return clip

    # 兜底：短词直出
    print(f"    [补词兜底] {tag}: 直接合成 '{new_word}'", flush=True)
    solo_wav = work_dir / f"patch_{tag}_solo.wav"
    kwargs["text"] = new_word
    kwargs["output_path"] = str(solo_wav)
    tts.infer(**kwargs)
    return trim_silence(load_mono(solo_wav, SR), thresh_db=-42.0, pad_sec=0.025)


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 4:11 全片原片语气局部补词 + Seed-VC 纯音色替换音频母带")
    parser.add_argument("--project-dir", default="/content/drive/MyDrive/AI_Video/projects/02_yongzheng_ep12_huang")
    parser.add_argument("--repo-root", default="/content/AI-Video")
    parser.add_argument("--shared-models-dir", default="/content/drive/MyDrive/AI_Video/shared/models")
    parser.add_argument("--work-dir", default="/content/work_audio_411")
    parser.add_argument("--seed-vc-dir", default="/content/Seed-VC")
    parser.add_argument("--indextts-dir", default="/content/index-tts")
    parser.add_argument("--diffusion-steps", type=int, default=35)
    parser.add_argument("--total-sec", type=float, default=251.5)
    args = parser.parse_args()

    project_dir = Path(args.project_dir)
    repo_root = Path(args.repo_root)
    shared_models_dir = Path(args.shared_models_dir)
    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    seed_vc_dir = Path(args.seed_vc_dir)
    indextts_dir = Path(args.indextts_dir)

    raw_video = project_dir / "videos" / "raw_court_ep12.mp4"
    plan_path = repo_root / "projects" / "02_yongzheng_ep12_huang" / "dubbing_plan_shot01_21.json"
    if not raw_video.is_file():
        raise FileNotFoundError(f"找不到原片视频: {raw_video}")

    ensure_deps(seed_vc_dir, indextts_dir)
    voice_refs = ensure_voice_refs(project_dir, plan_path, work_dir)
    ckpt_dir = shared_models_dir / "indextts2"
    if not (ckpt_dir / "config.yaml").is_file():
        from huggingface_hub import snapshot_download
        ckpt_dir.mkdir(parents=True, exist_ok=True)
        snapshot_download(repo_id="IndexTeam/IndexTTS-2", local_dir=str(ckpt_dir))

    out_drive_dir = project_dir / "outputs" / "audio_411"
    out_drive_dir.mkdir(parents=True, exist_ok=True)
    patched_dir = out_drive_dir / "patched_orig_actor"
    vc_dir = out_drive_dir / "vc_clauses"
    patched_dir.mkdir(parents=True, exist_ok=True)
    vc_dir.mkdir(parents=True, exist_ok=True)

    # -------------------------------------------------------------------------
    # Stage 1: 全片 0:00–4:11.5 Demucs 分离「原片老戏骨干声」+「原片清宫配乐」
    # -------------------------------------------------------------------------
    orig_full_wav = work_dir / "orig_411.wav"
    if not orig_full_wav.is_file():
        run_cmd([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-ss", "0.00", "-t", f"{args.total_sec:.2f}", "-i", str(raw_video),
            "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2",
            str(orig_full_wav),
        ])

    stem_dir = work_dir / "demucs" / "htdemucs" / orig_full_wav.stem
    if not (stem_dir / "vocals.wav").is_file():
        run_cmd([
            sys.executable, "-m", "demucs", "-n", "htdemucs", "--two-stems=vocals",
            "-o", str(work_dir / "demucs"), str(orig_full_wav),
        ])

    orig_vocals = load_mono(stem_dir / "vocals.wav", SR)
    orig_bgm = load_mono(stem_dir / "no_vocals.wav", SR)
    save_wav(out_drive_dir / "bgm_411.wav", orig_bgm, SR)

    # 提取三位原片老戏骨本尊干净参考干声（供局部补词使用，确保 100% 同声线同戏腔）
    orig_actor_refs = {
        "kangxi": save_wav(work_dir / "ref_orig_kangxi.wav", orig_vocals[int(105.0 * SR):int(115.0 * SR)], SR),
        "tongguowei": save_wav(work_dir / "ref_orig_tong.wav", orig_vocals[int(5.9 * SR):int(16.8 * SR)], SR),
        "zhangtingyu": save_wav(work_dir / "ref_orig_zhang.wav", orig_vocals[int(70.0 * SR):int(78.8 * SR)], SR),
    }

    # -------------------------------------------------------------------------
    # Stage 2 & 3: 逐句短窗 Whisper 对齐 + IndexTTS-2 原声线局部补词（支持断点复用）
    # -------------------------------------------------------------------------
    need_patch = [sp for sp in LINE_SPECS if not (patched_dir / f"{sp['id']}.wav").is_file()]
    if need_patch:
        from faster_whisper import WhisperModel
        sys.path.insert(0, str(indextts_dir))
        from indextts.infer_v2 import IndexTTS2  # type: ignore

        print(f"[Stage 2-3] 待处理 {len(need_patch)} 句原片语气母带，加载 Whisper(CPU int8) + IndexTTS-2...", flush=True)
        wmodel = WhisperModel("medium", device="cpu", compute_type="int8")
        init_sig = inspect.signature(IndexTTS2.__init__).parameters
        init_kwargs: dict[str, Any] = {"cfg_path": str(ckpt_dir / "config.yaml"), "model_dir": str(ckpt_dir)}
        if "use_fp16" in init_sig:
            init_kwargs["use_fp16"] = True
        if "use_cuda_kernel" in init_sig:
            init_kwargs["use_cuda_kernel"] = False
        if "use_deepspeed" in init_sig:
            init_kwargs["use_deepspeed"] = False
        tts = IndexTTS2(**init_kwargs)
        infer_sig = inspect.signature(tts.infer).parameters

        for sp in need_patch:
            lid = sp["id"]
            t0, t1 = float(sp["start"]), float(sp["end"])
            seg_arr = orig_vocals[int(t0 * SR):int(t1 * SR)].copy()
            seg_wav = save_wav(work_dir / f"orig_{lid}.wav", seg_arr, SR)
            out_patched = patched_dir / f"{lid}.wav"
            actor_ref = orig_actor_refs[sp["orig_role"]]

            print(f"\n  [句段 {lid}] {t0:.2f}s–{t1:.2f}s | mode={sp['mode']} | {sp['adapted_text']}", flush=True)

            if sp["mode"] == "passthrough":
                save_wav(out_patched, trim_silence(seg_arr, -42.0, 0.04), SR)
                print(f"    -> 100% 原片老戏骨干声直通 ({len(seg_arr)/SR:.2f}s)", flush=True)
                continue

            if sp["mode"] == "rewrite":
                rw_wav = work_dir / f"rewrite_{lid}.wav"
                kwargs: dict[str, Any] = {
                    "spk_audio_prompt": str(actor_ref),
                    "text": sp["adapted_text"],
                    "output_path": str(rw_wav),
                }
                if "emo_audio_prompt" in infer_sig:
                    kwargs["emo_audio_prompt"] = str(seg_wav)
                if "emo_alpha" in infer_sig:
                    kwargs["emo_alpha"] = 0.95
                if "verbose" in infer_sig:
                    kwargs["verbose"] = False
                tts.infer(**kwargs)
                rw_arr = match_rms(trim_silence(load_mono(rw_wav, SR), -42.0, 0.04), seg_arr)
                save_wav(out_patched, rw_arr, SR)
                print(f"    -> 原片老戏骨声线+同句情感整句生成 ({len(rw_arr)/SR:.2f}s)", flush=True)
                continue

            # mode == "patch": 保留原片老戏骨主干，仅局部补丁专有名词！
            chars = transcribe_chars(wmodel, seg_wav, initial_prompt=sp["orig_prompt"])
            print(f"    [Whisper短窗] {''.join(c['ch'] for c in chars)}", flush=True)

            edits: list[tuple[float, float, np.ndarray]] = []
            for r_idx, rep in enumerate(sp["replacements"]):
                occ = int(rep.get("occurrence", 0))
                span = find_span_occ(chars, rep["orig_keys"], occ)
                if span is None and "fallback_span" in rep:
                    fs0, fs1 = rep["fallback_span"]
                    span = (max(0.0, fs0 - t0), max(0.1, fs1 - t0))
                if span is None:
                    print(f"    [警告] 未定位原词 {rep['orig_keys']}，该句回退为原片声线+同句情感整句生成以防漏词！", flush=True)
                    edits = []
                    break
                rs, re_t = span
                if rep.get("expand_from_start"):
                    rs = 0.0
                if "expand_to" in rep:
                    to_span = find_span_occ(chars, rep["expand_to"], 0)
                    if to_span is not None and to_span[0] > rs:
                        re_t = to_span[0]
                if rep.get("expand_to_end"):
                    re_t = len(seg_arr) / SR

                word_clip = synth_word_in_context(
                    tts, infer_sig, wmodel, actor_ref, seg_wav,
                    rep["context"], rep["new_word"], rep["match_keys"],
                    work_dir, f"{lid}_r{r_idx}",
                )
                word_clip = match_rms(word_clip, seg_arr)
                edits.append((rs, re_t, word_clip))

            if not edits:
                # 兜底：若某个长词 Whisper 没匹配上，用原片老戏骨声线+同句情感整句直出，确保零错词漏词！
                rw_wav = work_dir / f"fallback_{lid}.wav"
                kwargs = {"spk_audio_prompt": str(actor_ref), "text": sp["adapted_text"], "output_path": str(rw_wav)}
                if "emo_audio_prompt" in infer_sig:
                    kwargs["emo_audio_prompt"] = str(seg_wav)
                if "emo_alpha" in infer_sig:
                    kwargs["emo_alpha"] = 0.95
                if "verbose" in infer_sig:
                    kwargs["verbose"] = False
                tts.infer(**kwargs)
                rw_arr = match_rms(trim_silence(load_mono(rw_wav, SR), -42.0, 0.04), seg_arr)
                save_wav(out_patched, rw_arr, SR)
                continue

            # 按时间顺序拼装：原片未改片段 + 补丁词 + 原片未改片段
            edits.sort(key=lambda x: x[0])
            pieces: list[np.ndarray] = []
            cursor = 0.0
            seg_dur = len(seg_arr) / SR
            for rs, re_t, word_clip in edits:
                rs = max(cursor, rs)
                if rs > cursor + 0.02:
                    pieces.append(seg_arr[int(cursor * SR):int(rs * SR)])
                pieces.append(word_clip)
                cursor = min(seg_dur, max(cursor, re_t))
            if cursor < seg_dur - 0.02:
                pieces.append(seg_arr[int(cursor * SR):])

            patched_arr = trim_silence(crossfade_concat(pieces, 0.020), -42.0, 0.04)
            save_wav(out_patched, patched_arr, SR)
            print(f"    -> 局部补丁完成: 原长 {seg_dur:.2f}s -> 补丁后 {len(patched_arr)/SR:.2f}s", flush=True)

        del tts, wmodel
        gc.collect()
        import torch
        torch.cuda.empty_cache()

    # -------------------------------------------------------------------------
    # Stage 4: 全片 23 句统一运行 Seed-VC 纯音色转换（100% 锁死原片老戏骨语气）
    # -------------------------------------------------------------------------
    print("\n[Stage 4] 运行 Seed-VC 零样本语音转换（全片 23 句纯音色替换）...", flush=True)
    vc_clips: dict[str, np.ndarray] = {}
    for sp in LINE_SPECS:
        lid = sp["id"]
        src_wav = patched_dir / f"{lid}.wav"
        tgt_wav = voice_refs[sp["speaker"]]
        sub_out = vc_dir / lid
        vc_wav = run_seed_vc(seed_vc_dir, src_wav, tgt_wav, sub_out, diffusion_steps=args.diffusion_steps)
        vc_clips[lid] = trim_silence(load_mono(vc_wav, SR), thresh_db=-42.0, pad_sec=0.03)
        print(f"  [Seed-VC OK] {lid:8s} ({sp['speaker']:13s}) -> {len(vc_clips[lid])/SR:5.2f}s ({rms_db(vc_clips[lid]):5.1f}dB)", flush=True)

    # -------------------------------------------------------------------------
    # Stage 5: 精准时间轴拼装（严格 >=0.08s 防重叠保护）+ 铺回原片清宫配乐 + 落盘
    # -------------------------------------------------------------------------
    print("\n[Stage 5] 拼装 4:11 全片防重叠人声轨 + 原片清宫配乐母带...", flush=True)
    total_samples = int(round(args.total_sec * SR))
    vocals_master = np.zeros(total_samples, dtype=np.float32)
    duck_mask = np.zeros(total_samples, dtype=np.float32)
    timeline_meta: list[dict[str, Any]] = []

    prev_end_sec = 0.0
    for idx, sp in enumerate(LINE_SPECS):
        lid = sp["id"]
        t_start = max(float(sp["start"]), prev_end_sec + 0.08)
        next_start = float(LINE_SPECS[idx + 1]["start"]) - 0.08 if idx + 1 < len(LINE_SPECS) else args.total_sec - 0.10
        t_end_max = max(t_start + 0.60, min(float(sp["end"]) + 0.35, next_start))
        avail_dur = t_end_max - t_start

        clip = vc_clips[lid]
        cur_dur = len(clip) / SR
        if cur_dur > avail_dur:
            fit = time_stretch(clip, avail_dur, min_rate=0.92, max_rate=1.22, sr=SR)
        else:
            fit = clip.copy()

        # 统一每句人声响度到 -16dBFS
        cur_db = rms_db(fit)
        gain = min(3.5, 10.0 ** ((-16.0 - cur_db) / 20.0))
        fit = np.clip(fit * gain, -0.95, 0.95).astype(np.float32)

        s_idx = int(round(t_start * SR))
        e_idx = min(total_samples, s_idx + len(fit))
        seg = fit[:e_idx - s_idx].copy()
        fade = min(int(0.015 * SR), len(seg) // 4)
        if fade > 1:
            seg[:fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)
            seg[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)

        vocals_master[s_idx:e_idx] += seg
        duck_mask[s_idx:e_idx] = 1.0
        actual_end = t_start + len(seg) / SR
        prev_end_sec = actual_end
        timeline_meta.append({
            "id": lid,
            "speaker": sp["speaker"],
            "placed_start": round(t_start, 3),
            "placed_end": round(actual_end, 3),
            "orig_dur": round(cur_dur, 3),
            "adapted_text": sp["adapted_text"],
        })
        print(f"  [对轨] {lid:8s} ({sp['speaker']:13s}) [{t_start:6.2f}s -> {actual_end:6.2f}s] (原长 {cur_dur:5.2f}s)", flush=True)

    save_wav(out_drive_dir / "vocals_origtone_411.wav", vocals_master, SR)

    # 混入原片清宫配乐（说话段温和闪避至 0.30x，停顿和静默反应镜托起至 0.72x）
    bgm_aligned = np.zeros(total_samples, dtype=np.float32)
    n_bgm = min(total_samples, len(orig_bgm))
    bgm_aligned[:n_bgm] = orig_bgm[:n_bgm]
    win_n = int(0.18 * SR)
    smooth_duck = np.convolve(duck_mask, np.ones(win_n, dtype=np.float32) / win_n, mode="same")
    bgm_gain = 0.72 * (1.0 - smooth_duck) + 0.30 * smooth_duck
    mix_raw = np.clip(vocals_master * 1.05 + bgm_aligned * bgm_gain, -0.98, 0.98).astype(np.float32)
    mix_raw_path = save_wav(work_dir / "mix_origtone_411_raw.wav", mix_raw, SR)

    master_wav = out_drive_dir / "master_origtone_411.wav"
    run_cmd([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
        "-i", str(mix_raw_path),
        "-af", "loudnorm=I=-15:TP=-1.5:LRA=9",
        "-ac", "2", "-ar", str(SR), "-acodec", "pcm_s16le",
        str(master_wav),
    ])

    (out_drive_dir / "timeline_411.json").write_text(
        json.dumps({"total_sec": args.total_sec, "sample_rate": SR, "lines": timeline_meta}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n[全片 4:11 音频母带完成] {master_wav} ({master_wav.stat().st_size / 1024 / 1024:.2f} MB)", flush=True)
    os.sync()
    time.sleep(3)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
