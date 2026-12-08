#!/usr/bin/env python3
"""Finish a product photo for catalog registration, in one pass:
background removal (rembg) -> trim transparent pixels -> WebP
(lossy quality 90 by default; --lossless for lossless WebP).

Reproduces a manual workflow (remove background, trim to the outline,
compress) as a single script:
- Background removal runs rembg in its own venv (the models are heavy, so
  it stays a subprocess). Default model is isnet-general-use; u2netp is
  lighter but can leave parts of dark backdrop graphics attached to the
  subject, so check the result visually either way.
- Trimming follows the trim-transparent-pixels tool: pixels with alpha
  <= --threshold (default 8) count as transparent, which removes the
  near-zero alpha noise rembg leaves behind before cropping to the
  content bounds.
- WebP output (the output name ends in .webp) is lossy quality 90 by
  default, matching the showcase app's size-priority WebP; pass
  --lossless for lossless WebP.

Usage: finish_image.py INPUT OUTPUT.webp [--model NAME]
       [--threshold N] [--aspect W:H] [--lossless] [--depth]
       [--rembg-python PATH]
With --aspect, the trim box is expanded to that ratio around its center
instead of cropping tight; area outside the source is filled with
transparency (same computation as the showcase app's ComposeAndTrim).
With --depth, depth separation (the app's "keep only the nearest
subject") is applied: the mask is predicted by running isnet directly
(mirroring the app's BgRemover.PredictMask), then cut by Depth Anything
V2 Small depth (Otsu inside the mask as the strong threshold, connected
components at a weaker threshold, fringe kept only within 2px of the
kept core). In --depth mode --model is ignored (isnet is fixed).
The rembg python defaults to rembg-venv/bin/python next to this script;
override with --rembg-python or the REMBG_PY environment variable.
Models are cached under U2NET_HOME (default ~/.rembg).
"""
import os, subprocess, sys

DEPTH_MODEL_DEFAULT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    'depth', 'depth-anything-v2-small.onnx')

# --depth 用の部分処理。rembg-venv の python（numpy/scipy/onnxruntime/PIL）で
# 実行し、深度分離まで済んだ RGBA PNG を書き出す。
DEPTH_CODE = r"""
import sys
import numpy as np
from PIL import Image
from scipy import ndimage
import onnxruntime as ort

SRC, OUT, ISNET_MODEL, DEPTH_MODEL = sys.argv[1:5]
MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)


def predict_mask(img):
    size = 1024
    small = img.resize((size, size), Image.BICUBIC)
    arr = np.asarray(small).astype(np.float32)
    denom = max(float(arr.max()), 1e-6)
    data = (arr / denom - 0.5) / 1.0
    tensor = data.transpose(2, 0, 1)[None, ...].astype(np.float32)
    sess = ort.InferenceSession(ISNET_MODEL, providers=["CPUExecutionProvider"])
    out = sess.run(None, {sess.get_inputs()[0].name: tensor})[0]
    d = out[0, 0].astype(np.float32)
    mn, mx = float(d.min()), float(d.max())
    norm = np.clip((d - mn) / max(mx - mn, 1e-6), 0.0, 1.0)
    mimg = Image.fromarray((norm * 255).astype(np.uint8))
    return np.asarray(mimg.resize(img.size, Image.BICUBIC)).astype(np.uint8)


def predict_depth(rgb_img):
    small = rgb_img.resize((518, 518), Image.BICUBIC)
    arr = np.asarray(small).astype(np.float32) / 255.0
    arr = (arr - MEAN) / STD
    tensor = arr.transpose(2, 0, 1)[None, ...]
    sess = ort.InferenceSession(DEPTH_MODEL, providers=["CPUExecutionProvider"])
    out = sess.run(None, {sess.get_inputs()[0].name: tensor})[0]
    d = out.reshape(out.shape[-2], out.shape[-1]).astype(np.float32)
    mn, mx = float(d.min()), float(d.max())
    d = (d - mn) / max(mx - mn, 1e-6)
    w, h = rgb_img.size
    dimg = Image.fromarray(d, mode="F").resize((w, h), Image.BILINEAR)
    return np.asarray(dimg).astype(np.float32)


def cut_mask_by_depth(mask, depth):
    content = mask > 128
    total = int(content.sum())
    if total == 0:
        return mask
    vals = np.clip((depth[content] * 255).astype(np.int32), 0, 255)
    hist = np.bincount(vals, minlength=256).astype(np.int64)
    sum_all = int((hist * np.arange(256)).sum())
    count0 = 0
    sum0 = 0
    best = -1.0
    otsu = 255
    for b in range(256):
        count0 += int(hist[b])
        sum0 += b * int(hist[b])
        count1 = total - count0
        if count0 == 0 or count1 == 0:
            continue
        mean0 = sum0 / count0
        mean1 = (sum_all - sum0) / count1
        var = count0 * count1 * (mean0 - mean1) ** 2
        if var > best:
            best = var
            otsu = b
    strong_thr = otsu / 255.0
    weak_thr = max(0.0, strong_thr - 0.14)
    print(f"otsu={otsu} strong={strong_thr:.3f} weak={weak_thr:.3f}")
    weak = content & (depth >= weak_thr)
    structure = np.array([[0, 1, 0], [1, 1, 1], [0, 1, 0]])
    labels, n = ndimage.label(weak, structure=structure)
    strong = content & (depth >= strong_thr)
    if not strong.any():
        return mask
    keep_labels = set(np.unique(labels[strong])) - {0}
    if not keep_labels:
        return mask
    keep = np.isin(labels, list(keep_labels))
    out = mask.copy()
    out[content & ~keep] = 0
    print(f"mask kept {int((out > 128).sum())}/{total} px")
    return out


img = Image.open(SRC).convert("RGB")
mask = predict_mask(img)
depth = predict_depth(img)
mask = cut_mask_by_depth(mask, depth)
core = mask > 128
near_core = ndimage.binary_dilation(core, iterations=2)
mask = np.where(core | near_core, mask, 0).astype(np.uint8)
rgba = np.dstack([np.asarray(img), mask])
Image.fromarray(rgba, "RGBA").save(OUT)
print("depth cut ok", img.size)
"""

