#!/usr/bin/env python3
"""
4:11 全片（shot01–shot21 · 0:00–4:11）MiniMax H3 33.1B 未剪枝 Ref2VA 批处理 + 自动去白边 + 原片语气音画合片流水线：
1. 严格遵守 AGENTS.md 红线：全片唯一主力视频模型为 MiniMax H3 (33.1B 未剪枝，>=75GB VRAM 用 BF16，否则用 INT8-ConvRot)。
2. 复用已验收的开场 4 镜 (0:00–17.0s)，按精确硬切镜头边界将 17.60s–251.00s 拆分为 51 个 OOM-Free
   960x544 / 24fps / 17k+5 帧数网格（每段 <=124 帧 = 5.17s，A100 极速、L4 亦 100% 零 OOM）分镜。
3. 每个参考片段自动对底部字幕带做 delogo 柔化并严格禁止生成字幕；双人同框镜头（如 S47 康熙+张廷玉）
   同时绑定 <Picture 1> 特朗普 + <Picture 2> 贝森特，彻底杜绝原片演员正脸残留。
4. 基于 batch_runner.py + manifest.jsonl 100% 幂等断点续传，支持 --prep-only / --assemble-only / --wave-size。
5. 终版合片自动逐段检测白边并满屏裁切至 960x544，精确贴合 build_origtone_audio_411.py 产出的
   「原片老戏骨语气 + Seed-VC 纯音色替换 + 原片清宫配乐」母带，产出最终无字幕成片：
   outputs/final_cut/02_yongzheng_ep12_huang_shot01_21_h3_final.mp4
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


FPS = 24
WIDTH = 1344
HEIGHT = 768


# 角色清宫定妆视觉锚点字典（严格裁切 y=0..460 人物胸口以上 460x460 纯净清宫定妆照，零底部残影、零整帧串机位、零西装领带）
QING_ANCHOR_SPECS: list[tuple[str, str, str, str]] = [
    ("characters/trump/ref_trump_qing460_front.png", "h3_411_22_trump_s33b", "2.10", "crop=460:460:180:0"),
    ("characters/trump/ref_trump_qing460_half.png", "h3_411_01_trump_s07a", "1.40", "crop=460:460:150:0"),
    ("characters/marco_rubio/ref_rubio_qing460_front.png", "h3_411_08_rubio_s10a", "2.10", "crop=460:460:210:0"),
    ("characters/marco_rubio/ref_rubio_qing460_half.png", "h3_411_09_rubio_s10b", "3.00", "crop=460:460:210:0"),
    ("characters/scott_bessent/ref_bessent_qing460_front.png", "h3_411_16_bessent_s19", "3.00", "crop=460:460:260:0"),
    ("characters/scott_bessent/ref_bessent_qing460_half.png", "h3_411_16_bessent_s19", "0.70", "crop=460:460:260:0"),
    ("characters/jd_vance/ref_vance_qing460_front.png", "h3_411_10_vance_s13", "1.20", "crop=460:460:380:0"),
]

CHAR_ASSETS: dict[str, dict[str, str]] = {
    "trump": {
        "img1": "characters/trump/ref_trump_qing460_front.png",
        "img2": "characters/trump/ref_trump_qing460_half.png",
        "desc": (
            "the 78-year-old Caucasian Qing Emperor from <Picture 1> and <Picture 2> (Donald Trump wearing the exact black "
            "and gold embroidered Qing imperial dragon robe, blue imperial inner collar, wooden court beads, and red-tasseled "
            "Qing hat from <Video 1>; unmistakable sharp facial structure, furrowed brow, golden blonde hair peeking neatly "
            "beneath the Qing hat rim, sharp blue eyes, stern authoritative expression, realistic skin pores matching warm palace lighting)"
        ),
        "neg_extra": "beard, mustache, modern business suit, suit jacket, necktie, white shirt collar",
    },
    "trump_relay": {
        "img1": "characters/trump/ref_trump_qing460_front.png",
        "img2": "characters/trump/ref_trump_qing460_half.png",
        "desc": (
            "the 78-year-old Caucasian Qing Emperor from <Picture 1> and <Picture 2> (Donald Trump wearing authentic black "
            "and gold embroidered Qing imperial dragon robe, blue inner collar, dark wooden court beads, and black velvet "
            "red-tasseled Qing imperial hat, standing inside the warm wooden-lattice Qianqing Palace hall with softly blurred "
            "solemn bowing Qing court officials in dark blue court robes standing in background rows; steady cinema medium "
            "close-up shot, warm golden lantern palace lighting, authoritative commanding expression)"
        ),
        "neg_extra": "beard, mustache, modern business suit, suit jacket, necktie, white shirt collar, floating head, giant head, back of head",
    },
    "marco_rubio": {
        "img1": "characters/marco_rubio/ref_rubio_qing460_front.png",
        "img2": "characters/marco_rubio/ref_rubio_qing460_half.png",
        "desc": (
            "the 55-year-old Qing official from <Picture 1> and <Picture 2> (Marco Rubio wearing the exact dark Qing court "
            "robe, blue collar, court beads, and red-tasseled official hat from <Video 1>; completely remove the original "
            "actor's mustache/beard, clean-shaven jaw, expressive forehead lines, sharp intense dark eyes, earnest expression)"
        ),
        "neg_extra": "beard, mustache, modern business suit, necktie",
    },
    "scott_bessent": {
        "img1": "characters/scott_bessent/ref_bessent_qing460_front.png",
        "img2": "characters/scott_bessent/ref_bessent_qing460_half.png",
        "desc": (
            "the 62-year-old Caucasian Qing official from <Picture 1> and <Picture 2> (Scott Bessent wearing the exact dark "
            "embroidered Qing official robe and red-tasseled official hat from <Video 1>; COMPLETELY remove the original "
            "actor's Chinese beard and mustache, clean-shaven distinguished jaw, silver-gray hair peeking neatly beneath the "
            "hat rim, calm intelligent eyes, NO eyeglasses, natural realistic skin texture matching <Video 1>'s lighting)"
        ),
        "neg_extra": "beard, mustache, goatee, eyeglasses, glasses, modern business suit, necktie",
    },
    "jd_vance": {
        "img1": "characters/jd_vance/ref_vance_qing460_front.png",
        "img2": "characters/jd_vance/ref_jd_vance_half.png",
        "desc": (
            "the 42-year-old Caucasian Qing official from <Picture 1> (JD Vance wearing the exact dark Qing official robe, "
            "blue collar, court beads, and Qing hat from <Video 1>; neatly trimmed full dark beard, sharp piercing blue eyes, "
            "tense cautious expression, realistic warm palace lighting)"
        ),
        "neg_extra": "speaking mouth, modern business suit, necktie, eyeglasses",
    },
    "crowd": {
        "img1": "characters/jd_vance/ref_vance_qing460_front.png",
        "img2": "characters/marco_rubio/ref_rubio_qing460_front.png",
        "desc": (
            "Western Caucasian Qing court officials replacing the foreground Chinese actors in <Video 1> — replace the right/front "
            "foreground official's face with <Picture 1> and the left/adjacent foreground official's face with <Picture 2>, "
            "preserving the EXACT Qing Dynasty dark court robes, blue collars, embroidered badges, court beads, and red-tasseled "
            "official hats from <Video 1>, solemn silent listening expressions, NO eyeglasses, warm palace lighting"
        ),
        "neg_extra": "speaking mouth, eyeglasses, glasses, modern business suit, necktie, original Chinese actor face",
    },
    "trump_bessent": {
        "img1": "characters/trump/ref_trump_qing460_front.png",
        "img2": "characters/scott_bessent/ref_bessent_qing460_front.png",
        "desc": (
            "TWO distinct characters seamlessly replaced inside <Video 1>: replace the Qing Emperor's face (in imperial dragon "
            "robe) with Donald Trump from <Picture 1> (78-year-old Caucasian man in Qing hat and dragon robe, furrowed brow, "
            "commanding expression), AND replace the bowing/listening minister's face (in dark official court robe) with "
            "Scott Bessent from <Picture 2> (62-year-old clean-shaven Caucasian man in Qing official hat and robe, NO beard, "
            "NO eyeglasses), matching exact head angles and warm palace lighting"
        ),
        "neg_extra": "heavy beard, mustache, eyeglasses, modern business suit, necktie",
    },
}


# =============================================================================
# 0.00s – 250.97s 全片精确 56 段满血 1344x768 分镜清单（含开场 4 镜，零跨切镜、每段 <=124 帧）
# 元组格式: (task_id, start_sec, keep_dur_sec, h3_frames, role_key, is_speaking, speech_hint)
# =============================================================================
SEGMENTS_411: list[tuple[str, float, float, int, str, bool, str]] = [
    # S01-S06 (0.00-17.60s): 开场 4 镜（全部以 1344x768 满血 BF16 20步 + 定稿原片语气音轨同源重制）
    ("h3_411_00a_trump_open", 0.00, 3.75, 90, "trump", True, "为什么没有黄仁勋的荐章？"),
    ("h3_411_00b_vance_open", 3.90, 1.85, 56, "jd_vance", False, ""),
    ("h3_411_00c_rubio_open1", 6.10, 4.46, 107, "marco_rubio", True, "总统这话奴才不明白，因为废黄仁勋，"),
    ("h3_411_00d_rubio_open2", 10.56, 4.46, 107, "marco_rubio", True, "所以才推荐新CEO，怎么还会有推举黄仁勋的荐章？"),
    # S07 (17.60-33.40s): 康熙走过众阿哥队列并转身质问
    ("h3_411_01_trump_s07a", 17.60, 5.17, 124, "trump", True, "朕现在不是问你"),
    ("h3_411_02_trump_s07b", 22.77, 5.17, 124, "trump_relay", True, "应不应该推举黄仁勋，而是问你"),
    ("h3_411_03_trump_s07c", 27.94, 5.17, 124, "trump", True, "有没有人推举黄仁勋！"),
    # S08 (33.40-42.80s): 佟国维 -> 鲁比奥 排除老黄旧部
    ("h3_411_04_rubio_s08a", 33.40, 4.70, 124, "marco_rubio", True, "有倒是有，不过多数是前CEO一党的人，像科莱特·克雷斯、"),
    ("h3_411_05_rubio_s08b", 38.10, 4.70, 124, "marco_rubio", True, "马拉科夫斯基、杰伊·普里等，他们写的荐章当然不能作数。"),
    # S09 (42.80-48.80s): 康熙 -> 特朗普 追问马斯克 & 听回话
    ("h3_411_06_trump_s09a", 42.80, 3.00, 73, "trump", True, "那么马斯克呢？"),
    ("h3_411_07_trump_s09b", 45.80, 3.00, 73, "trump", False, ""),
    # S10-S12 (48.80-58.60s): 佟国维 -> 鲁比奥 搬出白宫犯上
    ("h3_411_08_rubio_s10a", 48.80, 5.17, 124, "marco_rubio", True, "马斯克十一月十二日在白宫椭圆形办公室狂悖犯上，当时就被总统驳斥了，"),
    ("h3_411_09_rubio_s10b", 53.97, 4.63, 124, "marco_rubio", True, "所以他写的荐章也不能作数。"),
    # S13-S15 (58.60-63.40s): 万斯 / 群臣 / 贝森特 静默反应切镜
    ("h3_411_10_vance_s13", 58.60, 1.80, 56, "jd_vance", False, ""),
    ("h3_411_11_crowd_s14", 60.40, 1.60, 56, "crowd", False, ""),
    ("h3_411_12_bessent_s15", 62.00, 1.40, 56, "scott_bessent", False, ""),
    # S16-S17 (63.40-70.20s): 康熙 -> 特朗普 指点群臣发问
    ("h3_411_13_trump_s16", 63.40, 3.60, 90, "trump", True, "你们、你们……"),
    ("h3_411_14_trump_s17", 67.00, 3.20, 90, "trump", True, "你们中间，有没有人推举黄仁勋的？"),
    # S18-S19 (70.20-79.20s): 张廷玉 -> 贝森特 独自出列保举黄仁勋
    ("h3_411_15_bessent_s18", 70.20, 4.46, 107, "scott_bessent", True, "有，"),
    ("h3_411_16_bessent_s19", 74.66, 4.54, 124, "scott_bessent", True, "臣推举的就是黄仁勋。"),
    # S20 (79.20-82.60s): 群臣震惊反应
    ("h3_411_17_crowd_s20", 79.20, 3.40, 90, "crowd", False, ""),
    # S21-S32 (82.60-98.00s): 康熙 -> 特朗普 接折默读（跳过 82.6-83.4 模糊衣袖）
    ("h3_411_18_trump_read1", 83.40, 4.86, 124, "trump", False, ""),
    ("h3_411_19_trump_read2", 88.26, 4.87, 124, "trump", False, ""),
    ("h3_411_20_trump_read3", 93.13, 4.87, 124, "trump", False, ""),
    # S33 (98.00-147.00s): 乾清宫俯拍全景 康熙 -> 特朗普 踱步长段宣讲 (shot12 + shot13 + shot14)
    ("h3_411_21_trump_s33a", 98.00, 5.17, 124, "trump", False, ""),
    ("h3_411_22_trump_s33b", 103.17, 5.17, 124, "trump", True, "你们有些事啊，可能会觉得很奇怪，"),
    ("h3_411_23_trump_s33c", 108.34, 5.17, 124, "trump_relay", True, "甚至有人会认为朕是出尔反尔。"),
    ("h3_411_24_trump_s33d", 113.51, 5.17, 124, "trump_relay", True, "这里，朕要说明一下："),
    ("h3_411_25_trump_s33e", 118.68, 5.17, 124, "trump", True, "废黜CEO，是英伟达董事会独断专行，"),
    ("h3_411_26_trump_s33f", 123.85, 5.17, 124, "trump", True, "事先没有和你们商量。这有几个原因："),
    ("h3_411_27_trump_s33g", 129.02, 5.17, 124, "trump", True, "一是朕当时驻跸海湖庄园，事起肘腋之间，"),
    ("h3_411_28_trump_s33h", 134.19, 5.17, 124, "trump_relay", True, "许多情形晦暗不明，为美股与AI霸权想、"),
    ("h3_411_29_trump_s33i", 139.36, 5.17, 124, "trump_relay", True, "为美利坚国运想，也不得不先稳大局；"),
    ("h3_411_30_trump_s33j", 144.53, 2.47, 73, "trump", True, "先稳大局；"),
    # S34-S41 (147.00-161.80s): 康熙 -> 特朗普 缓步穿行 (shot15)
    ("h3_411_31_trump_s34a", 147.00, 5.17, 124, "trump", True, "二是当时黄仁勋的荒诞不经，"),
    ("h3_411_32_trump_s34b", 152.17, 5.17, 124, "trump", True, "实在是叫人不可忍，"),
    ("h3_411_33_trump_s34c", 157.34, 4.46, 107, "trump", True, "也不可解。"),
    # S42 (161.80-191.80s): 康熙 -> 特朗普 中景剖白 (shot16)
    ("h3_411_34_trump_s42a", 161.80, 5.17, 124, "trump", True, "但事后看来，他的那些事情，"),
    ("h3_411_35_trump_s42b", 166.97, 5.17, 124, "trump", True, "有些是捕风捉影、纯属子虚，"),
    ("h3_411_36_trump_s42c", 172.14, 5.17, 124, "trump", True, "有的则是著了别人的暗算，"),
    ("h3_411_37_trump_s42d", 177.31, 5.17, 124, "trump", True, "才使得一时失察、进退失据。"),
    ("h3_411_38_trump_s42e", 182.48, 5.17, 124, "trump", True, "贝森特的折子写得好啊："),
    ("h3_411_39_trump_s42f", 187.65, 4.15, 107, "trump", True, "贝森特的折子写得好啊："),
    # S43 (191.80-213.20s): 乾清宫俯拍宣读贝森特奏折 (shot17 + shot18 + shot19a)
    ("h3_411_40_trump_s43a", 191.80, 5.17, 124, "trump_relay", True, "所谓无心为恶，虽恶不罚。况且黄仁勋之过因风波所致，"),
    ("h3_411_41_trump_s43b", 196.97, 5.17, 124, "trump", True, "伏祈总统念昔日知遇之情、施宽容之道，外则增设首席合规官，"),
    ("h3_411_42_trump_s43c", 202.14, 5.17, 124, "trump_relay", True, "内则礼聘归位以圣意感其心，倘能使黄仁勋重振英伟达、"),
    ("h3_411_43_trump_s43d", 207.31, 5.17, 124, "trump", True, "修心向善，则不仅为硅谷之福，亦美利坚与天下股民之福。"),
    # S44-S45 (212.48-217.40s): 康熙 -> 特朗普 收折点名「——贝森特！」
    ("h3_411_44_trump_s44", 212.48, 4.92, 124, "trump", True, "亦美利坚与天下股民之福。——贝森特！"),
    # S46 (217.40-220.60s): 张廷玉出列「臣在！」(双人同框：特朗普 + 贝森特)
    ("h3_411_45_two_s46", 217.40, 3.20, 90, "trump_bessent", True, "臣在！"),
    # S47 (220.60-236.60s): 康熙与张廷玉近景双人同框 (特朗普 + 贝森特, shot20)
    ("h3_411_46_two_s47a", 220.60, 5.17, 124, "trump_bessent", True, "你这个书读得好啊！好就好在，"),
    ("h3_411_47_two_s47b", 225.77, 5.17, 124, "trump_bessent", True, "时刻不忘大局的忠恕之道，与人为善；"),
    ("h3_411_48_two_s47c", 230.94, 5.17, 124, "trump_bessent", True, "好就好在时刻以美利坚AI江山社稷为重，"),
    # S48-S51 (236.11-250.97s): 高潮收官 (特朗普 -> 鲁比奥 -> 群臣 -> 特朗普, shot21)
    ("h3_411_49_trump_s48", 236.11, 3.69, 90, "trump", True, "而不像有些人，"),
    ("h3_411_50_rubio_s49", 239.80, 4.20, 107, "marco_rubio", False, ""),
    ("h3_411_51_crowd_s50", 244.00, 1.80, 56, "crowd", False, ""),
    ("h3_411_52_trump_s51", 245.80, 5.17, 124, "trump", True, "想的不是江山社稷，而是他自己的选票与禄位！"),
]


def detect_vram_gb() -> float:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            text=True,
        ).strip()
        return float(out.splitlines()[0].strip()) / 1024.0
    except Exception:
        return 40.0


def run_cmd(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    print("[CMD]", " ".join(str(c) for c in cmd), flush=True)
    return subprocess.run([str(c) for c in cmd], check=check, text=True)


def build_prompt(role_key: str, is_speaking: bool, speech_hint: str) -> tuple[str, str]:
    c = CHAR_ASSETS[role_key]
    _ = speech_hint  # 严禁将任何中文台词写入视觉或音频 Prompt，彻底消除 H3 偶发烧录中文字幕的诱因
    if role_key == "trump_relay":
        prompt = (
            f"Live-action 35mm historical Chinese palace drama film shot: {c['desc']}. "
            f"Slow subtle camera push-in at eye level as he speaks solemnly with natural facial expressions, slight authoritative "
            f"head gestures, and crisp natural lip-sync speaking in Mandarin Chinese synchronized cleanly to <Audio 1>. "
            f"Pure clean cinema picture with completely clean bottom frame, strictly NO subtitles, NO captions, "
            f"NO Chinese characters, NO English text, NO vertical blur lines, NO modern business suit, NO necktie, "
            f"NO white borders, NO watermarks anywhere on screen. "
            f"Audio: clear Mandarin Chinese dialogue matching <Audio 1> voice timbre and pacing, quiet wooden palace room tone, zero background music."
        )
    elif is_speaking:
        prompt = (
            f"Exact live-action 35mm cinema video edit of <Video 1>: preserve the exact camera framing, camera angle, camera movement, "
            f"warm Qing Dynasty Qianqing Palace interior lighting, wooden lattice background, Qing Dynasty imperial robes, "
            f"embroidered badges, wooden court beads, black velvet red-tasseled Qing official/imperial hat firmly worn on head, and body posture from <Video 1>. "
            f"Replace ONLY the face and head identity with {c['desc']}, keeping the exact Qing Dynasty hat firmly worn on his head at all times (strictly NO bare head or modern uncovered hair). "
            f"Preserve exact head movements and crisp natural lip-sync speaking in Mandarin Chinese synchronized cleanly to <Audio 1>. "
            f"Ultra-sharp photorealistic 35mm film grain, natural skin pores, completely clean bottom frame, strictly NO subtitles, NO captions, "
            f"NO Chinese characters, NO English text, NO vertical blur lines, NO modern business suit, NO necktie, NO white borders, NO watermarks anywhere on screen. "
            f"Audio: clear Mandarin Chinese dialogue matching <Audio 1> voice timbre and pacing, quiet wooden palace room tone, zero background music."
        )
    else:
        prompt = (
            f"Exact live-action 35mm cinema video edit of <Video 1>: preserve the exact camera framing, camera angle, camera movement, "
            f"warm Qing Dynasty Qianqing Palace interior lighting, wooden lattice background, Qing Dynasty official court robes, "
            f"embroidered badges, court beads, black velvet red-tasseled Qing official hat firmly worn on head, and subtle head/eye motion from <Video 1>. "
            f"Replace ONLY the face and head identity with {c['desc']}, keeping the exact Qing Dynasty hat firmly worn on his head at all times (strictly NO bare head or modern uncovered hair). "
            f"Keep mouths closed in solemn silent listening and reaction, no speaking. Ultra-sharp photorealistic 35mm film grain, natural skin pores, completely clean bottom frame, "
            f"strictly NO subtitles, NO captions, NO Chinese characters, NO English text, NO vertical blur lines, NO modern business suit, NO necktie, "
            f"NO white borders, NO watermarks anywhere on screen. Audio: quiet tense wooden palace interior room tone, faint rustle of silk robes, zero dialogue."
        )
    neg = (
        f"subtitles, captions, text, Chinese characters, bottom text, vertical lines, vertical blur bars, watermark, logo, "
        f"white border, pillarbox, frame border, blurry face, distorted eyes, plastic skin, face swap seam, missing hat, bare head, uncovered modern hair, "
        f"modern business suit, suit jacket, necktie, collared dress shirt, modern clothes, {c['neg_extra']}"
    )
    return prompt, neg


def ensure_qing_anchors(project_dir: Path, source_batch: str = "h3_411_full_v1") -> None:
    """从已验收干净的清宫 H3 分镜自动抽帧裁切单人清宫定妆锚点（无西装/无领带/无背景人脸干扰）。"""
    bdir = project_dir / "outputs" / source_batch
    for rel_dst, src_tid, ts, vf in QING_ANCHOR_SPECS:
        dst = project_dir / rel_dst
        if dst.is_file() and dst.stat().st_size > 10_000:
            continue
        cands = sorted(bdir.glob(f"{src_tid}*.mp4"))
        if not cands:
            raise FileNotFoundError(f"无法提取清宫定妆参考图 {rel_dst}：找不到源分镜 {bdir}/{src_tid}*.mp4")
        dst.parent.mkdir(parents=True, exist_ok=True)
        run_cmd([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-ss", ts, "-i", str(cands[-1]), "-frames:v", "1",
            "-vf", vf, str(dst),
        ])
        print(f"[清宫定妆锚点就绪] {rel_dst} <- {cands[-1].name} @{ts}s ({vf})", flush=True)


def prep_clips_and_csv(
    project_dir: Path,
    repo_root: Path,
    force_reprep: bool = False,
    only_tasks: list[str] | None = None,
    audio_source: str = "dubbed",
) -> Path:
    raw_video = project_dir / "videos" / "raw_court_ep12.mp4"
    vocals_411 = project_dir / "outputs" / "audio_411" / "vocals_origtone_411.wav"
    if not raw_video.is_file():
        raise FileNotFoundError(f"找不到原片: {raw_video}")
    if audio_source == "dubbed" and not vocals_411.is_file():
        raise FileNotFoundError(f"请先运行 build_origtone_audio_411.py 生成全片原语气干声: {vocals_411}")

    ensure_qing_anchors(project_dir)

    # 同步最新满血 20 步无 LoRA 工作流 JSON
    wf_dst = project_dir / "workflows"
    wf_dst.mkdir(parents=True, exist_ok=True)
    for wf in (repo_root / "workflows" / "shared").glob("*.json"):
        shutil.copy2(wf, wf_dst / wf.name)

    clips_dir = project_dir / "videos" / "clips_411_768p"
    audio_sub = "clips_411_orig" if audio_source == "original" else "clips_411"
    audio_dir = project_dir / "audio" / audio_sub
    clips_dir.mkdir(parents=True, exist_ok=True)
    audio_dir.mkdir(parents=True, exist_ok=True)

    # 彻底裁除原片底部 20% 字幕带（保留顶部 80% 完整构图后按 16:9 居中裁切并缩放到官方满血 1344x768），零 delogo 模糊残影、零原片字幕像素！
    vf = (
        f"fps={FPS},"
        f"crop=iw:trunc(ih*0.80/2)*2:0:0,"
        f"crop=trunc(ih*16/9/2)*2:ih,"
        f"scale={WIDTH}:{HEIGHT}:flags=lanczos"
    )

    only_set = set(only_tasks) if only_tasks else None
    csv_name = "tasks_h3_411_orig_768p.csv" if audio_source == "original" else "tasks_h3_411_max_768p.csv"
    csv_path = project_dir / csv_name
    rows: list[dict[str, Any]] = []
    for idx, (tid, s_sec, keep_dur, frames, role_key, is_speaking, hint) in enumerate(SEGMENTS_411, start=1):
        clip_dur = max(keep_dur, frames / FPS) + 0.15
        v_rel = f"videos/clips_411_768p/{tid}.mp4"
        v_path = project_dir / v_rel
        need_prep = (only_set is None) or (tid in only_set)
        if need_prep and (force_reprep or not v_path.is_file() or v_path.stat().st_size < 10_000):
            run_cmd([
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
                "-ss", f"{s_sec:.2f}", "-i", str(raw_video), "-t", f"{clip_dur:.2f}",
                "-vf", vf, "-an",
                "-c:v", "libx264", "-crf", "16", "-preset", "fast", "-pix_fmt", "yuv420p",
                str(v_path),
            ])

        a_rel = ""
        workflow = "minimax_h3_ref2va_video_multi_api.json"
        if is_speaking:
            a_rel = f"audio/{audio_sub}/{tid}.wav"
            a_path = project_dir / a_rel
            audio_src_path = raw_video if audio_source == "original" else vocals_411
            if need_prep and (force_reprep or not a_path.is_file() or a_path.stat().st_size < 4000):
                run_cmd([
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
                    "-ss", f"{s_sec:.2f}", "-i", str(audio_src_path), "-t", f"{clip_dur:.2f}",
                    "-vn", "-ar", "32000", "-ac", "1", "-acodec", "pcm_s16le",
                    str(a_path),
                ])
            workflow = (
                "minimax_h3_ref2va_audio_only_api.json"
                if role_key == "trump_relay"
                else "minimax_h3_ref2va_video_audio_api.json"
            )

        prompt, neg = build_prompt(role_key, is_speaking, hint)
        c = CHAR_ASSETS[role_key]
        rows.append({
            "task_id": tid,
            "workflow": workflow,
            "prompt": prompt,
            "negative_prompt": neg,
            "image": c["img1"],
            "image_2": c["img2"],
            "image_3": "",
            "video": "" if role_key == "trump_relay" else v_rel,
            "audio": a_rel,
            "width": WIDTH,
            "height": HEIGHT,
            "frames": frames,
            "fps": FPS,
            "seed": 41100 + idx * 17,
        })

    fieldnames = [
        "task_id", "workflow", "prompt", "negative_prompt",
        "image", "image_2", "image_3", "video", "audio",
        "width", "height", "frames", "fps", "seed",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)
    print(f"[素材就绪] 已生成 {len(rows)} 条 4:11 MiniMax H3 Ref2VA 批处理任务: {csv_path}", flush=True)
    return csv_path


def detect_white_border_crop(mp4_path: Path) -> str | None:
    """若 H3 某镜两侧出现白色/亮色竖边（类似此前 s03b），自动返回满屏 16:9 裁切滤镜。"""
    r = subprocess.run(
        ["ffmpeg", "-i", str(mp4_path), "-vf", "negate,cropdetect=24:2:0", "-t", "2.0", "-f", "null", "-"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    matches = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", r.stderr)
    if not matches:
        return None
    cw, ch, cx, cy = [int(v) for v in matches[-1]]
    # 若有效宽度明显小于 960（两侧存在白边 > 40px），执行保头满屏 16:9 裁切
    if cw < WIDTH - 80 and cw >= 400:
        inner_w = cw - 4
        inner_x = cx + 2
        target_h = int(round(inner_w * HEIGHT / WIDTH))
        target_h = min(ch, target_h - (target_h % 2))
        inner_y = max(0, min(ch - target_h, int(ch * 0.05)))
        print(f"  [自动去白边] {mp4_path.name}: 检测到有效宽 {cw}px (x={cx}) -> crop={inner_w}:{target_h}:{inner_x}:{inner_y}", flush=True)
        return f"crop={inner_w}:{target_h}:{inner_x}:{inner_y},"
    return None


def find_shot_mp4(batch_dir: Path, task_id: str) -> Path:
    cands = sorted(batch_dir.glob(f"{task_id}*.mp4"))
    if not cands:
        raise FileNotFoundError(f"缺失分镜视频: {batch_dir}/{task_id}*.mp4")
    return cands[-1]


def assemble_full_411(project_dir: Path, batch_name: str, work_dir: Path) -> Path:
    batch_dir = project_dir / "outputs" / batch_name
    open_mp4 = project_dir / "outputs" / "final_cut" / "02_yongzheng_ep12_huang_h3_15s_origtone_final.mp4"
    master_wav = project_dir / "outputs" / "audio_411" / "master_origtone_411.wav"
    if not master_wav.is_file():
        raise FileNotFoundError(f"找不到 4:11 音频母带: {master_wav}")
    if not open_mp4.is_file():
        raise FileNotFoundError(f"找不到已验收的开场 15s 原语气终版: {open_mp4}")

    seg_out_dir = work_dir / "clean_segs_411"
    seg_out_dir.mkdir(parents=True, exist_ok=True)
    concat_list: list[Path] = []

    # 1. 后段 17.60–250.97s 全部 52 段 MiniMax H3 Ref2VA 成品逐段去白边、统一 960x544 @ 24fps 精确原速时长
    for tid, _s_sec, keep_dur, _frames, _role, _spk, _hint in SEGMENTS_411:
        src_p = find_shot_mp4(batch_dir, tid)
        out_seg = seg_out_dir / f"{tid}.mp4"
        crop_f = detect_white_border_crop(src_p) or ""
        vf = (
            f"trim=start=0:duration={keep_dur:.3f},setpts=PTS-STARTPTS,"
            f"{crop_f}scale={WIDTH}:{HEIGHT}:flags=lanczos,setsar=1,fps={FPS},format=yuv420p"
        )
        run_cmd([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-i", str(src_p), "-vf", vf, "-an",
            "-c:v", "libx264", "-crf", "16", "-preset", "fast", "-pix_fmt", "yuv420p",
            str(out_seg),
        ])
        concat_list.append(out_seg)

    list_txt = work_dir / "concat_body_411.txt"
    list_txt.write_text("\n".join(f"file '{p.as_posix()}'" for p in concat_list) + "\n", encoding="utf-8")

    body_mp4 = work_dir / "body_17_251.mp4"
    run_cmd([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
        "-f", "concat", "-safe", "0", "-i", str(list_txt),
        "-ss", "17.60", "-i", str(master_wav),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-crf", "17", "-preset", "medium", "-pix_fmt", "yuv420p", "-r", str(FPS),
        "-c:a", "aac", "-ar", "32000", "-ac", "2", "-b:a", "192k",
        "-shortest",
        str(body_mp4),
    ])

    # 2. 将已验收的开场 12.54s 原速成片 + 后段 17.60–250.97s (233.37s) 原速成片无缝音画拼接 + EBU R128 统一响度
    final_dir = project_dir / "outputs" / "final_cut"
    final_dir.mkdir(parents=True, exist_ok=True)
    final_mp4 = final_dir / "02_yongzheng_ep12_huang_shot01_21_h3_final.mp4"
    fc = (
        f"[0:v]fps={FPS},scale={WIDTH}:{HEIGHT}:flags=lanczos,setsar=1,format=yuv420p,setpts=PTS-STARTPTS[v0];"
        f"[0:a]aresample=32000,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS[a0];"
        f"[1:v]fps={FPS},scale={WIDTH}:{HEIGHT}:flags=lanczos,setsar=1,format=yuv420p,setpts=PTS-STARTPTS[v1];"
        f"[1:a]aresample=32000,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS[a1];"
        f"[v0][a0][v1][a1]concat=n=2:v=1:a=1[vcat][acat];"
        f"[acat]loudnorm=I=-15:TP=-1.5:LRA=9[aout]"
    )
    run_cmd([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
        "-i", str(open_mp4),
        "-i", str(body_mp4),
        "-filter_complex", fc,
        "-map", "[vcat]", "-map", "[aout]",
        "-c:v", "libx264", "-crf", "17", "-preset", "medium", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "32000", "-ac", "2", "-b:a", "192k",
        "-movflags", "+faststart",
        str(final_mp4),
    ])

    probe = subprocess.check_output([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration,size:stream=codec_type,codec_name,width,height,sample_rate,channels",
        "-of", "json", str(final_mp4),
    ], text=True)
    print(f"\n[全片 4:11 终版验收落盘] {final_mp4}", flush=True)
    print(probe, flush=True)
    os.sync()
    time.sleep(5)
    return final_mp4


def export_review_clips(
    project_dir: Path,
    batch_name: str,
    task_ids: list[str] | None = None,
    audio_source: str = "dubbed",
) -> list[Path]:
    """将指定或本批已生成的独立分镜配好精确音轨（原片原声或改词母带），导出到 outputs/review_<batch_name>/ 供逐镜审阅（绝不拼接）。"""
    bdir = project_dir / "outputs" / batch_name
    audio_master = (
        project_dir / "videos" / "raw_court_ep12.mp4"
        if audio_source == "original"
        else project_dir / "outputs" / "audio_411" / "master_origtone_411.wav"
    )
    review_dir = project_dir / "outputs" / f"review_{batch_name}"
    review_dir.mkdir(parents=True, exist_ok=True)
    target_set = set(task_ids) if task_ids else None
    exported: list[Path] = []
    for idx, (tid, s_sec, keep_dur, _fr, _role, _spk, _hint) in enumerate(SEGMENTS_411, start=1):
        if target_set is not None and tid not in target_set:
            continue
        cands = sorted(bdir.glob(f"{tid}*.mp4"))
        if not cands:
            continue
        src_p = cands[-1]
        out_p = review_dir / f"{idx:02d}_{tid}.mp4"
        crop_f = detect_white_border_crop(src_p) or ""
        vf = (
            f"trim=start=0:duration={keep_dur:.3f},setpts=PTS-STARTPTS,"
            f"{crop_f}scale={WIDTH}:{HEIGHT}:flags=lanczos,setsar=1,fps={FPS},format=yuv420p"
        )
        run_cmd([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-i", str(src_p),
            "-ss", f"{s_sec:.3f}", "-t", f"{keep_dur:.3f}", "-i", str(audio_master),
            "-vf", vf,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libx264", "-crf", "18", "-preset", "fast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "32000", "-ac", "2", "-b:a", "192k",
            "-shortest", "-movflags", "+faststart", str(out_p),
        ])
        exported.append(out_p)
        print(f"[独立分镜审阅件落盘] {out_p}", flush=True)
    os.sync()
    return exported


def main() -> int:
    parser = argparse.ArgumentParser(description="运行 4:11 全片 MiniMax H3 33.1B 未剪枝 BF16 20步 1344x768 满血 Ref2VA 逐镜批处理与审阅导出")
    parser.add_argument("--repo-root", default="/content/AI-Video")
    parser.add_argument("--project", default="02_yongzheng_ep12_huang")
    parser.add_argument("--batch-name", default="h3_411_max_768p")
    parser.add_argument("--drive-root", default="/content/drive/MyDrive/AI_Video")
    parser.add_argument("--work-dir", default="/content/work_h3_411")
    parser.add_argument("--stage-backend", default="auto")
    parser.add_argument("--range-workers", type=int, default=16)
    parser.add_argument("--only-tasks", default="", help="可选：逗号或空格分隔的任务 ID 子集（支持逐镜确认）")
    parser.add_argument("--audio-source", choices=["dubbed", "original"], default="dubbed", help="音频来源：original=100%保留原片原声台词(纯人脸替换)，dubbed=改词Seed-VC母带")
    parser.add_argument("--prep-only", action="store_true")
    parser.add_argument("--force-reprep", action="store_true")
    parser.add_argument("--assemble-only", action="store_true")
    parser.add_argument("--skip-assemble", action="store_true", default=True)
    parser.add_argument("--allow-auto-assemble", action="store_true", help="显式允许跑完后自动合片（默认关闭，遵守逐镜确认制）")
    parser.add_argument("--force-unet", default="")
    args = parser.parse_args()

    repo_root = Path(args.repo_root)
    project_dir = Path(args.drive_root) / "projects" / args.project
    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    if args.assemble_only:
        assemble_full_411(project_dir, args.batch_name, work_dir)
        return 0

    only_list = [t.strip() for t in args.only_tasks.replace(",", " ").split() if t.strip()]

    csv_path = prep_clips_and_csv(
        project_dir,
        repo_root,
        force_reprep=args.force_reprep,
        only_tasks=only_list or None,
        audio_source=args.audio_source,
    )
    if args.prep_only:
        return 0

    vram_gb = detect_vram_gb()
    print(f"[硬件探测] 当前 GPU 显存: {vram_gb:.1f} GB", flush=True)
    if args.force_unet.strip():
        override_unet = args.force_unet.strip()
        pack_name = "minimax_h3_ref2va_int8_full" if "int8" in override_unet.lower() else "minimax_h3_ref2va_bf16"
    elif vram_gb >= 38.0:
        # 严格遵守 AGENTS.md「质量第一、最高配置优先」红线：A100-40GB / A100-80GB / G4-96GB / H100 均强制满血 61.7GB BF16！
        override_unet = "minimax_h3_ref2va_bf16.safetensors"
        pack_name = "minimax_h3_ref2va_bf16"
    else:
        raise RuntimeError(
            f"当前 GPU 显存仅 {vram_gb:.1f} GB (<38GB)，无法满足 AGENTS.md 最高配置红线（33.1B 无损 BF16 + 20步 + 1344x768）。"
            f"请优先分配 H100 / G4 96GB / A100 80GB / A100 40GB，严禁私自降级！"
        )

    print(f"[满血模型锁定] MiniMax H3 33.1B 未剪枝无损 BF16 (20步无LoRA, 1344x768, ref_image_size=max): pack={pack_name} | unet={override_unet}", flush=True)

    # 1. 部署 ComfyUI 并极速预热 1 套 Ref2VA 无损 BF16 主权重（关闭 Turbo LoRA）
    run_cmd([
        sys.executable, "-u", str(repo_root / "scripts" / "setup_env.py"),
        "--repo-root", str(repo_root),
        "--project", args.project,
        "--mode", "copy_to_local",
        "--stage-backend", args.stage_backend,
        "--range-workers", str(args.range_workers),
        "--packs", pack_name,
    ])

    # 2. 启动无头 ComfyUI（强制 --bf16-vae --cache-none，确保 A100-40GB/80GB/G4-96GB 稳跑 61.7GB BF16）
    launch_info = json.loads(Path("/content/ComfyUI/launch_info.json").read_text(encoding="utf-8"))
    comfy_dir = launch_info["comfyui_dir"]
    comfy_args = [a for a in shlex.split(launch_info["comfyui_args"]) if a != "--normalvram"]
    for flag in ("--bf16-vae", "--cache-none"):
        if flag not in comfy_args:
            comfy_args.append(flag)

    log_file = project_dir / "logs" / f"comfyui_{args.batch_name}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_fp = log_file.open("a", encoding="utf-8")
    server_proc = subprocess.Popen(
        [sys.executable, "main.py", *comfy_args],
        cwd=comfy_dir,
        stdout=log_fp,
        stderr=subprocess.STDOUT,
    )
    runner_rc = 1
    try:
        runner_cmd = [
            sys.executable, "-u", str(repo_root / "scripts" / "batch_runner.py"),
            "--tasks-csv", str(csv_path),
            "--workflows-dir", str(project_dir / "workflows"),
            "--shared-workflows-dir", str(Path(args.drive_root) / "shared" / "workflows"),
            "--output-dir", str(project_dir / "outputs"),
            "--project-dir", str(project_dir),
            "--batch-name", args.batch_name,
            "--override-unet", override_unet,
            "--timeout", "3600",
        ]
        if only_list:
            runner_cmd.extend(["--only-tasks", *only_list])
        res = subprocess.run(runner_cmd, check=False)
        runner_rc = res.returncode
    finally:
        server_proc.terminate()
        try:
            server_proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server_proc.kill()
        log_fp.close()

    if runner_rc != 0:
        raise RuntimeError(f"MiniMax H3 批处理存在未完成任务 (exit={runner_rc})，已完成部分已落盘 manifest.jsonl，可直接断点续跑！")

    # 每完成一批/单镜，立即自动导出带对应精确音轨的独立审阅切片（绝不自动拼接）
    export_review_clips(project_dir, args.batch_name, only_list or None, audio_source=args.audio_source)

    if args.allow_auto_assemble and not only_list:
        assemble_full_411(project_dir, args.batch_name, work_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
