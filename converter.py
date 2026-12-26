"""High-speed file conversion engine shared by the Windows desk and tests."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from collections import deque
from functools import lru_cache
from pathlib import Path
from heif import save_still

IMAGES = "JPG PNG WEBP HEIC AVIF TIFF BMP GIF ICO JXL JP2 TGA PSD PDF PPM QOI".split()
VIDEOS = "MP4 MOV MKV WEBM AVI M4V MPG WMV GIF".split()
AUDIOS = "MP3 WAV FLAC M4A OGG OPUS AIFF WMA".split()

IMAGE_INPUTS = set(IMAGES + "JPEG JPE HEIF HIF TIF J2K JFIF DIB DDS EXR HDR PPM PGM PBM QOI PCX".split())
VIDEO_INPUTS = set(VIDEOS + "MPEG MTS M2TS TS FLV VOB 3GP 3G2 OGV ASF M2V".split())
AUDIO_INPUTS = set(AUDIOS + "AAC AIF MKA ALAC AMR AC3 DTS CAF M4B OPUS".split())
ALL_INPUTS = IMAGE_INPUTS | VIDEO_INPUTS | AUDIO_INPUTS

LOSSY = {"JPG", "WEBP", "HEIC", "AVIF", "JXL", "JP2"}
PRESETS = ("Turbo", "Balanced", "High quality", "Smaller file")
RESIZES = {
    "Original": None,
    "4K (3840)": 3840,
    "1080p (1920)": 1920,
    "1280px": 1280,
    "720px": 720,
    "50%": "50%",
}
ROTATIONS = {
    "None": None,
    "90° CW": 90,
    "180°": 180,
    "90° CCW": 270,
    "Flip H": "flip_h",
}

PIL_READ = {"JPG", "JPEG", "JPE", "JFIF", "PNG", "WEBP", "BMP", "DIB", "TIFF", "TIF",
            "GIF", "ICO", "TGA", "PPM", "PGM", "PBM", "PCX"}
PIL_WRITE = {"JPG", "PNG", "WEBP", "TIFF", "BMP", "GIF", "ICO", "TGA", "PDF", "PPM"}
HEIF_EXTS = {"HEIC", "HEIF", "HIF"}

FF_INPUT = ["-nostdin", "-hide_banner", "-protocol_whitelist", "file,pipe"]

_HW_LOCK = threading.Lock()
_HW_CACHE: dict[str, str] | None = None
_PIL_STATE: tuple[bool, object, object] | None = None


class Cancelled(Exception):
    pass


def extension(path):
    return path.suffix[1:].upper()


def _load_pillow():
    global _PIL_STATE
    if _PIL_STATE is None:
        try:
            from PIL import Image, ImageOps
            _PIL_STATE = (True, Image, ImageOps)
        except Exception:
            _PIL_STATE = (False, None, None)
    return _PIL_STATE


def has_pillow():
    return _load_pillow()[0]


@lru_cache(maxsize=8)
def tool(name):
    found = shutil.which(name + ".exe")
    if found:
        return found
    programs = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    if name == "magick":
        candidates = sorted(programs.glob("ImageMagick-*/magick.exe"), reverse=True)
    else:
        winget = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet"
        candidates = [winget / "Links" / (name + ".exe")]
        candidates.extend(winget.glob("Packages/Gyan.FFmpeg_*/ffmpeg*/bin/" + name + ".exe"))
        candidates.extend(winget.glob("Packages/yt-dlp.FFmpeg_*/ffmpeg*/bin/" + name + ".exe"))
    for path in candidates:
        if path.is_file():
            return str(path)
    package = "ImageMagick" if name == "magick" else "FFmpeg"
    raise RuntimeError(f"Install {package} using Set up.cmd, then reopen actual converter.")


def recommended_workers(count, mode="image"):
    cpus = max(1, os.cpu_count() or 4)
    if count <= 1:
        return 1
    if mode == "image":
        return min(cpus, count)
    if mode == "audio":
        return min(max(2, cpus // 2), count)
    return min(2, count)


def detect_hw_encoders():
    """Probe real dedicated GPU encoders with tiny 2-frame encodes; cached per session."""
    global _HW_CACHE
    with _HW_LOCK:
        if _HW_CACHE is not None:
            return dict(_HW_CACHE)
        found = {}
        try:
            ff = tool("ffmpeg")
        except Exception:
            _HW_CACHE = found
            return dict(found)
        candidates = (
            ("h264", "h264_nvenc", ["-preset", "p1", "-cq", "24"]),
            ("h264", "h264_amf", ["-quality", "speed", "-qp_i", "24", "-qp_p", "24"]),
            ("h264", "h264_qsv", ["-global_quality", "24", "-preset", "veryfast"]),
        )
        for family, enc, opts in candidates:
            if family in found:
                continue
            try:
                proc = subprocess.run(
                    [ff, "-nostdin", "-hide_banner", "-loglevel", "error",
                     "-f", "lavfi", "-i", "color=c=black:s=128x128:r=25:d=0.08",
                     "-frames:v", "2", "-pix_fmt", "nv12", "-c:v", enc, *opts, "-f", "null", "-"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=3.5, creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if proc.returncode == 0:
                    found[family] = enc
            except Exception:
                continue
        _HW_CACHE = found
        return dict(found)


def hw_summary():
    cpus = os.cpu_count() or 4
    parts = [f"{cpus} CORES"]
    if has_pillow():
        parts.append("NATIVE C")
    hw = detect_hw_encoders()
    if hw.get("h264"):
        parts.append(hw["h264"].split("_")[1].upper() + " GPU")
    return " · ".join(parts)


def run(name, args, cancel, progress=None, stdin_bytes=None):
    if cancel.is_set():
        raise Cancelled()
    stdin_mode = subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL
    with subprocess.Popen(
        [tool(name), *args],
        stdin=stdin_mode,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as proc:
        tail = deque(maxlen=18)
        done = threading.Event()

        def watch_cancel():
            while not done.is_set():
                if cancel.wait(0.04):
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    return

        def feed_stdin():
            try:
                if proc.stdin:
                    proc.stdin.write(stdin_bytes)
                    proc.stdin.close()
            except OSError:
                pass

        def read_stderr():
            duration = 0.0
            last = -1
            assert proc.stderr is not None
            for raw_line in proc.stderr:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if progress and "Duration:" in line:
                    match = re.search(r"Duration: (\d+):(\d+):([\d.]+)", line)
                    if match:
                        h, m, s = map(float, match.groups())
                        duration = 3600 * h + 60 * m + s
                if progress and duration and line.startswith("out_time_us="):
                    value = line.partition("=")[2]
                    if value.lstrip("-").isdigit():
                        percent = min(99, max(0, int(int(value) / (duration * 10000))))
                        if percent != last:
                            progress(percent)
                            last = percent
                if not re.match(r"^[\w.]+=", line):
                    tail.append(line)

        watcher = threading.Thread(target=watch_cancel, daemon=True)
        reader = threading.Thread(target=read_stderr, daemon=True)
        writer = threading.Thread(target=feed_stdin, daemon=True) if stdin_bytes is not None else None
        watcher.start()
        reader.start()
        if writer:
            writer.start()
        try:
            proc.wait()
        finally:
            done.set()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            watcher.join(timeout=0.5)
            if writer:
                writer.join(timeout=1.0)
            reader.join()
            if proc.stderr:
                proc.stderr.close()
        if cancel.is_set():
            raise Cancelled()
        if proc.returncode:
            raise RuntimeError("\n".join(tail) or f"{name} exited with code {proc.returncode}.")


def _resolve_resize(resize):
    return RESIZES.get(resize, resize) if isinstance(resize, str) else resize


def _resolve_rotate(rotate):
    return ROTATIONS.get(rotate, rotate) if isinstance(rotate, str) else rotate


def _preset_quality(preset):
    return {"Turbo": 82, "High quality": 95, "Smaller file": 72}.get(preset, 85)


def _apply_pillow_transforms(im, resize, rotate, Image):
    rot = _resolve_rotate(rotate)
    if rot == 90:
        im = im.transpose(Image.Transpose.ROTATE_270)
    elif rot == 180:
        im = im.transpose(Image.Transpose.ROTATE_180)
    elif rot == 270:
        im = im.transpose(Image.Transpose.ROTATE_90)
    elif rot == "flip_h":
        im = im.transpose(Image.Transpose.FLIP_LEFT_RIGHT)

    dim = _resolve_resize(resize)
    if dim == "50%":
        w, h = max(1, im.width // 2), max(1, im.height // 2)
        im = im.resize((w, h), Image.Resampling.LANCZOS)
    elif isinstance(dim, int) and dim > 0 and max(im.width, im.height) > dim:
        scale = dim / max(im.width, im.height)
        im = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))), Image.Resampling.LANCZOS)
    return im


def _flatten_rgb(im, Image):
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    return im.convert("RGB") if im.mode != "RGB" else im


def _photo_pillow(source, output, preset, resize, rotate, strip_meta, cancel):
    ok, Image, ImageOps = _load_pillow()
    if not ok:
        return False
    fmt = extension(output)
    if fmt not in PIL_WRITE:
        return False
    if cancel.is_set():
        raise Cancelled()
    quality = _preset_quality(preset)
    with Image.open(source) as raw:
        try:
            raw.seek(0)
        except EOFError:
            pass
        im = ImageOps.exif_transpose(raw)
        icc = None if strip_meta else im.info.get("icc_profile")
        im = _apply_pillow_transforms(im, resize, rotate, Image)
        if cancel.is_set():
            raise Cancelled()

        save_kw = {}
        if fmt == "JPG":
            im = _flatten_rgb(im, Image)
            subsampling = 0 if preset == "High quality" else 2
            save_kw = {"format": "JPEG", "quality": quality, "subsampling": subsampling}
            if preset == "Smaller file":
                save_kw["optimize"] = True
            if icc:
                save_kw["icc_profile"] = icc
        elif fmt == "PNG":
            if im.mode not in ("RGB", "RGBA", "L", "LA", "P"):
                im = im.convert("RGBA")
            lvl = {"Turbo": 1, "Balanced": 3, "High quality": 3, "Smaller file": 6}.get(preset, 3)
            save_kw = {"format": "PNG", "compress_level": lvl}
            if icc:
                save_kw["icc_profile"] = icc
        elif fmt == "WEBP":
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
            method = {"Turbo": 0, "Balanced": 1, "High quality": 2, "Smaller file": 4}.get(preset, 1)
            save_kw = {"format": "WEBP", "quality": quality, "method": method}
            if icc:
                save_kw["icc_profile"] = icc
        elif fmt == "ICO":
            rgba = im.convert("RGBA")
            rgba.thumbnail((256, 256), Image.Resampling.LANCZOS)
            canvas = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
            canvas.paste(rgba, ((256 - rgba.width) // 2, (256 - rgba.height) // 2))
            im = canvas
            save_kw = {"format": "ICO", "sizes": [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]}
        elif fmt in {"BMP", "PPM"}:
            im = _flatten_rgb(im, Image)
            save_kw = {"format": fmt}
        elif fmt == "PDF":
            im = _flatten_rgb(im, Image)
            save_kw = {"format": "PDF", "resolution": 150.0}
        elif fmt == "TIFF":
            if im.mode not in ("RGB", "RGBA", "L"):
                im = im.convert("RGB")
            save_kw = {"format": "TIFF", "compression": "tiff_deflate" if preset == "Smaller file" else "raw"}
            if icc:
                save_kw["icc_profile"] = icc
        elif fmt == "GIF":
            im = im.convert("RGBA" if "A" in im.getbands() else "RGB").convert("P", palette=Image.Palette.ADAPTIVE)
            save_kw = {"format": "GIF"}
        elif fmt == "TGA":
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
            save_kw = {"format": "TGA"}
        else:
            return False

        im.save(output, **save_kw)
    return True


def _decode_heic_fast(source, work, cancel):
    """Decode HEIC via FFmpeg native demuxer (~3x faster than Magick); falls back to Magick."""
    bmp = work / "heic-decoded.bmp"
    has_clap = False
    try:
        with source.open("rb") as fh:
            has_clap = b"clap" in fh.read(65536)
    except OSError:
        pass
    if not has_clap:
        try:
            run("ffmpeg", [*FF_INPUT, "-loglevel", "error", "-y", "-i", str(source),
                           "-map", "0:V:0", "-frames:v", "1", "-update", "1", str(bmp)], cancel)
            if bmp.is_file() and bmp.stat().st_size > 0:
                return bmp
        except Cancelled:
            raise
        except Exception:
            pass
    run("magick", ["-limit", "thread", "1", str(source) + "[0]", "-auto-orient", "-depth", "8", str(bmp)], cancel)
    return bmp


def photo_magick(source, output, preset, resize, rotate, strip_meta, cancel):
    fmt = extension(output)
    quality = _preset_quality(preset)
    args = ["-limit", "thread", "1", str(source) + "[0]", "-auto-orient"]
    rot = _resolve_rotate(rotate)
    if rot == 90:
        args += ["-rotate", "90"]
    elif rot == 180:
        args += ["-rotate", "180"]
    elif rot == 270:
        args += ["-rotate", "-90"]
    elif rot == "flip_h":
        args += ["-flop"]

    dim = _resolve_resize(resize)
    if dim == "50%":
        args += ["-resize", "50%"]
    elif isinstance(dim, int) and dim > 0:
        args += ["-resize", f"{dim}x{dim}>"]

    if strip_meta:
        args += ["-strip"]
    if fmt in {"JPG", "BMP", "JP2", "PPM", "PDF"}:
        args += ["-colorspace", "sRGB", "-background", "white", "-alpha", "remove", "-alpha", "off"]
    if fmt == "ICO":
        args += ["-thumbnail", "256x256>", "-background", "none", "-gravity", "center",
                 "-extent", "256x256", "-define", "icon:auto-resize=256,128,64,48,32,16"]
    if fmt == "PNG":
        lvl = {"Turbo": "1", "Balanced": "3", "High quality": "3", "Smaller file": "6"}.get(preset, "3")
        args += ["-define", f"png:compression-level={lvl}"]
    if fmt in LOSSY:
        args += ["-quality", str(quality)]
    run("magick", [*args, str(output)], cancel)


def photo(source, output, preset, resize, rotate, strip_meta, cancel, work=None):
    src_ext = extension(source)
    fmt = extension(output)
    # Fast HEIC decode via FFmpeg -> uncompressed BMP -> Pillow/Magick
    if src_ext in HEIF_EXTS and work is not None:
        decoded = _decode_heic_fast(source, work, cancel)
        # If no Pillow or Magick-only target, run directly from decoded BMP
        if fmt in PIL_WRITE and has_pillow():
            try:
                if _photo_pillow(decoded, output, preset, resize, rotate, strip_meta, cancel):
                    return
            except Cancelled:
                raise
            except Exception:
                pass
        photo_magick(decoded, output, preset, resize, rotate, strip_meta, cancel)
        return

    if src_ext in PIL_READ and fmt in PIL_WRITE and has_pillow():
        try:
            if _photo_pillow(source, output, preset, resize, rotate, strip_meta, cancel):
                return
        except Cancelled:
            raise
        except Exception:
            pass
    photo_magick(source, output, preset, resize, rotate, strip_meta, cancel)


def heic(source, output, work, preset, resize, rotate, strip_meta, cancel):
    """Fast raw RGB24 pipe into libx265 ultrafast (~13x faster than PNG + fast preset)."""
    ok, Image, ImageOps = _load_pillow()
    src_ext = extension(source)
    width = height = 0
    raw_rgb = None
    src_path = source

    if src_ext in HEIF_EXTS:
        src_path = _decode_heic_fast(source, work, cancel)
        src_ext = extension(src_path)

    if ok and src_ext in PIL_READ:
        try:
            with Image.open(src_path) as raw:
                im = ImageOps.exif_transpose(raw)
                im = _apply_pillow_transforms(im, resize, rotate, Image)
                rgb = _flatten_rgb(im, Image)
                width, height = rgb.size
                raw_rgb = rgb.tobytes()
        except Exception:
            raw_rgb = None

    if raw_rgb is None:
        bitmap = work / "heic-input.bmp"
        photo_magick(src_path, bitmap, "Turbo", resize, rotate, strip_meta, cancel)
        if ok:
            with Image.open(bitmap) as im:
                rgb = _flatten_rgb(im, Image)
                width, height = rgb.size
                raw_rgb = rgb.tobytes()
        else:
            # Parse BMP header dimensions and fall back to file input for FFmpeg.
            with bitmap.open("rb") as handle:
                handle.seek(18)
                width = int.from_bytes(handle.read(4), "little", signed=True)
                height = abs(int.from_bytes(handle.read(4), "little", signed=True))

    x265_preset = {"Turbo": "ultrafast", "Balanced": "ultrafast", "High quality": "superfast", "Smaller file": "fast"}.get(preset, "ultrafast")
    crf = {"Turbo": 25, "Balanced": 23, "High quality": 17, "Smaller file": 29}.get(preset, 23)
    stream = work / "still.mp4"

    in_args = (["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-i", "pipe:0"]
               if raw_rgb is not None else ["-i", str(work / "heic-input.bmp")])
    run(
        "ffmpeg",
        [*FF_INPUT, "-loglevel", "error", "-y", *in_args, "-frames:v", "1",
         "-c:v", "libx265", "-preset", x265_preset, "-crf", str(crf),
         "-vf", "scale=out_color_matrix=bt709,pad='max(16,ceil(iw/2)*2)':'max(16,ceil(ih/2)*2)'",
         "-pix_fmt", "yuv420p", "-tag:v", "hvc1", "-color_primaries", "bt709",
         "-color_trc", "iec61966-2-1", "-colorspace", "bt709",
         "-x265-params", "log-level=error:pools=4", str(stream)],
        cancel,
        stdin_bytes=raw_rgb,
    )
    save_still(stream, output, width, height)


def _video_filters(resize, rotate, for_gif=False):
    filters = []
    rot = _resolve_rotate(rotate)
    if rot == 90:
        filters.append("transpose=1")
    elif rot == 180:
        filters.append("transpose=1,transpose=1")
    elif rot == 270:
        filters.append("transpose=2")
    elif rot == "flip_h":
        filters.append("hflip")

    dim = _resolve_resize(resize)
    if for_gif:
        target = min(720, dim) if isinstance(dim, int) and dim > 0 else 720
        if dim == "50%":
            filters.append("scale='min(720,trunc(iw/2))':-1:flags=lanczos")
        else:
            filters.append(f"scale='min({target},iw)':-1:flags=lanczos")
        filters.append("fps=12")
    else:
        if dim == "50%":
            filters.append("scale=trunc(iw/2):trunc(ih/2)")
        elif isinstance(dim, int) and dim > 0:
            filters.append(f"scale='if(gt(iw,ih),min({dim},iw),-2)':'if(gt(iw,ih),-2,min({dim},ih))'")
        filters.append("pad=ceil(iw/2)*2:ceil(ih/2)*2")
    return filters


def movie(source, output, still, preset, resize, rotate, strip_meta, hw_accel, cancel, progress):
    fmt = extension(output)
    copy = preset == "Copy streams"
    if copy:
        if still or fmt == "GIF" or _resolve_resize(resize) or _resolve_rotate(rotate):
            raise ValueError("Stream copy requires a video input, compatible container, and no resize/rotate.")
        args = [*FF_INPUT, "-nostats", "-progress", "pipe:2", "-i", str(source),
                "-map", "0:V:0", "-map", "0:a:0?", "-c", "copy"]
        if strip_meta:
            args += ["-map_metadata", "-1"]
        if fmt in {"MP4", "MOV", "M4V"}:
            args += ["-movflags", "+faststart"]
        run("ffmpeg", [*args, str(output)], cancel, progress)
        return

    def build_args(video_codec_args, pix_fmt="yuv420p"):
        args = [*FF_INPUT, "-nostats", "-progress", "pipe:2"]
        if still:
            args += ["-loop", "1", "-framerate", "25"]
        args += ["-i", str(source), "-map", "0:V:0"]
        if still:
            args += ["-t", "5"]
        if fmt != "GIF":
            args += ["-map", "0:a:0?"]
        if strip_meta:
            args += ["-map_metadata", "-1"]
        if fmt == "GIF":
            vf = ",".join(_video_filters(resize, rotate, for_gif=True))
            args += ["-vf", f"{vf},split[a][b];[a]palettegen=max_colors=128:stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=3", "-loop", "0"]
        else:
            vf = ",".join(_video_filters(resize, rotate, for_gif=False))
            args += ["-vf", vf, "-pix_fmt", pix_fmt, *video_codec_args]
        if fmt in {"MP4", "MOV", "M4V"}:
            args += ["-movflags", "+faststart"]
        return [*args, str(output)]

    crf_h264 = {"Turbo": "25", "Balanced": "22", "High quality": "18", "Smaller file": "28"}.get(preset, "22")
    x264_preset = {"Turbo": "ultrafast", "Balanced": "superfast", "High quality": "veryfast", "Smaller file": "fast"}.get(preset, "superfast")
    quality_num = {"Turbo": 25, "Balanced": 22, "High quality": 18, "Smaller file": 28}.get(preset, 22)

    if fmt == "GIF":
        run("ffmpeg", build_args([]), cancel, progress)
        return
    if fmt == "WEBM":
        crf = {"Turbo": "36", "Balanced": "32", "High quality": "26", "Smaller file": "38"}.get(preset, "32")
        cpu_used = "8" if preset == "Turbo" else "6"
        run("ffmpeg", build_args(["-c:v", "libvpx-vp9", "-row-mt", "1", "-deadline", "realtime",
                                  "-cpu-used", cpu_used, "-b:v", "0", "-crf", crf, "-c:a", "libopus"]), cancel, progress)
        return
    if fmt in {"WMV", "AVI", "MPG"}:
        video, audio_codec = {"WMV": ("wmv2", "wmav2"), "AVI": ("mpeg4", "libmp3lame"), "MPG": ("mpeg2video", "mp2")}[fmt]
        qv = {"Turbo": "5", "Balanced": "4", "High quality": "2", "Smaller file": "8"}.get(preset, "4")
        run("ffmpeg", build_args(["-c:v", video, "-q:v", qv, "-c:a", audio_codec, "-ar", "48000", "-ac", "2"]), cancel, progress)
        return

    # H.264 containers: try dedicated GPU encoder first when enabled, fall back cleanly to tuned libx264.
    if hw_accel:
        hw_enc = detect_hw_encoders().get("h264")
        if hw_enc:
            hw_opts = {
                "h264_nvenc": ["-c:v", "h264_nvenc", "-preset", "p1" if preset == "Turbo" else "p3", "-cq", str(quality_num)],
                "h264_amf": ["-c:v", "h264_amf", "-quality", "speed", "-qp_i", str(quality_num), "-qp_p", str(quality_num)],
                "h264_qsv": ["-c:v", "h264_qsv", "-global_quality", str(quality_num), "-preset", "veryfast"],
            }.get(hw_enc)
            if hw_opts:
                try:
                    run("ffmpeg", build_args([*hw_opts, "-c:a", "aac", "-b:a", "160k"], pix_fmt="nv12"), cancel, progress)
                    return
                except Cancelled:
                    raise
                except Exception:
                    output.unlink(missing_ok=True)

    run("ffmpeg", build_args(["-c:v", "libx264", "-preset", x264_preset, "-crf", crf_h264,
                              "-c:a", "aac", "-b:a", "160k"]), cancel, progress)


def audio(source, output, preset, strip_meta, cancel, progress):
    fmt = extension(output)
    args = [*FF_INPUT, "-nostats", "-progress", "pipe:2", "-i", str(source), "-map", "0:a:0", "-vn"]
    if strip_meta:
        args += ["-map_metadata", "-1"]
    if preset == "Copy streams":
        args += ["-c:a", "copy"]
    elif fmt == "MP3":
        br = {"Turbo": "160k", "Balanced": "192k", "High quality": "320k", "Smaller file": "128k"}.get(preset, "192k")
        args += ["-c:a", "libmp3lame", "-b:a", br]
    elif fmt == "WAV":
        args += ["-c:a", "pcm_s16le"]
    elif fmt == "AIFF":
        args += ["-c:a", "pcm_s16be"]
    elif fmt == "FLAC":
        lvl = "1" if preset == "Turbo" else "5"
        args += ["-c:a", "flac", "-compression_level", lvl]
    elif fmt == "M4A":
        br = {"Turbo": "160k", "Balanced": "192k", "High quality": "256k", "Smaller file": "128k"}.get(preset, "192k")
        args += ["-c:a", "aac", "-b:a", br, "-movflags", "+faststart"]
    elif fmt == "OGG":
        q = {"Turbo": "4", "Balanced": "5", "High quality": "7", "Smaller file": "3"}.get(preset, "5")
        args += ["-c:a", "libvorbis", "-q:a", q]
    elif fmt == "OPUS":
        br = {"Turbo": "96k", "Balanced": "128k", "High quality": "192k", "Smaller file": "64k"}.get(preset, "128k")
        args += ["-c:a", "libopus", "-b:a", br]
    elif fmt == "WMA":
        br = {"Turbo": "128k", "Balanced": "160k", "High quality": "256k", "Smaller file": "96k"}.get(preset, "160k")
        args += ["-c:a", "wmav2", "-b:a", br]
    else:
        raise ValueError(f"Unsupported audio format: {fmt}")
    run("ffmpeg", [*args, str(output)], cancel, progress)


def convert(source, directory, fmt, motion=False, preset="Balanced", cancel=None, progress=None, *,
            mode=None, resize=None, rotate=None, strip_meta=False, hw_accel=True):
    source = Path(source).resolve()
    directory = Path(directory).resolve()
    ext = extension(source)
    if not source.is_file() or ext not in ALL_INPUTS:
        raise ValueError("Choose a supported local image, video, or audio file.")
    if mode is None:
        mode = "video" if motion else "image"
    allowed = {"image": IMAGES, "video": VIDEOS, "audio": AUDIOS}.get(mode)
    if allowed is None or fmt not in allowed:
        raise ValueError(f"Unknown {mode} output format: {fmt}")

    cancel = cancel or threading.Event()
    directory.mkdir(parents=True, exist_ok=True)
    suffix = "." + fmt.lower()
    partial = directory / (".actual-" + uuid.uuid4().hex + suffix)
    try:
        with tempfile.TemporaryDirectory(prefix="actual-") as scratch:
            work = Path(scratch)
            bridge = work / "frame.bmp"
            is_image = ext in IMAGE_INPUTS
            is_audio = ext in AUDIO_INPUTS

            if mode == "audio":
                if is_image:
                    raise ValueError("Audio output requires a video or audio input.")
                audio(source, partial, preset, strip_meta, cancel, progress)
            elif mode == "video":
                if is_audio:
                    raise ValueError("Video output requires an image or video input.")
                still = is_image and ext != "GIF"
                if still:
                    photo(source, bridge, "Turbo", resize, rotate, strip_meta, cancel, work=work)
                    movie(bridge, partial, True, preset, None, None, strip_meta, hw_accel, cancel, progress)
                else:
                    movie(source, partial, False, preset, resize, rotate, strip_meta, hw_accel, cancel, progress)
            else:
                if is_audio:
                    raise ValueError("Image output requires an image or video input.")
                if not is_image:
                    run("ffmpeg", [*FF_INPUT, "-loglevel", "error", "-y", "-i", str(source),
                                   "-map", "0:V:0", "-frames:v", "1", "-update", "1", str(bridge)], cancel)
                target_src = source if is_image else bridge
                if fmt == "HEIC":
                    heic(target_src, partial, work, preset, resize, rotate, strip_meta, cancel)
                else:
                    photo(target_src, partial, preset, resize, rotate, strip_meta, cancel, work=work)

        if cancel.is_set():
            raise Cancelled()
        if not partial.is_file() or partial.stat().st_size == 0:
            raise OSError("The encoder produced an empty file.")
        number = 0
        while True:
            tag = f" ({number})" if number else ""
            dest = directory / (source.stem + tag + suffix)
            try:
                partial.rename(dest)
                return dest
            except FileExistsError:
                number += 1
    finally:
        partial.unlink(missing_ok=True)
