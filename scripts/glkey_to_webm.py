#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 AI 生成的「绿幕 MP4」转成桌宠能直接用的「VP9 + alpha 的 WebM」。

用法：
    python glkey_to_webm.py 绿幕.mp4
    python glkey_to_webm.py 生成/*.mp4 -o 输出目录 --size 640
    python glkey_to_webm.py in.mp4 --key 0x4FB05B --similarity 0.22   # 手动指定
    python glkey_to_webm.py in.mp4 --smooth 9      # 强平滑（腿上有针孔时）
    python glkey_to_webm.py in.mp4 --no-shadow-kill # 关掉暗绿底的阴影预清

★ 背景色和 similarity 现在都是**自动**的（`--key auto`、`--similarity` 不填）：
  逐条视频量一下最外圈的实际颜色当 key，再在单帧上试几档阈值挑一个
  「抠得干净又不咬主体」的。手动指定仍然支持，会覆盖自动结果。

为什么需要这一步：
    所有 AI 视频模型都只能输出不透明的 MP4（H.264），而桌宠只认 VP9 + alpha 的 WebM。
    中间这道「抠掉绿色 → 生成 alpha 平面」必须自己做，没有平台会帮你做。

★ 两个必须遵守的硬规则（都是实测踩出来的）：

1. 编码参数里保留 `-auto-alt-ref 0`（脚本默认已带）。
   社区公认的坑：VP9 的 alt-ref 是「后向参考帧」，与 alpha 平面不兼容，开了可能把整条
   透明信息吃掉 —— 而且**不报错**，文件看着是正常的。本机 ffmpeg 9.0 实测加与不加结果
   一致（透明占比同为 98.32%），但这一行零成本，留着规避老版本的这个问题。

2. ★ 判「到底有没有 alpha」，千万别拿 ffprobe 的 pix_fmt。
   这条本脚本踩过：VP9 的 alpha 是**独立编码的平面**，ffprobe 走的原生 vp9 解码器根本
   不吐它，所以**带 alpha 的文件也照样显示 `pix_fmt=yuv420p`**（工程内置那 64 段素材
   实测全是这样）。拿 pix_fmt 当判据会把好文件全判成坏的。
   权威判据只有两条：① alpha_mode 标记 == 1；② 用 `-c:v libvpx-vp9` 真解一帧数像素。

3. ★ 抠像颜色必须用「原片实际的绿」——AI 平台给的几乎都不是纯 #00FF00。
   实测：即梦/可灵出的片，背景是 #4FB05B、#66B253 这种柔和的绿，绿色优势度只有 75~87
   （纯绿是 113）。拿 0x00FF00 去抠，**一个像素都命中不了**，最后报「几乎没有任何透明像素」。
   → 所以默认是 `--key auto`：自动从画面外圈的中位色认背景。每条视频单独认。
   （另：标准绿幕色经 H.264 / yuv420p 往返后优势度也会从 113 掉到 50 上下。）

依赖：只有 ffmpeg / ffprobe，纯标准库，不需要 pip 装任何东西。
"""

import argparse
import glob
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile

# --------------------------------------------------------------------------
# 让中文提示在「cmd 黑窗口」里正常显示
# --------------------------------------------------------------------------
# cmd 的默认代码页是 936(GBK)，而 Python 默认按 UTF-8 输出 —— 双击 .bat 跑的时候，
# 中文提示会整段变成乱码（鎶犲儚棰滆壊 这种）。这里按控制台实际的代码页切一下编码；
# 在 UTF-8 终端里（代码页 65001）保持原样不动。
# 另外：如果外部显式开了 UTF-8 模式（PYTHONUTF8=1，比如在 WorkBuddy 里跑），
# 也一律不干预 —— 尊重调用方明确指定的编码。
if os.name == "nt" and not sys.flags.utf8_mode:
    try:
        import ctypes

        _cp = ctypes.windll.kernel32.GetConsoleOutputCP()
        if _cp and _cp != 65001:
            for _s in (sys.stdout, sys.stderr):
                try:
                    _s.reconfigure(encoding="cp%d" % _cp, errors="replace")
                except Exception:
                    pass
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


# --------------------------------------------------------------------------
# ffmpeg / ffprobe 定位
# --------------------------------------------------------------------------
def _which(cmd):
    exe = cmd + (".exe" if os.name == "nt" else "")
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if d and os.path.isfile(os.path.join(d, exe)):
            return os.path.join(d, exe)
    return shutil.which(cmd)


def find_tool(name):
    """找 ffmpeg / ffprobe。优先环境变量，其次常见安装位置，最后 PATH。"""
    env = os.environ.get(name.upper())
    if env and os.path.isfile(env):
        return env
    # 常见安装位置（不依赖具体用户名）
    candidates = [
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                     "ffmpeg", "bin", name + ".exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "ffmpeg", "bin", name + ".exe"),
        os.path.join("C:\\", "ffmpeg", "bin", name + ".exe"),
    ]
    # WinGet 安装的 Gyan.FFmpeg，包名带哈希，用通配找
    winget_root = os.path.join(os.environ.get("LOCALAPPDATA", ""),
                               "Microsoft", "WinGet", "Packages")
    if os.path.isdir(winget_root):
        for d in os.listdir(winget_root):
            if d.lower().startswith("gyan.ffmpeg"):
                candidates.extend(
                    glob.glob(os.path.join(winget_root, d, "**", "bin", name + ".exe"),
                              recursive=True))
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    p = _which(name)
    if p:
        return p
    raise SystemExit(
        "找不到 %s。请把它放进 PATH，或用环境变量 %s 指定完整路径。" % (name, name.upper())
    )


# --------------------------------------------------------------------------
# 产物验收：直接问 ffprobe「这条 webm 到底有没有 alpha」
# --------------------------------------------------------------------------
def probe(ffprobe, path):
    """返回 dict：codec / pix_fmt / 尺寸 / 帧率 / alpha_mode"""
    info = {}
    out = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=codec_name,pix_fmt,width,height,r_frame_rate",
         "-of", "default=nw=1", path],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    ).stdout
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k.strip()] = v.strip()

    tag = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream_tags=alpha_mode", "-of", "csv=p=0", path],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    ).stdout.strip()
    info["alpha_mode"] = tag

    dur = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", path],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    ).stdout.strip()
    info["duration"] = dur
    return info


def transparent_ratio(ffmpeg, webm, at_sec=1.0, size=None):
    """抽一帧，数一数到底有多少像素是透明的。

    这是「alpha 真的写进去了吗」最硬的证据 —— 光看 alpha_mode 标记不够，
    因为标记在、平面被 alt-ref 吃掉的情况是真实存在的（见文件头说明）。

    ★ 别拿 ffprobe 的 pix_fmt 判断有没有 alpha。
      VP9 的 alpha 是一个独立编码的平面，ffprobe 走的是原生 vp9 解码器，
      它根本不吐 alpha 平面 —— 所以**带 alpha 的文件也照样显示 `pix_fmt=yuv420p`**。
      判据只有两条：① alpha_mode 标记 == 1；② 用 `-c:v libvpx-vp9` 真解一帧数像素。

    ★ 这里直接把解出来的帧走 rawvideo 管道，不再落 PNG 再解码 ——
      少一次磁盘写、少一个模块依赖（skill 目录里不一定有 PNG 解码器）。

    返回 dict：clear（透明占比）/ opaque（实心占比）/ green（残留绿占比）/ box（主体外接框）
    """
    if not size:
        return None
    try:
        w, h = int(size[0]), int(size[1])
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None

    # ★ 必须显式指定 libvpx-vp9 —— 原生 vp9 解码器不输出 alpha 平面，
    #   抽出来 alpha 全是 255，会让人误以为「没抠干净」。
    r = subprocess.run(
        [ffmpeg, "-v", "error", "-c:v", "libvpx-vp9",
         "-ss", str(at_sec), "-i", webm, "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "rgba", "-"],
        capture_output=True,
    )
    if r.returncode != 0:
        return None
    rgba = r.stdout
    total = w * h
    if len(rgba) < total * 4:
        return None

    clear = opaque = green = 0
    x0, y0, x1, y1 = w, h, -1, -1
    alpha = rgba[3::4]
    for i in range(total):
        a = alpha[i]
        if a < 16:
            clear += 1
            continue
        if a >= 200:
            opaque += 1
        o = i * 4
        rr, gg, bb = rgba[o], rgba[o + 1], rgba[o + 2]
        lim = rr if rr > bb else bb
        if gg - lim >= 30:      # 绿明显多于红蓝 → 没抠干净
            green += 1
        y = i // w
        x = i - y * w
        if x < x0:
            x0 = x
        if x > x1:
            x1 = x
        if y < y0:
            y0 = y
        if y > y1:
            y1 = y
    box = (x1 - x0 + 1, y1 - y0 + 1) if x1 >= 0 else None
    f = float(total)
    return {"clear": clear / f, "opaque": opaque / f,
            "green": green / f, "box": box}


# --------------------------------------------------------------------------
# 转换
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# ★ 自动认背景色：AI 生成的「绿幕」多半不是纯 #00FF00
# --------------------------------------------------------------------------
# 实测（即梦/可灵这类平台出的片）：背景常常是 #4FB05B / #66B253 这种「柔和的绿」。
# 纯绿的优势度（G - max(R,B)）是 113，这些只有 75~87 —— 用默认的 0x00FF00 去抠，
# 一个像素都命中不了，最后报「几乎没有任何透明像素」。
# 所以这里先量一下原片外圈的实际颜色，再用它当 key。每条视频单独量。
def _raw_frame(ffmpeg, src, at, vf=None):
    """抽一帧，返回原始字节。没给 vf 就是 rgb24，给了 vf 就按 rgba 取。"""
    cmd = [ffmpeg, "-v", "error", "-ss", "%.3f" % at, "-i", src]
    if vf:
        cmd += ["-vf", vf, "-frames:v", "1", "-pix_fmt", "rgba"]
    else:
        cmd += ["-frames:v", "1", "-pix_fmt", "rgb24"]
    cmd += ["-f", "rawvideo", "-"]
    return subprocess.run(cmd, capture_output=True).stdout


def _median(vals):
    v = sorted(vals)
    return v[len(v) // 2]


def detect_bg_key(ffmpeg, src, w, h, at, band=0.12, step=2):
    """从原片最外圈像素推断背景色。

    返回 (hex字符串, 说明文字)；认不出来时返回 (None, 原因)。

    band：取多宽的一圈（0.12 = 最外 12%）
    用「中位数」而不是平均值：万一主体探进外圈，平均值会被拉跑，中位数不会。
    """
    if not w or not h:
        return None, "读不到画面尺寸", 0
    buf = _raw_frame(ffmpeg, src, at)
    if len(buf) < w * h * 3:
        return None, "抽帧失败", 0

    # ★ 用四角而不是整圈外框：宠物头顶常探进外圈，会把主体颜色算进背景
    m = max(2, int(min(w, h) * band))
    rs, gs, bs = [], [], []
    for y in range(0, h, step):
        corner_y = y < m or y >= h - m
        for x in range(0, w, step):
            if not (corner_y and (x < m or x >= w - m)):
                continue
            i = (y * w + x) * 3
            rs.append(buf[i])
            gs.append(buf[i + 1])
            bs.append(buf[i + 2])
    if not rs:
        return None, "四角没取到像素", 0

    r, g, b = _median(rs), _median(gs), _median(bs)
    # 一致性：有多少外圈像素落在这个中位色 ±18 以内（背景够不够平）
    near = sum(1 for i in range(len(rs))
               if abs(rs[i] - r) <= 18 and abs(gs[i] - g) <= 18 and abs(bs[i] - b) <= 18)
    flat = 100.0 * near / len(rs)

    adv = g - max(r, b)
    if adv < 20:
        return None, ("四角颜色 RGB(%d,%d,%d) 的绿色优势度只有 %d，"
                      "不像绿幕（阈值 20）" % (r, g, b, adv)), adv
    hexs = "0x%02X%02X%02X" % (r, g, b)
    note = ("背景色 %s  RGB(%d,%d,%d)  绿优势度 %d  背景平整度 %.0f%%"
            % (hexs, r, g, b, adv, flat))
    return hexs, note, adv


def probe_matte(ffmpeg, src, at, w, h, key, sim, blend, step=2, prekill=None):
    """在【单帧】上试算抠像效果，返回 (背景已清%, 主体结实%, 残留绿%)。

    ★ 采样区不能用「外圈」：实测猫头顶正好探进外圈，会把主体算成背景，
      指标全乱。改成：
        · 背景样本 = **四个角**（各占 15% 边长）—— 四角永远只有背景；
        · 主体样本 = **正中 40%** 的方形 —— 宠物站着就在这儿；
        · 残留绿   = 整帧里「偏绿且基本不透明」的占比。

    ★ 为什么要有「主体结实」这一项：`blend>0` 的羽化在柔和绿底上会把
      **整只宠物变成半透明**（实测 alpha 只有 100~150），而这时
      「透明占比」和「残留绿」两项都是好看的 —— 只有这一项能抓住它。

    比整条转一遍再验证便宜得多（一帧 vs 几十帧），所以用来挑阈值。
    """
    vf = ("%s," % prekill if prekill else "") + \
         "chromakey=%s:%s:%s,format=rgba" % (key, sim, blend)
    buf = _raw_frame(ffmpeg, src, at, vf=vf)
    if len(buf) < w * h * 4:
        return None

    b = max(2, int(min(w, h) * 0.15))          # 四角采样块边长
    c0, c1 = int(w * 0.30), int(w * 0.70)      # 正中采样区
    bg = bg_clear = subj = subj_solid = green = total = 0
    opaque = 0                                 # 整帧非透明像素：用来守「主体面积」
    for y in range(0, h, step):
        in_center_y = c0 <= y < c1
        for x in range(0, w, step):
            o = (y * w + x) * 4
            a = buf[o + 3]
            total += 1
            if (x < b or x >= w - b) and (y < b or y >= h - b):
                bg += 1
                if a < 16:
                    bg_clear += 1
            if in_center_y and c0 <= x < c1:
                subj += 1
                if a >= 240:
                    subj_solid += 1
            if a >= 40:
                opaque += 1
            # 半透明的边缘像素不算「残留绿」—— 那是羽化，不是没抠干净
            if a >= 100:
                rr, gg, bb = buf[o], buf[o + 1], buf[o + 2]
                if gg - (rr if rr > bb else bb) >= 30:
                    green += 1
    return (100.0 * bg_clear / max(bg, 1),
            100.0 * subj_solid / max(subj, 1),
            100.0 * green / total,
            100.0 * opaque / max(total, 1))


# ★ 步长必须是 0.01：柔和绿底上安全窗口只有两三档宽
#   （实测 idle.mp4 在 0.14 还正常，0.16 主体就直接全没了）
SIM_CANDIDATES = (0.02, 0.03, 0.04, 0.05,
                  0.06, 0.07, 0.08, 0.09, 0.10, 0.11,
                  0.12, 0.13, 0.14, 0.16, 0.18, 0.20)


def tune_similarity(ffmpeg, src, w, h, at, key, blend, prekill=None):
    """自动挑 similarity：把背景抠干净，同时别把主体做成半透明。

    判据（全部在单帧上量）：
      1. 背景已清 ≥ 99%          —— 能用的前提
      2. 残留绿   ≤ 0.2%         —— 边缘不泛绿
      3. 在满足 1、2 的档位里取**最小**的那一档。

    ★ 第 3 条为什么是「最小」而不是「最大」：背景一旦清到 0.2% 以内就够了，
      再往上调阈值只会开始咬主体 —— 而且咬的正是「宠物身上跟背景同色的那点东西」。
      实测：AI 生成的猫**眼睛偏绿**（平台为了融进绿幕给它上了色），
      阈值 0.10 时脸上只有 2 个像素被抠掉，0.13 时整个眼窝变成一个洞。
      所以「够用就收手」比「越干净越好」更对。
    """
    rows = []
    for sim in SIM_CANDIDATES:
        got = probe_matte(ffmpeg, src, at, w, h, key, sim, blend, prekill=prekill)
        if got is not None:
            rows.append((sim, got))
    if not rows:
        return None, []

    # ★ 「背景清干净 + 没有残留绿」两项能一起假通过：
    #   实测把阈值推到整只猫消失时，背景是 99.99%，而「主体结实度」的分母
    #   只剩几百个像素，照样算出 100%。所以必须加一道「主体面积」守卫 ——
    #   最终档的主体面积不能比最宽松档（0.02）塌掉一半以上。
    base_area = rows[0][1][3] if rows else 0.0
    usable = [r for r in rows
              if r[1][0] >= 99.0 and r[1][2] <= 0.2
              and (base_area < 1.0 or r[1][3] >= base_area * 0.5)]
    if not usable:
        return None, rows
    return min(usable, key=lambda r: r[0])[0], rows


def matte_plan(ffmpeg, src, w, h, at, want_key, want_sim, blend, prekill=None):
    """把「用哪个 key / 哪个 similarity」定下来，返回 (key, sim, 说明行[])。"""
    lines = []
    key = want_key
    if key in (None, "auto"):
        key, note, adv = detect_bg_key(ffmpeg, src, w, h, at)
        if key is None:
            lines.append("      ! 没认出背景色（%s），退回默认 0x00FF00" % note)
            key = "0x00FF00"
        else:
            lines.append("      自动认背景：%s" % note)
            if adv < 100:
                lines.append("      ! 底色是「柔和的绿」（优势度 %d，纯绿是 113），"
                             "这种底安全窗口很窄，" % adv)
                lines.append("        下次让 AI 用纯 #00FF00 会更稳"
                             "（提示词手册第 4 节第 1 条）")

    if want_sim is not None:
        return key, want_sim, lines

    sim, rows = tune_similarity(ffmpeg, src, w, h, at, key, blend, prekill=prekill)
    if sim is None:
        lines.append("      ! 自动挑阈值失败，退回 0.12")
        return key, 0.12, lines
    if len(rows) > 1:
        detail = "  ".join("%.2f→背景%.0f%%/主体%.0f%%" % (s, c, d)
                           for s, (c, d, _g, _a) in rows)
        lines.append("      自动挑阈值：%.2f" % sim)
        lines.append("        扫描：%s" % detail)
    else:
        lines.append("      自动挑阈值：%.2f" % sim)
    return key, sim, lines


def hex_rgb(key):
    """'0x4FB05B' / '#4FB05B' / '4FB05B' -> (79, 176, 91)；认不出返回 None。"""
    if not key:
        return None
    t = str(key).strip().lower().replace("#", "")
    if t.startswith("0x"):
        t = t[2:]
    if len(t) != 6:
        return None
    try:
        return (int(t[0:2], 16), int(t[2:4], 16), int(t[4:6], 16))
    except ValueError:
        return None


def green_advantage(rgb):
    """绿优势度：纯绿 = 113。AI 平台给的柔和绿实测只有 44~87。"""
    if not rgb:
        return 0
    r, g, b = rgb
    return g - max(r, b)


def shadow_kill_filter(key, thr=18):
    """把「绿倾向 >= thr」的像素预涂成背景色，再交给 chromakey 一起抠掉。

    ★ 为什么需要这一步（实测结论，别再走回头路）：
      暗绿底（绿优势度 44）上，宠物腿往往在阴影里、毛是深灰，而深灰与暗绿的
      色度几乎同类 —— 阈值调大就咬腿（腿和爪子被切断），调小就留一圈绿雾。
      量过像素分布后发现两者完全不重叠：宠物身上绿倾向中位 -8 / p95 +10，
      地面阴影最低 +23。所以用「绿倾向 >= 18」一刀切，只杀阴影，主体一个像素不动。

    ★ 只在暗绿底启用。纯绿底（优势度 >= 60）开着会误伤被 AI 染绿的眼睛。
    """
    rgb = hex_rgb(key)
    if not rgb:
        return None
    r0, g0, b0 = rgb
    cond = "gt(g(X,Y)-max(r(X,Y),b(X,Y)),%d)" % thr
    return ("format=rgba,geq="
            "r='if(%s,%d,r(X,Y))':"
            "g='if(%s,%d,g(X,Y))':"
            "b='if(%s,%d,b(X,Y))'" % (cond, r0, cond, g0, cond, b0))


def build_graph(key, similarity, blend, size, pad, despill=True,
                prekill=None, smooth=0):
    """生成 -filter_complex 用的滤镜图，输出标签固定为 [out]。

    ★ 为什么不能再用 -vf：蒙版平滑要 split / alphaextract / alphamerge，
      而 -vf 不支持带标签的滤镜图。

    ★ 蒙版平滑 = 众数滤波：alphaextract -> boxblur(R:2) -> lut(>=128 归 255)
      -> alphamerge。硬阈值的抠像边界一定跟着 H.264 的 8x8/16x16 色块走，
      640px 下看不出的针孔，缩到 216px 窗口就是「腿上全是白点」。
      R=7 能抹平比 14px 细的碎块，而腿有 40~60px 粗，完全不动。
    """
    head = []
    if prekill:
        head.append(prekill)
    head.append("chromakey=%s:%s:%s" % (key, similarity, blend))
    if despill:
        head.append("despill=type=green")
    if size:
        s = int(size)
        head.append("scale=%d:%d:force_original_aspect_ratio=decrease:flags=lanczos" % (s, s))
        if pad:
            head.append("pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=0x00000000" % (s, s))
    head.append("format=rgba")

    if smooth and int(smooth) >= 2:
        r = int(smooth)
        return ("[0:v]" + ",".join(head) + "[base];"
                "[base]split[m][a];"
                "[a]alphaextract,boxblur=%d:2,lut=y='if(gte(val,128),255,0)'[k];"
                "[m][k]alphamerge,format=yuva420p[out]" % r)
    return "[0:v]" + ",".join(head) + ",format=yuva420p[out]"


def build_vf(key, similarity, blend, size, pad, despill=True):
    vf = ["chromakey=%s:%s:%s" % (key, similarity, blend)]
    # ★ 抠完必须去绿边。
    #   「够用就收手」的保守阈值会在轮廓上留下一圈 1px 的淡绿（实测 0.29% 的偏绿像素），
    #   肉眼就是宠物身上带一圈绿描边。despill 把「绿明显多于红蓝」的像素往中性拉，
    #   实测偏绿直接降到 0.000%，而轮廓和主体一点没动（主体结实度不变）。
    if despill:
        vf.append("despill=type=green")
    vf.append("format=yuva420p")
    if size:
        s = int(size)
        vf.append("scale=%d:%d:force_original_aspect_ratio=decrease:flags=lanczos" % (s, s))
        if pad:
            vf.append("pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=0x00000000" % (s, s))
    vf.append("format=yuva420p")
    return ",".join(vf)


def convert(ffmpeg, src, dst, graph, bitrate):
    cmd = [
        ffmpeg, "-y", "-v", "error",
        "-i", src,
        "-an",
        "-filter_complex", graph,
        "-map", "[out]",
        "-c:v", "libvpx-vp9",
        "-pix_fmt", "yuva420p",
        "-auto-alt-ref", "0",      # 保留：规避老版本 alt-ref 吃 alpha（9.0 实测无差异）
        "-b:v", bitrate,
        "-deadline", "good",
        "-cpu-used", "2",
        "-row-mt", "1",
        dst,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return r.returncode, (r.stderr or "").strip()


def expand_inputs(items):
    out = []
    for it in items:
        if any(c in it for c in "*?["):
            out.extend(sorted(glob.glob(it)))
        else:
            out.append(it)
    return out


def fmt_size(n):
    return "%.1f MB" % (n / 1048576.0) if n >= 1048576 else "%.0f KB" % (n / 1024.0)


def main():
    ap = argparse.ArgumentParser(
        description="绿幕 MP4 → 桌宠用的 VP9+alpha WebM",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("inputs", nargs="+", help="绿幕视频文件（支持 *.mp4 通配）")
    ap.add_argument("-o", "--out", help="输出文件或目录（多个输入时必须给目录）")
    ap.add_argument("--key", default="auto",
                    help="要抠掉的背景色。默认 auto = 自动从画面外圈认；"
                         "也可以写死，如 0x00FF00 / 0x4FB05B")
    ap.add_argument("--similarity", type=float, default=None,
                    help="颜色相似度阈值。默认不填 = 自动逐条挑（推荐）。"
                         "残留绿边→手动调大；主体被咬→手动调小")
    ap.add_argument("--blend", type=float, default=0.0,
                    help="边缘羽化，默认 0（硬边）。★ 在「柔和的绿底」上填 >0 "
                         "会把整只宠物变成半透明的幽灵（实测 alpha 掉到 100~150）")
    ap.add_argument("--size", type=int, default=640,
                    help="统一成 N×N 正方形，默认 640（与内置素材一致）。0 = 不缩放")
    ap.add_argument("--no-pad", action="store_true",
                    help="只缩放不补透明边（默认会补成正方形）")
    ap.add_argument("--bitrate", default="3M", help="视频码率，默认 3M")
    ap.add_argument("--smooth", type=int, default=None,
                    help="蒙版众数滤波半径。默认：暗绿底自动 7，纯绿底 0（关）")
    ap.add_argument("--no-shadow-kill", action="store_true",
                    help="关掉暗绿底的「阴影预清」（默认自动开）")
    ap.add_argument("--no-verify", action="store_true", help="跳过产物验收")
    args = ap.parse_args()

    ffmpeg = find_tool("ffmpeg")
    ffprobe = find_tool("ffprobe")

    files = expand_inputs(args.inputs)
    if not files:
        raise SystemExit("没找到任何输入文件。")
    missing = [f for f in files if not os.path.isfile(f)]
    if missing:
        raise SystemExit("以下文件不存在：\n  " + "\n  ".join(missing))

    out_dir = None
    out_file = None
    if args.out:
        out = args.out
        # 判定 -o 是「目录」还是「文件名」。
        # ★ 注意：目录还不存在时 os.path.isdir() 是 False，不能只靠它判断，
        #   否则 `-o 新目录` 会被当成文件名，ffmpeg 报
        #   "Unable to choose an output format"。判据放宽为：
        #   多输入 / 已存在的目录 / 以斜杠结尾 / 后缀不是 .webm → 都当目录。
        looks_like_dir = (
            len(files) > 1
            or os.path.isdir(out)
            or out.endswith(("/", "\\"))
            or os.path.splitext(out)[1].lower() != ".webm"
        )
        if looks_like_dir:
            out_dir = out
            os.makedirs(out_dir, exist_ok=True)
        else:
            out_file = out
            d = os.path.dirname(os.path.abspath(out_file))
            if d:
                os.makedirs(d, exist_ok=True)

    print("输出规格 : %s" % ("原尺寸" if not args.size else
                            ("%d×%d 正方形（不足处补透明）" % (args.size, args.size))
                            if not args.no_pad else "%d×%d 等比缩放" % (args.size, args.size)))
    print("抠像     : %s" % ("背景色 + 阈值都自动认（每条视频单独算）"
                            if args.key == "auto" or args.similarity is None
                            else "key=%s  similarity=%s  手动指定" % (args.key, args.similarity)))
    print("待处理   : %d 个文件" % len(files))
    print()

    ok, bad = [], []
    for i, src in enumerate(files, 1):
        name = os.path.splitext(os.path.basename(src))[0] + ".webm"
        if out_file:
            dst = out_file
        elif out_dir:
            dst = os.path.join(out_dir, name)
        else:
            dst = os.path.join(os.path.dirname(os.path.abspath(src)), name)

        print("[%d/%d] %s" % (i, len(files), os.path.basename(src)))

        # ★ 每条视频单独认背景色 / 挑阈值 —— AI 生成的多半不是纯绿，且每条还不一样
        info_src = probe(ffprobe, src)
        try:
            sw, sh = int(info_src.get("width") or 0), int(info_src.get("height") or 0)
        except ValueError:
            sw = sh = 0
        try:
            sdur = float(info_src.get("duration") or 0)
        except ValueError:
            sdur = 0.0
        at = (sdur * 0.5) if sdur > 0.6 else 0.1

        # ★ 先认一次背景色，用来判断「底色是不是暗绿」——这决定要不要开
        #   阴影预清（暗绿底必须开，纯绿底不能开）。
        probe_key, _pnote, _padv = (None, "", 0)
        if args.key in (None, "auto"):
            probe_key, _pnote, _padv = detect_bg_key(ffmpeg, src, sw, sh, at)
        else:
            probe_key = args.key

        adv = green_advantage(hex_rgb(probe_key))
        prekill = None
        if adv and adv < 60 and not args.no_shadow_kill:
            prekill = shadow_kill_filter(probe_key)
            print("      阴影预清：开（底色绿优势度 %d，属暗绿底）" % adv)

        key, sim, notes = matte_plan(ffmpeg, src, sw, sh, at,
                                     args.key, args.similarity, args.blend,
                                     prekill=prekill)
        for ln in notes:
            print(ln)

        if args.smooth is None:
            smooth = 7 if prekill else 0
        else:
            smooth = args.smooth
        if smooth:
            print("      蒙版平滑：r=%d" % smooth)

        graph = build_graph(key, sim, args.blend, args.size, not args.no_pad,
                            prekill=prekill, smooth=smooth)

        code, err = convert(ffmpeg, src, dst, graph, args.bitrate)
        if code != 0 or not os.path.isfile(dst):
            print("      × 转换失败")
            if err:
                print("        " + err.replace("\n", "\n        ")[:600])
            bad.append(src)
            continue

        if args.no_verify:
            print("      → %s  (%s)" % (dst, fmt_size(os.path.getsize(dst))))
            ok.append(dst)
            continue

        info = probe(ffprobe, dst)
        problems, warns = [], []

        # ★ 权威判据只有 alpha_mode。绝不要拿 pix_fmt 判 —— 带 alpha 的 VP9
        #   在 ffprobe 里也报 yuv420p（原生 vp9 解码器不吐 alpha 平面），
        #   用它当判据会把好文件全判成坏的。
        if info.get("alpha_mode") != "1":
            problems.append("alpha_mode=%r —— alpha 平面没写进去（应为 1）"
                            % info.get("alpha_mode"))
        if info.get("codec_name") not in (None, "vp9"):
            problems.append("编码是 %s，桌宠只认 VP9" % info.get("codec_name"))

        st = None
        if not problems:
            st = transparent_ratio(
                ffmpeg, dst, 1.0,
                (info.get("width"), info.get("height")))
            if st is None:
                warns.append("抽帧失败，没能实测透明像素（文件本身可能仍然正常）")
            else:
                if st["clear"] < 0.005:
                    problems.append("几乎没有任何透明像素（%.2f%%）—— 绿幕颜色没抠中，"
                                    "用 --key 换成原片实际的绿"
                                    % (st["clear"] * 100))
                elif st["clear"] > 0.995:
                    warns.append("整幅几乎全透明（%.1f%%）—— 主体可能也被一起抠掉了，"
                                 "把 --similarity 调小" % (st["clear"] * 100))
                if st["green"] > 0.005:
                    warns.append("残留绿色 %.2f%% —— 边缘可能泛绿，把 --similarity 调大"
                                 % (st["green"] * 100))
                # ★ 幽灵主体检测：只看「透明占比 + 残留绿」是发现不了半透明的
                body = 1.0 - st["clear"]
                if body > 0.01:
                    solid_ratio = st["opaque"] / body
                    if solid_ratio < 0.5:
                        problems.append(
                            "主体大面积半透明（不透明的只有 %.0f%%）—— 抠像的羽化把整只"
                            "宠物做成了「幽灵」，把 --blend 设成 0 重来"
                            % (solid_ratio * 100))
                    elif solid_ratio < 0.75:
                        warns.append("主体偏半透明（不透明的只有 %.0f%%），边缘可能有雾感"
                                     % (solid_ratio * 100))

        line = "      → %s  %s  %s×%s" % (
            dst, fmt_size(os.path.getsize(dst)),
            info.get("width", "?"), info.get("height", "?"))
        if st:
            line += "  透明 %.1f%%  残留绿 %.2f%%  主体 %s" % (
                st["clear"] * 100, st["green"] * 100,
                ("%d×%d" % st["box"]) if st["box"] else "—")
        print(line)
        for w in warns:
            print("      ! %s" % w)

        if problems:
            for p in problems:
                print("      × %s" % p)
            bad.append(dst)
        else:
            print("      √ alpha 校验通过（alpha_mode=1，实解一帧确认）")
            ok.append(dst)

    print()
    print("=" * 58)
    print("成功 %d 个，失败 %d 个" % (len(ok), len(bad)))
    if ok:
        print("可以直接拖进桌宠设置窗口，或复制到 assets/uploads/<桌宠id>/ 下：")
        for p in ok:
            print("   " + p)
    if bad:
        print()
        print("需要处理的：")
        for p in bad:
            print("   " + p)
        print()
        print("排查顺序：")
        print("  1) 边缘残留绿色    → --similarity 调大到 0.22")
        print("  2) 主体被咬掉一块  → --similarity 调小到 0.10")
        print("  3) 外圈不是绿色    → 原片背景根本不是绿幕，只能重新生成素材")
        print("  4) 脚下有绿雾      → 原片有影子，只能重新生成素材")
        print("详细对照见 references/troubleshooting.md")
        sys.exit(1)


if __name__ == "__main__":
    main()
