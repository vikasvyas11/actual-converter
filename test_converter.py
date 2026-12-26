"""Windows integration checks for images, videos, audio, transforms, and speed."""
import json
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter

from converter import AUDIOS, Cancelled, IMAGES, VIDEOS, convert, hw_summary, recommended_workers, tool


def inspect_image(path):
    size = subprocess.check_output([tool("magick"), "identify", "-format", "%w %h", str(path) + "[0]"], text=True)
    return tuple(map(int, size.split()))


def streams(path):
    return json.loads(subprocess.check_output([tool("ffprobe"), "-v", "error", "-show_streams", "-show_format",
                                               "-of", "json", str(path)]))


def check(directory, sample=None):
    start = perf_counter()
    print("Engine:", hw_summary(), flush=True)
    png = directory / "photo [1] 50%.png"
    subprocess.run([tool("magick"), "-size", "101x79", "gradient:#28754a-#e8f7bb", str(png)], check=True)
    original = png.read_bytes()

    for fmt in IMAGES:
        out = convert(png, directory, fmt, mode="image")
        if fmt == "PDF":
            assert out.read_bytes().startswith(b"%PDF-"), fmt
        elif fmt == "ICO":
            all_sizes = subprocess.check_output([tool("magick"), "identify", "-format", "%wx%h ", str(out)], text=True)
            assert "256x256" in all_sizes, (fmt, all_sizes)
        else:
            size = inspect_image(out)
            assert size == (101, 79), (fmt, size)
        if fmt == "HEIC":
            encoded = out
        print("Image output", fmt, flush=True)

    assert png.read_bytes() == original

    # Resize, rotate, flip, Turbo preset
    rot = convert(png, directory, "JPG", preset="Turbo", rotate="90° CW")
    assert inspect_image(rot) == (79, 101), inspect_image(rot)
    half = convert(png, directory, "PNG", resize="50%")
    assert inspect_image(half) == (50, 39), inspect_image(half)
    flip = convert(png, directory, "WEBP", rotate="Flip H", strip_meta=True)
    assert inspect_image(flip) == (101, 79), inspect_image(flip)

    # Collision-safe concurrent writes
    with ThreadPoolExecutor(max_workers=2) as pool:
        paths = list(pool.map(lambda _: convert(png, directory, "JPG"), range(2)))
    assert len(set(paths)) == 2 and all(path.is_file() for path in paths)

    # HEIC fast decode -> JPG & PNG
    for src in (encoded, sample) if sample else (encoded,):
        for fmt in ("JPG", "PNG"):
            out = convert(src, directory, fmt)
            assert inspect_image(src) == inspect_image(out)
            print("HEIC to", fmt, inspect_image(out), flush=True)

    # Video outputs
    video = directory / "test video.mp4"
    subprocess.run([tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "0.6", "-c:v", "libx264", "-c:a", "aac", str(video)], check=True)
    for fmt in VIDEOS:
        out = convert(video, directory, fmt, motion=True)
        info = streams(out)
        types = {s["codec_type"] for s in info["streams"]}
        assert types == ({"video"} if fmt == "GIF" else {"audio", "video"}), (fmt, types)
        assert int(info["streams"][0]["width"]) == 128
        print("Video output", fmt, flush=True)

    # Video transform + Turbo + Copy streams
    vid_rot = convert(video, directory, "MP4", mode="video", preset="Turbo", rotate="90° CW")
    assert int(streams(vid_rot)["streams"][0]["width"]) == 96
    copied = convert(video, directory, "MKV", motion=True, preset="Copy streams")
    assert [s["codec_name"] for s in streams(copied)["streams"]] == ["h264", "aac"]
    assert inspect_image(convert(video, directory, "HEIC")) == (128, 96)
    clip = convert(png, directory, "MP4", motion=True)
    assert abs(float(streams(clip)["format"]["duration"]) - 5) < .15

    # Audio outputs (from video extraction)
    wav_sample = None
    for fmt in AUDIOS:
        out = convert(video, directory, fmt, mode="audio")
        info = streams(out)
        assert any(s["codec_type"] == "audio" for s in info["streams"]), (fmt, info)
        if fmt == "WAV":
            wav_sample = out
        print("Audio output", fmt, flush=True)

    # Audio -> Audio + Copy streams
    mp3 = convert(wav_sample, directory, "MP3", mode="audio", preset="High quality")
    assert mp3.is_file() and mp3.stat().st_size > 0
    m4a_copy = convert(video, directory, "M4A", mode="audio", preset="Copy streams")
    assert [s["codec_name"] for s in streams(m4a_copy)["streams"]] == ["aac"]

    # Invalid file & cleanup
    broken = directory / "invalid.heic"
    broken.write_text("invalid fixture")
    try:
        convert(broken, directory, "JPG")
    except RuntimeError:
        assert not (directory / "invalid.jpg").exists()
    else:
        raise AssertionError("Invalid HEIC accepted")

    # Cancellation
    stop = threading.Event()
    timer = threading.Timer(.05, stop.set)
    timer.start()
    try:
        convert(video, directory, "WEBM", motion=True, cancel=stop)
    except Cancelled:
        pass
    else:
        raise AssertionError("Cancelled conversion completed")
    finally:
        timer.cancel()

    assert not list(directory.glob(".actual-*"))

    # Batch speed sanity check (12x 1600x1200 PNG -> JPG)
    big = directory / "bench.png"
    subprocess.run([tool("magick"), "-size", "1600x1200", "plasma:fractal", str(big)], check=True)
    batch = []
    for i in range(12):
        p = directory / f"batch_{i}.png"
        p.write_bytes(big.read_bytes())
        batch.append(p)
    t0 = perf_counter()
    with ThreadPoolExecutor(max_workers=recommended_workers(len(batch), "image")) as pool:
        results = list(pool.map(lambda p: convert(p, directory / "out", "JPG", preset="Turbo"), batch))
    dt = perf_counter() - t0
    assert len(results) == 12 and all(r.is_file() for r in results)
    print(f"Batch 12x 1600x1200 PNG->JPG Turbo: {dt:.3f}s ({12/dt:.1f} files/s)", flush=True)
    print(f"All checks passed in {perf_counter()-start:.2f} s", flush=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="actual-tests-") as folder:
        check(Path(folder), Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else None)