def parse_args(argv):
    pos, opts = [], {'model': 'isnet-general-use', 'threshold': 8, 'rembg_python': None, 'aspect': None, 'lossless': False, 'depth': False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == '--lossless': opts['lossless'] = True; i += 1
        elif a == '--depth': opts['depth'] = True; i += 1
        elif a == '--model': opts['model'] = argv[i+1]; i += 2
        elif a == '--threshold': opts['threshold'] = int(argv[i+1]); i += 2
        elif a == '--aspect':
            w, h = argv[i+1].split(':'); opts['aspect'] = (int(w), int(h)); i += 2
        elif a == '--rembg-python': opts['rembg_python'] = argv[i+1]; i += 2
        else: pos.append(a); i += 1
    return pos, opts

def main():
    pos, opts = parse_args(sys.argv[1:])
    if len(pos) != 2:
        print(__doc__); return 2
    src, out = pos
    here = os.path.dirname(os.path.abspath(__file__))
    rembg_py = (opts['rembg_python'] or os.environ.get('REMBG_PY')
                or os.path.join(here, 'rembg-venv', 'bin', 'python'))
    if not os.path.isfile(rembg_py):
        print(f'rembg python not found: {rembg_py}'); return 1
    tmp_cut = out + '.cut.png'
    env = dict(os.environ, U2NET_HOME=os.environ.get(
        'U2NET_HOME', os.path.expanduser('~/.rembg')))
    if opts['depth']:
        isnet = os.path.join(env['U2NET_HOME'],
                             'models', 'isnet-general-use',
                             'isnet-general-use.onnx')
        depth_model = os.environ.get('DEPTH_MODEL', DEPTH_MODEL_DEFAULT)
        if not os.path.isfile(depth_model):
            print(f'depth model not found: {depth_model}'); return 1
        r = subprocess.run([rembg_py, '-c', DEPTH_CODE, src, tmp_cut,
                            isnet, depth_model],
                           capture_output=True, text=True, env=env, timeout=1200)
        print(r.stdout[-300:], r.stderr[-300:])
        if r.returncode != 0 or not os.path.exists(tmp_cut):
            print('depth separation failed'); return 1
    else:
        code = (
            "import sys\n"
            "from rembg import new_session, remove\n"
            "from PIL import Image\n"
            "img = Image.open(sys.argv[1]).convert('RGB')\n"
            f"out = remove(img, session=new_session('{opts['model']}'))\n"
            "out.save(sys.argv[2])\n"
            "print('rembg ok', out.size, out.mode)\n"
        )
        r = subprocess.run([rembg_py, '-c', code, src, tmp_cut],
                           capture_output=True, text=True, env=env, timeout=1200)
        print(r.stdout[-200:], r.stderr[-300:])
        if r.returncode != 0 or not os.path.exists(tmp_cut):
            print('background removal failed'); return 1
    from PIL import Image
    im = Image.open(tmp_cut).convert('RGBA')
    os.unlink(tmp_cut)
    th = opts['threshold']
    if th > 0:
        im.putalpha(im.getchannel('A').point(lambda a: 0 if a <= th else a))
    # Bounding box counts only majority-opaque pixels as content: faint
    # residue (alpha up to ~60) left where other objects (logos, badges)
    # were removed would otherwise hold the box open to the image edge.
    bbox = im.getchannel('A').point(lambda a: 255 if a > 128 else 0).getbbox()
    if bbox is None:
        print('image is fully transparent after removal'); return 1
    if opts['aspect'] is None:
        im = im.crop(bbox)
    else:
        import math
        aw, ah = opts['aspect']
        box_w, box_h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        k = max(math.ceil(box_w / aw), math.ceil(box_h / ah))
        tw, th_px = aw * k, ah * k
        nx = int(round(bbox[0] + box_w / 2.0 - tw / 2.0))
        ny = int(round(bbox[1] + box_h / 2.0 - th_px / 2.0))
        canvas = Image.new('RGBA', (tw, th_px), (0, 0, 0, 0))
        # Copy the overlapping region verbatim (a masked paste would blend
        # RGB by alpha and change pixels under transparency).
        sx0, sy0 = max(0, nx), max(0, ny)
        sx1, sy1 = min(im.size[0], nx + tw), min(im.size[1], ny + th_px)
        if sx1 > sx0 and sy1 > sy0:
            canvas.paste(im.crop((sx0, sy0, sx1, sy1)), (sx0 - nx, sy0 - ny))
        im = canvas
        print(f'aspect {aw}:{ah}: box {box_w}x{box_h} -> canvas {tw}x{th_px} at ({nx},{ny})')
    if out.lower().endswith('.webp'):
        kw = {'lossless': True} if opts['lossless'] else {'quality': 90}
    else:
        kw = {}
    im.save(out, **kw)
    print(f'saved: {out} {im.size[0]}x{im.size[1]} {os.path.getsize(out)} bytes')
    return 0

if __name__ == '__main__':
    sys.exit(main())
