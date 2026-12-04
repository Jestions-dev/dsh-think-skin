"""Build a `.tskin.zip` pack from a folder of raw assets.

This is the distribution-side counterpart to `import-pack.py` (which writes
straight into the local store). It produces the exact archive shape the host's
`POST /think-skin/import` already understands, so a pack can be handed around
as one file — no plugin release, no built-in bundle, no server.

Archive layout (same as the export route in index.js):

    pack.json               manifest, format "dsh-think-skin/pack", version 3
    images/i001.gif         every image, renumbered
    music/m001.mp3          optional per-pack music, renumbered

Images are recompiled to a 128px box with `compile_gif`, which **keeps every
frame and its own delay**. Forcing a fixed frame rate is what once made the fox
spin at double speed and dropped two thirds of the fish's frames.

Usage:
    python tools/build-pack-zip.py --spec assets/packs/小跳蛙.json \
        --dir assets/小跳蛙 --out dist/小跳蛙.tskin.zip
"""

import argparse
import io
import json
import os
import sys
import zipfile

try:
    from PIL import Image, ImageFilter, ImageSequence
except ImportError:
    sys.exit("需要 Pillow：pip install pillow")

try:
    from scipy import ndimage
    HAVE_SCIPY = True
except ImportError:
    # 没有 scipy 也能跑，只是不去掉背景里孤立的小噪点
    HAVE_SCIPY = False

BOX = (128, 128)
IMAGE_EXT = {".gif", ".png", ".webp", ".apng", ".jpg", ".jpeg"}
AUDIO_EXT = {".mp3", ".m4a", ".mp4", ".ogg", ".wav", ".flac", ".aac"}


def subject_alpha(rgba, tol=24, soft=46):
    """Subject mask plus a soft alpha ramp, from one frame.

    Connectivity matters: several of these frogs are cream-coloured, so a flat
    "close to white" test would eat their bellies. Only regions reachable from
    the frame edge through background-like pixels count as background.

    Returns `(keep, ramp)`. `keep` is a binary mask of the largest subject blob
    (it also drops the stray dot-grid specks). `ramp` is a 0..1 edge that fades
    out with colour distance instead of cutting hard — a binary edge looks
    chewed once a light subject sits on a light background.
    """
    import numpy as np

    a = np.asarray(rgba).astype(np.int16)
    rgb = a[:, :, :3]
    h, w = rgb.shape[:2]
    corners = np.stack([rgb[0, 0], rgb[0, w - 1], rgb[h - 1, 0], rgb[h - 1, w - 1]])
    bg = np.median(corners, axis=0)
    dist = np.abs(rgb - bg).max(axis=2)
    bglike = dist <= tol

    seed = np.zeros((h, w), dtype=bool)
    seed[0, :] |= bglike[0, :]
    seed[-1, :] |= bglike[-1, :]
    seed[:, 0] |= bglike[:, 0]
    seed[:, -1] |= bglike[:, -1]
    while True:
        grow = seed.copy()
        grow[1:, :] |= seed[:-1, :]
        grow[:-1, :] |= seed[1:, :]
        grow[:, 1:] |= seed[:, :-1]
        grow[:, :-1] |= seed[:, 1:]
        grow &= bglike
        if np.array_equal(grow, seed):
            break
        seed = grow

    fg = ~seed
    # 只留最大的连通块：淡黄底上那层细点阵会活下来，缩到 128 就成了方块噪点
    if HAVE_SCIPY and fg.any():
        labels, count = ndimage.label(fg)
        if count > 1:
            sizes = ndimage.sum(fg, labels, range(1, count + 1))
            fg = labels == (int(np.argmax(sizes)) + 1)

    ramp = np.clip((dist.astype(np.float32) - tol) / max(1.0, float(soft - tol)), 0.0, 1.0)
    return fg, ramp


