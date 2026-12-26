import './style.css';
import { FFmpeg } from '@ffmpeg/ffmpeg';
import { toBlobURL } from '@ffmpeg/util';
import { initPixelEffects } from './pixel-fx.js';
import { buildZip, encodeBmp, encodeIcoFromPng, encodePdfFromJpeg, encodeWavFromAudioBuffer } from './encoders.js';

initPixelEffects();

const $ = (id) => document.getElementById(id);

const IMAGE_TYPES = /\.(heic|heif|hif|jpg|jpeg|jpe|jfif|png|webp|avif|gif|bmp|ico|svg)$/i;
const VIDEO_TYPES = /\.(mp4|mov|webm|mkv|avi|m4v|mpg|mpeg|wmv|ogv|3gp|ts|flv)$/i;
const AUDIO_TYPES = /\.(mp3|wav|flac|m4a|aac|ogg|opus|aiff|aif|wma|mka|m4b)$/i;

const LIMITS = {
  maxImage: 50e6,
  maxMedia: 250e6,
  maxFiles: 50,
  maxBatch: 500e6,
  maxPixels: 64e6,
};

const FORMATS = {
  image: [
    ['jpg', 'JPG image'],
    ['png', 'PNG image'],
    ['webp', 'WebP image'],
    ['avif', 'AVIF image'],
    ['bmp', 'BMP bitmap'],
    ['ico', 'ICO icon (256px)'],
    ['pdf', 'PDF document'],
  ],
  video: [
    ['mp4', 'MP4 video (H.264)'],
    ['webm', 'WebM video (VP9)'],
    ['mov', 'MOV video'],
    ['mkv', 'MKV video'],
    ['gif', 'Animated GIF'],
  ],
  audio: [
    ['wav', 'WAV audio (instant)'],
    ['mp3', 'MP3 audio'],
    ['m4a', 'M4A audio (AAC)'],
    ['ogg', 'OGG audio (Vorbis)'],
    ['opus', 'OPUS audio'],
    ['flac', 'FLAC lossless'],
  ],
};

const MIME_MAP = {
  jpg: 'image/jpeg',
  png: 'image/png',
  webp: 'image/webp',
  avif: 'image/avif',
  bmp: 'image/bmp',
  ico: 'image/x-icon',
  pdf: 'application/pdf',
  gif: 'image/gif',
  mp4: 'video/mp4',
  mov: 'video/quicktime',
  mkv: 'video/x-matroska',
  webm: 'video/webm',
  mp3: 'audio/mpeg',
  wav: 'audio/wav',
  m4a: 'audio/mp4',
  ogg: 'audio/ogg',
  opus: 'audio/opus',
  flac: 'audio/flac',
};

const QUALITY_MAP = { turbo: 0.80, balanced: 0.85, high: 0.95, smaller: 0.70, copy: 0.85 };
const WORKER_COUNT = Math.min(Math.max(2, navigator.hardwareConcurrency || 4), 8);

let mode = 'image';
let jobs = [];
let busy = false;
let cancelFlag = false;
let heicLoader = null;
let ffmpegCoreUrls = null;
let warmFFmpeg = null;
let activeProgressHandler = null;
let avifSupported = false;

// Reusable multi-core image worker pool
const workerPool = (() => {
  const supported = typeof Worker !== 'undefined' && typeof OffscreenCanvas !== 'undefined';
  if (!supported) return null;
  let workers = [];
  let nextId = 1;
  let rr = 0;
  const pending = new Map();

  const ensure = () => {
    if (workers.length) return;
    for (let i = 0; i < WORKER_COUNT; i++) {
      const w = new Worker(new URL('./image-worker.js', import.meta.url), { type: 'module' });
      w.onmessage = (e) => {
        const entry = pending.get(e.data.id);
        if (!entry) return;
        pending.delete(e.data.id);
        if (e.data.ok) entry.resolve(new Blob([e.data.buffer], { type: e.data.type }));
        else entry.reject(new Error(e.data.error));
      };
      w.onerror = (e) => {
        for (const [id, entry] of pending) {
          entry.reject(new Error(e.message || 'Worker error'));
          pending.delete(id);
        }
      };
      workers.push(w);
    }
  };

  return {
    run(payload) {
      ensure();
      const w = workers[rr % workers.length];
      rr++;
      const id = nextId++;
      return new Promise((resolve, reject) => {
        pending.set(id, { resolve, reject });
        w.postMessage({ id, ...payload });
      });
    },
  };
})();