def apply_alpha(rgba, keep, ramp=None):
    """Cut with the binary mask, then feather the edge by under a pixel.

    Not a soft ramp: a distance-graded alpha makes pale subjects (skin, white
    trim) semi-transparent, which reads as washed out on a dark theme. The
    binary mask keeps interior colours at full strength.
    """
    import numpy as np

    a = np.asarray(rgba).copy()
    a[:, :, 3] = np.where(keep, a[:, :, 3], 0)
    out = Image.fromarray(a, "RGBA")
    out.putalpha(out.getchannel("A").filter(ImageFilter.GaussianBlur(0.55)))
    return out


def compile_gif(src, box=BOX, cutout=False, drop=(), tol=24):
    """Resize every frame to fit `box`, preserving the frame count and delays.

    Framing is the source author's choice — the whole frame is scaled, never
    cropped. These are loops; re-cropping them to the subject would change the
    motion the author drew.

    With `cutout`, the background is removed.

    `drop` lists frame indices to throw away. Some sources carry stray frames
    (a screenshot fragment, a flash frame) that were never part of the motion.
    """
    import numpy as np

    im = Image.open(src)
    raw = []
    durations = []
    for index, frame in enumerate(ImageSequence.Iterator(im)):
        if index in drop:
            continue
        durations.append(frame.info.get("duration", 100) or 100)
        raw.append(frame.convert("RGBA"))
    if not raw:
        sys.exit("所有帧都被丢了：" + src)

    masks = None
    if cutout:
        masks = [subject_alpha(f, tol=tol)[0] for f in raw]

    frames = []
    for index, rgba in enumerate(raw):
        w, h = rgba.size
        scale = min(box[0] / w, box[1] / h)
        size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
        scaled = rgba.resize(size, Image.LANCZOS)
        if cutout:
            keep = np.asarray(Image.fromarray(masks[index].astype(np.uint8) * 255, "L")
                              .resize(size, Image.LANCZOS)) >= 110
            scaled = apply_alpha(scaled, keep)
        canvas = Image.new("RGBA", box, (0, 0, 0, 0))
        canvas.paste(scaled, ((box[0] - size[0]) // 2, (box[1] - size[1]) // 2), scaled)
        frames.append(canvas)

    buf = io.BytesIO()
    # optimize=False 是有意的：PIL 的"优化"会把帧压成只存变化区域的增量帧，
    # 配上 disposal=2，浏览器每帧先把整块清成背景色，未被覆盖的部分就露白 —— 看上去像炸帧。
    # 写完整帧体积大一点，但每帧自洽。
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                   duration=durations, loop=0, disposal=2, optimize=False)
    return buf.getvalue(), len(frames), sum(durations)


def read_bytes(path, box, cutout=False, drop=(), tol=24):
    """GIFs get recompiled; anything else rides through untouched."""
    ext = os.path.splitext(path)[1].lower()
    if ext != ".gif":
        with open(path, "rb") as fh:
            return fh.read(), 1, 0
    return compile_gif(path, box, cutout, drop, tol)


def add_entry(zf, name, data, deflate=None):
    """JSON deflates; images and audio are already compressed, so store them."""
    if deflate is None:
        deflate = name.endswith(".json")
    info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED if deflate else zipfile.ZIP_STORED
    zf.writestr(info, data)


def build(spec, source_dir, out_path, box):
    pack_id = spec["id"]
    slug = spec.get("slug") or pack_id
    default_cutout = bool(spec.get("cutout", False))
    default_tol = int(spec.get("cutoutTol", 24))
    images = []
    music_entries = []
    zf = zipfile.ZipFile(out_path, "w")

    cover_source = spec.get("cover")

    for index, item in enumerate(spec["images"], 1):
        src = os.path.join(source_dir, item["source"])
        if not os.path.exists(src):
            sys.exit("缺图：" + src)
        data, frames, total = read_bytes(
            src, box,
            cutout=item.get("cutout", default_cutout),
            drop=set(item.get("dropFrames") or ()),
            tol=int(item.get("cutoutTol", default_tol)),
        )
        ext = ".gif" if os.path.splitext(src)[1].lower() == ".gif" else os.path.splitext(src)[1].lower()
        name = "images/i%03d%s" % (index, ext)
        add_entry(zf, name, data)
        images.append({
            "id": "f%03d" % index,
            "name": item.get("name") or os.path.splitext(item["source"])[0],
            "texts": item.get("texts") or [],
            "useFallback": item.get("useFallback", True),
            "useFallbackMusic": item.get("useFallbackMusic", True),
            "music": [],
            "file": name,
            "sourceFile": item["source"],
        })
        print("  %-18s %3d 帧  %5.1fs  %4d KB  -> %s" % (
            images[-1]["name"][:18], frames, total / 1000, len(data) // 1024, name))

    # 套级音乐：挂在 pack.fallbackMusic 上，每次思考随机放
    pack_music = []
    track = spec.get("music")
    if isinstance(track, dict) and track.get("file"):
        src = os.path.join(source_dir, track["file"])
        if os.path.exists(src):
            with open(src, "rb") as fh:
                data = fh.read()
            # 后缀可以覆盖：源文件叫 .mp4 但宿主只认 MUSIC_MIME 里那几种，
            # 纯音频的 mp4 本质就是 m4a，改名即可，不必转码。
            ext = (track.get("ext") or os.path.splitext(src)[1]).lower()
            if ext not in AUDIO_EXT:
                sys.exit("不认识的音频后缀：" + ext)
            name = "music/m%03d%s" % (len(music_entries) + 1, ext)
            add_entry(zf, name, data)
            music_entries.append({"file": name, "name": track.get("name") or os.path.splitext(track["file"])[0],
                                  "size": len(data)})
            print("  %-18s  音频  %8.2f MB  -> %s" % (
                (track.get("name") or track["file"])[:18], len(data) / 1024 / 1024, name))
        else:
            print("  跳过音频（没找到）：" + src)
    pack_music.extend(music_entries)

    cover_file = None
    if cover_source is not None:
        hit = next((i for i in images if i["sourceFile"] == cover_source), None)
        cover_file = None if hit is None else hit["file"]
    if cover_file is None:
        cover_file = images[0]["file"] if images else None

    manifest = {
        "format": "dsh-think-skin/pack",
        "version": 3,
        "exportedAt": spec.get("exportedAt") or "2026-01-01T00:00:00.000Z",
        "pack": {
            "id": pack_id,
            "name": spec.get("name") or pack_id,
            "appearance": spec.get("appearance") or {},
            "fallbackTexts": spec.get("fallbackTexts") or [],
            "fallbackMusic": pack_music,
            "spinner": spec.get("spinner"),
            "cover": cover_file,
            "images": images,
        },
        "settings": spec.get("settings") or {"musicEnabled": True, "musicVolume": 0.35},
    }
    add_entry(zf, "pack.json", json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8"))
    zf.close()

    print("\n%s" % out_path)
    print("  %d 张图 · %d 段音频 · %.2f MB" % (
        len(images), len(pack_music), os.path.getsize(out_path) / 1024 / 1024))
    return out_path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--spec", required=True, help="套组说明 JSON")
    parser.add_argument("--dir", required=True, help="素材目录")
    parser.add_argument("--out", help="输出 zip（默认 dist/<slug>.tskin.zip）")
    parser.add_argument("--size", type=int, default=128, help="图片盒子边长，默认 128")
    args = parser.parse_args()

    with io.open(args.spec, encoding="utf-8") as fh:
        spec = json.load(fh)
    out = args.out or os.path.join("dist", (spec.get("slug") or spec["id"]) + ".tskin.zip")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    build(spec, args.dir, out, (args.size, args.size))


if __name__ == "__main__":
    main()