function detectAvif() {
  try {
    const c = document.createElement('canvas');
    c.width = 1;
    c.height = 1;
    avifSupported = c.toDataURL('image/avif').startsWith('data:image/avif');
  } catch {
    avifSupported = false;
  }
}

function fmtSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1e6) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / 1e6).toFixed(1)} MB`;
}

function populateFormats() {
  const select = $('format');
  select.replaceChildren();
  const list = FORMATS[mode].filter(([val]) => val !== 'avif' || avifSupported);
  for (const [val, label] of list) {
    const opt = document.createElement('option');
    opt.value = val;
    opt.textContent = label;
    select.append(opt);
  }
  const preset = $('quality');
  const hasCopy = mode !== 'image';
  const existingCopy = preset.querySelector('option[value="copy"]');
  if (hasCopy && !existingCopy) {
    const opt = document.createElement('option');
    opt.value = 'copy';
    opt.textContent = 'Copy streams (instant)';
    preset.append(opt);
  } else if (!hasCopy && existingCopy) {
    existingCopy.remove();
  }
  const disableXform = mode === 'audio';
  $('resize').disabled = busy || disableXform;
  $('rotate').disabled = busy || disableXform;
  updateHint();
}

function updateHint() {
  const fmt = $('format').value;
  const preset = $('quality').value;
  if (preset === 'copy') {
    $('hint').textContent = 'Instant remux — zero re-encoding, keeps original quality.';
  } else if (mode === 'audio') {
    $('hint').textContent = fmt === 'wav'
      ? 'WAV uses native browser audio decoding (~20 ms, 0 MB download).'
      : 'Extracts audio from video or converts audio files locally.';
  } else if (mode === 'video') {
    $('hint').textContent = fmt === 'gif'
      ? 'Fast looping animation · 12 fps · up to 720 px wide.'
      : 'FFmpeg engine stays warm across batches for fast conversions.';
  } else {
    $('hint').textContent = `${WORKER_COUNT}-worker parallel engine. Videos use a fast native frame grab.`;
  }
}

function setMode(next) {
  if (busy) return;
  mode = next;
  for (const btn of document.querySelectorAll('.mode-tab')) {
    const active = btn.dataset.mode === next;
    btn.classList.toggle('is-active', active);
    btn.setAttribute('aria-pressed', String(active));
  }
  populateFormats();
}

function render() {
  const list = $('queue');
  list.replaceChildren();
  let readyCount = 0;

  for (let i = 0; i < jobs.length; i++) {
    const job = jobs[i];
    if (job.blob) readyCount++;
    const row = document.createElement('li');

    const name = document.createElement('span');
    name.className = 'name';
    name.textContent = job.file.name;

    const detail = document.createElement('small');
    let meta = `${fmtSize(job.file.size)}`;
    if (job.blob) {
      const pct = job.file.size > 0 ? Math.round(((job.blob.size - job.file.size) * 100) / job.file.size) : 0;
      meta += ` → ${fmtSize(job.blob.size)} (${pct > 0 ? '+' : ''}${pct}%)`;
    }
    detail.textContent = `${meta} · ${job.status}`;
    name.append(detail);
    row.append(name);

    if (job.url) {
      const link = document.createElement('a');
      link.href = job.url;
      link.download = job.name;
      link.textContent = 'Download';
      row.append(link);
    }

    if (!busy) {
      const rm = document.createElement('button');
      rm.type = 'button';
      rm.className = 'rm';
      rm.title = 'Remove file';
      rm.setAttribute('aria-label', `Remove ${job.file.name}`);
      rm.textContent = '×';
      rm.onclick = () => {
        if (job.url) URL.revokeObjectURL(job.url);
        jobs.splice(i, 1);
        render();
      };
      row.append(rm);
    }

    list.append(row);
  }

  $('count').textContent = String(jobs.length);
  $('empty').hidden = jobs.length > 0;
  $('zip').hidden = readyCount < 2 || busy;
  $('convert').disabled = !busy && !jobs.length;
  $('convert').textContent = busy ? 'CANCEL CONVERSION' : 'CONVERT FILES →';
  for (const id of ['clear', 'drop', 'format', 'quality']) $(id).disabled = busy;
  $('resize').disabled = busy || mode === 'audio';
  $('rotate').disabled = busy || mode === 'audio';
  for (const btn of document.querySelectorAll('.mode-tab')) btn.disabled = busy;
}

function classify(file) {
  if (IMAGE_TYPES.test(file.name) || file.type?.startsWith('image/')) return 'image';
  if (VIDEO_TYPES.test(file.name) || file.type?.startsWith('video/')) return 'video';
  if (AUDIO_TYPES.test(file.name) || file.type?.startsWith('audio/')) return 'audio';
  return null;
}

function add(files) {
  if (busy) return;
  const errors = [];
  let added = 0;
  for (const file of files) {
    const kind = classify(file);
    let error;
    if (!kind) error = 'unsupported type';
    else if (!file.size) error = 'empty file';
    else if (file.size > (kind === 'image' ? LIMITS.maxImage : LIMITS.maxMedia)) {
      error = kind === 'image' ? 'exceeds 50 MB' : 'exceeds 250 MB';
    } else if (jobs.length >= LIMITS.maxFiles) error = `${LIMITS.maxFiles}-file limit reached`;
    else if (jobs.reduce((n, j) => n + j.file.size, 0) + file.size > LIMITS.maxBatch) error = 'batch exceeds 500 MB';
    if (error) {
      errors.push(`${file.name}: ${error}`);
      continue;
    }
    jobs.push({ file, kind, status: 'Ready', blob: null, url: null, name: '' });
    added++;
  }
  $('status').textContent = errors.length
    ? errors.slice(0, 3).join(' · ') + (errors.length > 3 ? ` (+${errors.length - 3} more)` : '')
    : (added ? `Added ${added} file(s). Ready to convert.` : 'Ready when you are.');
  render();
}

async function readDropItems(dataTransfer) {
  const items = Array.from(dataTransfer?.items || []);
  const entries = items.map((i) => i.webkitGetAsEntry?.()).filter(Boolean);
  if (!entries.length) return Array.from(dataTransfer?.files || []);

  const out = [];
  const walk = async (entry) => {
    if (entry.isFile) {
      await new Promise((res) => entry.file((f) => { out.push(f); res(); }, () => res()));
    } else if (entry.isDirectory) {
      const reader = entry.createReader();
      let batch;
      do {
        batch = await new Promise((res) => reader.readEntries(res, () => res([])));
        for (const child of batch) await walk(child);
      } while (batch.length > 0 && out.length < LIMITS.maxFiles * 2);
    }
  };
  for (const entry of entries) await walk(entry);
  return out;
}

// HEIC loader (lazy-loaded once)
async function loadHeic() {
  if (!heicLoader) {
    heicLoader = new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = 'https://cdn.jsdelivr.net/npm/heic2any@0.0.4/dist/heic2any.min.js';
      script.onload = resolve;
      script.onerror = () => {
        heicLoader = null;
        script.remove();
        reject(new Error('HEIC tools could not download. Check your connection and retry.'));
      };
      document.head.append(script);
    });
  }
  await heicLoader;
}

function computeTargetDims(srcW, srcH, resize, rotate) {
  const swap = rotate === '90' || rotate === '270';
  let w = swap ? srcH : srcW;
  let h = swap ? srcW : srcH;
  if (resize === '50%') {
    w = Math.max(1, Math.round(w * 0.5));
    h = Math.max(1, Math.round(h * 0.5));
  } else if (resize && resize !== 'original') {
    const cap = Number(resize);
    if (cap > 0 && Math.max(w, h) > cap) {
      const s = cap / Math.max(w, h);
      w = Math.max(1, Math.round(w * s));
      h = Math.max(1, Math.round(h * s));
    }
  }
  return { w, h };
}

async function encodeCanvasFallback(bitmap, fmt, quality, resize, rotate) {
  if (bitmap.width * bitmap.height > LIMITS.maxPixels) {
    throw new Error('Image exceeds the 64-megapixel limit.');
  }
  const isIco = fmt === 'ico';
  const { w, h } = computeTargetDims(bitmap.width, bitmap.height, isIco ? '256' : resize, rotate);
  const canvas = document.createElement('canvas');
  canvas.width = w;
  canvas.height = h;
  const ctx = canvas.getContext('2d');
  if (fmt === 'jpg' || fmt === 'bmp' || fmt === 'pdf') {
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, w, h);
  }
  ctx.save();
  if (rotate === '90') { ctx.translate(w, 0); ctx.rotate(Math.PI / 2); ctx.drawImage(bitmap, 0, 0, h, w); }
  else if (rotate === '180') { ctx.translate(w, h); ctx.rotate(Math.PI); ctx.drawImage(bitmap, 0, 0, w, h); }
  else if (rotate === '270') { ctx.translate(0, h); ctx.rotate(-Math.PI / 2); ctx.drawImage(bitmap, 0, 0, h, w); }
  else if (rotate === 'flip_h') { ctx.translate(w, 0); ctx.scale(-1, 1); ctx.drawImage(bitmap, 0, 0, w, h); }
  else ctx.drawImage(bitmap, 0, 0, w, h);
  ctx.restore();

  try {
    if (fmt === 'bmp') {
      const imgData = ctx.getImageData(0, 0, w, h);
      return new Blob([encodeBmp(imgData.data, w, h)], { type: 'image/bmp' });
    }
    if (fmt === 'ico') {
      const png = await new Promise((r) => canvas.toBlob(r, 'image/png'));
      return new Blob([encodeIcoFromPng(new Uint8Array(await png.arrayBuffer()), w, h)], { type: 'image/x-icon' });
    }
    if (fmt === 'pdf') {
      const jpg = await new Promise((r) => canvas.toBlob(r, 'image/jpeg', quality));
      return new Blob([encodePdfFromJpeg(new Uint8Array(await jpg.arrayBuffer()), w, h)], { type: 'application/pdf' });
    }
    const mime = MIME_MAP[fmt];
    const result = await new Promise((r) => canvas.toBlob(r, mime, quality));
    if (!result || result.type !== mime) throw new Error(`Your browser cannot encode ${fmt.toUpperCase()}.`);
    return result;
  } finally {
    canvas.width = canvas.height = 0;
  }
}

async function convertImageFast(file, fmt, quality, resize, rotate) {
  const isHeic = /\.hei[cf]$/i.test(file.name) || /\.hif$/i.test(file.name);

  // Try native multi-core worker pool first (also catches native Safari/OS HEIC decoding!)
  if (workerPool) {
    try {
      return await workerPool.run({ file, fmt, quality, resize, rotate });
    } catch (err) {
      if (!isHeic) throw err;
    }
  }

  // HEIC fallback via heic2any
  let srcBlob = file;
  if (isHeic) {
    await loadHeic();
    // Single-pass fast path when converting HEIC -> JPG with no transforms
    if (fmt === 'jpg' && resize === 'original' && rotate === 'none') {
      let out = await window.heic2any({ blob: file, toType: 'image/jpeg', quality });
      if (Array.isArray(out)) out = out[0];
      return out;
    }
    let decoded = await window.heic2any({ blob: file, toType: 'image/png' });
    if (Array.isArray(decoded)) decoded = decoded[0];
    srcBlob = decoded;
    if (workerPool) {
      return await workerPool.run({ file: srcBlob, fmt, quality, resize, rotate });
    }
  }

  const bitmap = await createImageBitmap(srcBlob);
  try {
    return await encodeCanvasFallback(bitmap, fmt, quality, resize, rotate);
  } finally {
    bitmap.close();
  }
}

// Instant native browser video frame grab (0 MB FFmpeg download)
function grabVideoFrameNative(file, fmt, quality, resize, rotate) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const video = document.createElement('video');
    video.muted = true;
    video.playsInline = true;
    video.preload = 'metadata';
    const timer = setTimeout(() => cleanup(() => reject(new Error('Native frame grab timed out'))), 6000);
    const cleanup = (cb) => {
      clearTimeout(timer);
      video.onloadeddata = video.onerror = null;
      video.src = '';
      URL.revokeObjectURL(url);
      cb();
    };
    video.onerror = () => cleanup(() => reject(new Error('Native decode unavailable')));
    video.onloadeddata = async () => {
      try {
        const bitmap = await createImageBitmap(video);
        try {
          const blob = await encodeCanvasFallback(bitmap, fmt, quality, resize, rotate);
          cleanup(() => resolve(blob));
        } finally {
          bitmap.close();
        }
      } catch (err) {
        cleanup(() => reject(err));
      }
    };
    video.src = url;
  });
}

// Instant native Web Audio -> WAV (0 MB FFmpeg download)
async function convertToWavNative(file) {
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  if (!AudioCtx) throw new Error('Web Audio unavailable');
  const ctx = new AudioCtx();
  try {
    const ab = await file.arrayBuffer();
    const audioBuffer = await ctx.decodeAudioData(ab);
    return new Blob([encodeWavFromAudioBuffer(audioBuffer)], { type: 'audio/wav' });
  } finally {
    ctx.close().catch(() => {});
  }
}

// Persistent warm FFmpeg WASM instance reused across all jobs
async function getFFmpeg() {
  if (warmFFmpeg) return warmFFmpeg;
  const engine = new FFmpeg();
  if (!ffmpegCoreUrls) {
    $('status').textContent = 'Loading FFmpeg engine (first use only, ~32 MB)…';
    const base = 'https://cdn.jsdelivr.net/npm/@ffmpeg/core@0.12.10/dist/esm';
    ffmpegCoreUrls = {
      coreURL: await toBlobURL(`${base}/ffmpeg-core.js`, 'text/javascript'),
      wasmURL: await toBlobURL(`${base}/ffmpeg-core.wasm`, 'application/wasm'),
    };
  }
  await engine.load(ffmpegCoreUrls);
  engine.on('progress', ({ progress }) => {
    if (activeProgressHandler) activeProgressHandler(progress);
  });
  warmFFmpeg = engine;
  return engine;
}

function resetFFmpeg() {
  if (warmFFmpeg) {
    try { warmFFmpeg.terminate(); } catch {}
    warmFFmpeg = null;
  }
  activeProgressHandler = null;
}

function buildVideoFilters(resize, rotate, forGif) {
  const f = [];
  if (rotate === '90') f.push('transpose=1');
  else if (rotate === '180') f.push('transpose=1,transpose=1');
  else if (rotate === '270') f.push('transpose=2');
  else if (rotate === 'flip_h') f.push('hflip');

  if (forGif) {
    const target = resize && resize !== 'original' && resize !== '50%' ? Math.min(720, Number(resize)) : 720;
    if (resize === '50%') f.push("scale='min(720,trunc(iw/2))':-2:flags=lanczos");
    else f.push(`scale='min(${target},iw)':-2:flags=lanczos`);
    f.push('fps=12');
  } else {
    if (resize === '50%') f.push('scale=trunc(iw/2)*2:trunc(ih/2)*2');
    else if (resize && resize !== 'original') {
      const cap = Number(resize);
      f.push(`scale='if(gt(iw,ih),min(${cap},iw),-2)':'if(gt(iw,ih),-2,min(${cap},ih))'`);
    }
    f.push('scale=trunc(iw/2)*2:trunc(ih/2)*2');
  }
  return f.join(',');
}

async function runFFmpegJob(file, targetMode, fmt, preset, resize, rotate, onProgress) {
  const engine = await getFFmpeg();
  const ext = (file.name.split('.').pop() || 'bin').toLowerCase();
  const input = `in_${Date.now()}.${ext}`;
  const output = `out_${Date.now()}.${fmt}`;
  activeProgressHandler = onProgress;

  try {
    await engine.writeFile(input, new Uint8Array(await file.arrayBuffer()));
    let args;

    if (targetMode === 'image') {
      args = ['-frames:v', '1'];
      if (resize !== 'original' || rotate !== 'none') {
        args.push('-vf', buildVideoFilters(resize, rotate, false));
      }
    } else if (targetMode === 'audio') {
      args = ['-map', '0:a:0', '-vn'];
      if (preset === 'copy') args.push('-c:a', 'copy');
      else if (fmt === 'wav') args.push('-c:a', 'pcm_s16le');
      else if (fmt === 'flac') args.push('-c:a', 'flac');
      else if (fmt === 'mp3') args.push('-c:a', 'libmp3lame', '-b:a', preset === 'high' ? '256k' : preset === 'smaller' ? '128k' : '192k');
      else if (fmt === 'm4a') args.push('-c:a', 'aac', '-b:a', preset === 'high' ? '256k' : preset === 'smaller' ? '128k' : '192k');
      else if (fmt === 'ogg') args.push('-c:a', 'libvorbis', '-q:a', preset === 'high' ? '7' : preset === 'smaller' ? '3' : '5');
      else if (fmt === 'opus') args.push('-c:a', 'libopus', '-b:a', preset === 'high' ? '192k' : preset === 'smaller' ? '64k' : '128k');
    } else if (preset === 'copy') {
      if (fmt === 'gif' || resize !== 'original' || rotate !== 'none') {
        throw new Error('Copy streams requires a compatible video container and no resize/rotate.');
      }
      args = ['-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy'];
    } else if (fmt === 'gif') {
      args = ['-vf', buildVideoFilters(resize, rotate, true), '-an'];
    } else {
      const vf = buildVideoFilters(resize, rotate, false);
      const isWebm = fmt === 'webm';
      const crf = preset === 'high' ? '18' : preset === 'smaller' ? '28' : preset === 'turbo' ? '26' : '23';
      args = ['-map', '0:v:0', '-map', '0:a:0?', '-vf', vf, '-pix_fmt', 'yuv420p'];
      if (isWebm) args.push('-c:v', 'libvpx', '-b:v', '1500k', '-c:a', 'libvorbis');
      else args.push('-c:v', 'libx264', '-preset', 'ultrafast', '-crf', crf, '-c:a', 'aac');
    }

    const code = await engine.exec(['-i', input, ...args, output], 180000);
    if (code !== 0) throw new Error('FFmpeg failed or timed out. Try a shorter clip or the Windows app.');
    const bytes = await engine.readFile(output);
    return new Blob([bytes], { type: MIME_MAP[fmt] || 'application/octet-stream' });
  } catch (err) {
    if (cancelFlag) {
      resetFFmpeg();
      throw new Error('Cancelled');
    }
    // Reset only on fatal runtime failure; keep warm on normal codec errors.
    if (/memory|abort|terminated|OOM/i.test(String(err?.message))) resetFFmpeg();
    throw err;
  } finally {
    activeProgressHandler = null;
    if (warmFFmpeg) {
      warmFFmpeg.deleteFile(input).catch(() => {});
      warmFFmpeg.deleteFile(output).catch(() => {});
    }
  }
}

async function processJob(job, settings) {
  const { targetMode, fmt, preset, quality, resize, rotate } = settings;
  if (cancelFlag) throw new Error('Cancelled');

  if (targetMode === 'image') {
    if (job.kind === 'audio') throw new Error('Choose Audio mode for audio inputs.');
    if (job.kind === 'image') return convertImageFast(job.file, fmt, quality, resize, rotate);
    // Video -> still image: try instant native GPU frame grab first!
    try {
      return await grabVideoFrameNative(job.file, fmt, quality, resize, rotate);
    } catch {
      return runFFmpegJob(job.file, 'image', fmt, preset, resize, rotate, (p) => {
        job.status = `Frame… ${Math.min(99, Math.max(0, Math.round(p * 100)))}%`;
        render();
      });
    }
  }

  if (targetMode === 'audio') {
    if (job.kind === 'image') throw new Error('Audio output requires a video or audio input.');
    if (fmt === 'wav') {
      try {
        return await convertToWavNative(job.file);
      } catch {
        // Fallback to FFmpeg WASM if codec unsupported by AudioContext
      }
    }
    return runFFmpegJob(job.file, 'audio', fmt, preset, resize, rotate, (p) => {
      job.status = `Converting… ${Math.min(99, Math.max(0, Math.round(p * 100)))}%`;
      render();
    });
  }

  // Video mode
  if (job.kind !== 'video') throw new Error('Video output requires a video input in the browser. Use the Windows app for images→video.');
  return runFFmpegJob(job.file, 'video', fmt, preset, resize, rotate, (p) => {
    job.status = `Encoding… ${Math.min(99, Math.max(0, Math.round(p * 100)))}%`;
    render();
  });
}

async function startBatch() {
  if (busy) {
    cancelFlag = true;
    resetFFmpeg();
    $('status').textContent = 'Cancelling…';
    return;
  }
  if (!jobs.length) return;

  busy = true;
  cancelFlag = false;
  const settings = {
    targetMode: mode,
    fmt: $('format').value,
    preset: $('quality').value,
    quality: QUALITY_MAP[$('quality').value] ?? 0.85,
    resize: $('resize').value,
    rotate: $('rotate').value,
  };

  for (const job of jobs) {
    if (job.url) { URL.revokeObjectURL(job.url); job.url = null; }
    job.blob = null;
    job.status = 'Queued';
  }
  render();

  const started = performance.now();
  let saved = 0;
  let failed = 0;

  const canParallel = settings.targetMode === 'image' && jobs.every((j) => j.kind === 'image');
  const finishJob = (job, blob) => {
    job.blob = blob;
    job.url = URL.createObjectURL(blob);
    job.name = `${job.file.name.replace(/\.[^.]+$/, '')}-converted.${settings.fmt}`;
    job.status = 'Ready to download';
    saved++;
  };

  if (canParallel) {
    $('status').textContent = `Converting ${jobs.length} image(s) across ${Math.min(WORKER_COUNT, jobs.length)} workers…`;
    let cursor = 0;
    const runWorker = async () => {
      while (cursor < jobs.length && !cancelFlag) {
        const job = jobs[cursor++];
        job.status = 'Converting…';
        render();
        try {
          const blob = await processJob(job, settings);
          finishJob(job, blob);
        } catch (err) {
          job.status = err?.message || 'Conversion failed.';
          failed++;
        }
        render();
      }
    };
    await Promise.all(Array.from({ length: Math.min(WORKER_COUNT, jobs.length) }, runWorker));
  } else {
    for (const job of jobs) {
      if (cancelFlag) {
        job.status = 'Cancelled';
        continue;
      }
      job.status = 'Converting…';
      render();
      try {
        $('status').textContent = `Converting ${job.file.name}…`;
        const blob = await processJob(job, settings);
        finishJob(job, blob);
      } catch (err) {
        job.status = err?.message || 'Could not decode file. Try the Windows app.';
        failed++;
      }
      render();
    }
  }

  const elapsed = Math.max(0.01, (performance.now() - started) / 1000);
  busy = false;
  render();
  const rate = (saved / elapsed).toFixed(1);
  $('status').textContent = cancelFlag
    ? `Cancelled · ${saved} completed in ${elapsed.toFixed(2)} s.`
    : `${saved} of ${jobs.length} converted in ${elapsed.toFixed(2)} s (${rate}/s)${failed ? ` · ${failed} failed` : ''}.`;
}

async function downloadAllZip() {
  const ready = jobs.filter((j) => j.blob);
  if (ready.length < 2) return;
  $('status').textContent = `Packing ${ready.length} files into ZIP…`;
  const used = new Map();
  const entries = [];
  for (const job of ready) {
    let name = job.name;
    const seen = used.get(name) || 0;
    if (seen > 0) {
      const dot = name.lastIndexOf('.');
      name = dot > 0 ? `${name.slice(0, dot)} (${seen})${name.slice(dot)}` : `${name} (${seen})`;
    }
    used.set(job.name, seen + 1);
    entries.push({ name, bytes: new Uint8Array(await job.blob.arrayBuffer()) });
  }
  const zipBlob = buildZip(entries);
  const url = URL.createObjectURL(zipBlob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `actual-converter-${Date.now()}.zip`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
  $('status').textContent = `ZIP ready (${fmtSize(zipBlob.size)}).`;
}

// Wire events
detectAvif();
populateFormats();
$('files').accept = '.heic,.heif,.hif,.jpg,.jpeg,.jpe,.jfif,.png,.webp,.avif,.gif,.bmp,.ico,.svg,.mp4,.mov,.webm,.mkv,.avi,.m4v,.mpg,.mpeg,.wmv,.ogv,.3gp,.ts,.flv,.mp3,.wav,.flac,.m4a,.aac,.ogg,.opus,.aiff,.aif,.wma,.mka,.m4b';

for (const btn of document.querySelectorAll('.mode-tab')) {
  btn.onclick = () => setMode(btn.dataset.mode);
}

$('drop').onclick = () => $('files').click();
$('files').onchange = (e) => { add(e.target.files); e.target.value = ''; };
$('clear').onclick = () => {
  jobs.forEach((j) => j.url && URL.revokeObjectURL(j.url));
  jobs = [];
  render();
  $('status').textContent = 'Queue cleared.';
};
$('format').onchange = updateHint;
$('quality').onchange = updateHint;
$('convert').onclick = startBatch;
$('zip').onclick = downloadAllZip;

// Global drag-and-drop (files + folders anywhere on page)
let dragDepth = 0;
window.addEventListener('dragenter', (e) => {
  if (!e.dataTransfer?.types?.includes('Files')) return;
  e.preventDefault();
  dragDepth++;
  document.body.classList.add('dragging');
  $('drop').classList.add('over');
});
window.addEventListener('dragover', (e) => {
  if (e.dataTransfer?.types?.includes('Files')) e.preventDefault();
});
window.addEventListener('dragleave', () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) {
    document.body.classList.remove('dragging');
    $('drop').classList.remove('over');
  }
});
window.addEventListener('drop', async (e) => {
  if (!e.dataTransfer?.types?.includes('Files')) return;
  e.preventDefault();
  dragDepth = 0;
  document.body.classList.remove('dragging');
  $('drop').classList.remove('over');
  const files = await readDropItems(e.dataTransfer);
  if (files.length) add(files);
});

// Paste images straight from clipboard (Ctrl+V)
window.addEventListener('paste', (e) => {
  const pasted = Array.from(e.clipboardData?.files || []);
  if (pasted.length) add(pasted);
});
