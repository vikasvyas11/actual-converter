import { encodeBmp, encodeIcoFromPng, encodePdfFromJpeg } from './encoders.js';

const MAX_PIXELS = 64e6;

function computeTarget(srcW, srcH, resize, rotate) {
  const swap = rotate === '90' || rotate === '270';
  let w = swap ? srcH : srcW;
  let h = swap ? srcW : srcH;

  if (resize === '50%') {
    w = Math.max(1, Math.round(w * 0.5));
    h = Math.max(1, Math.round(h * 0.5));
  } else if (resize && resize !== 'original') {
    const cap = Number(resize);
    if (cap > 0 && Math.max(w, h) > cap) {
      const scale = cap / Math.max(w, h);
      w = Math.max(1, Math.round(w * scale));
      h = Math.max(1, Math.round(h * scale));
    }
  }
  return { w, h, swap };
}

function drawTransformed(ctx, bitmap, dstW, dstH, rotate, fillWhite) {
  if (fillWhite) {
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, dstW, dstH);
  }
  ctx.save();
  if (rotate === '90') {
    ctx.translate(dstW, 0);
    ctx.rotate(Math.PI / 2);
    ctx.drawImage(bitmap, 0, 0, dstH, dstW);
  } else if (rotate === '180') {
    ctx.translate(dstW, dstH);
    ctx.rotate(Math.PI);
    ctx.drawImage(bitmap, 0, 0, dstW, dstH);
  } else if (rotate === '270') {
    ctx.translate(0, dstH);
    ctx.rotate(-Math.PI / 2);
    ctx.drawImage(bitmap, 0, 0, dstH, dstW);
  } else if (rotate === 'flip_h') {
    ctx.translate(dstW, 0);
    ctx.scale(-1, 1);
    ctx.drawImage(bitmap, 0, 0, dstW, dstH);
  } else {
    ctx.drawImage(bitmap, 0, 0, dstW, dstH);
  }
  ctx.restore();
}

async function decodeBitmap(file) {
  try {
    return await createImageBitmap(file, { imageOrientation: 'from-image' });
  } catch {
    return await createImageBitmap(file);
  }
}

async function convertImage({ file, fmt, quality, resize, rotate }) {
  const bitmap = await decodeBitmap(file);
  try {
    if (bitmap.width * bitmap.height > MAX_PIXELS) {
      throw new Error('Image exceeds the 64-megapixel limit.');
    }

    if (fmt === 'ico') {
      const { w: rawW, h: rawH } = computeTarget(bitmap.width, bitmap.height, '256', rotate);
      const canvas = new OffscreenCanvas(rawW, rawH);
      const ctx = canvas.getContext('2d');
      drawTransformed(ctx, bitmap, rawW, rawH, rotate, false);
      const pngBlob = await canvas.convertToBlob({ type: 'image/png' });
      const pngBytes = new Uint8Array(await pngBlob.arrayBuffer());
      return { buffer: encodeIcoFromPng(pngBytes, rawW, rawH), type: 'image/x-icon' };
    }

    const { w, h } = computeTarget(bitmap.width, bitmap.height, resize, rotate);
    const canvas = new OffscreenCanvas(w, h);
    const ctx = canvas.getContext('2d');
    const fillWhite = fmt === 'jpg' || fmt === 'bmp' || fmt === 'pdf';
    drawTransformed(ctx, bitmap, w, h, rotate, fillWhite);

    if (fmt === 'bmp') {
      const imgData = ctx.getImageData(0, 0, w, h);
      return { buffer: encodeBmp(imgData.data, w, h), type: 'image/bmp' };
    }
    if (fmt === 'pdf') {
      const jpgBlob = await canvas.convertToBlob({ type: 'image/jpeg', quality });
      const jpgBytes = new Uint8Array(await jpgBlob.arrayBuffer());
      return { buffer: encodePdfFromJpeg(jpgBytes, w, h), type: 'application/pdf' };
    }

    const mime = `image/${fmt === 'jpg' ? 'jpeg' : fmt}`;
    const blob = await canvas.convertToBlob({ type: mime, quality });
    if (!blob || blob.type !== mime) {
      throw new Error(`Your browser cannot encode ${fmt.toUpperCase()}.`);
    }
    return { buffer: await blob.arrayBuffer(), type: mime };
  } finally {
    bitmap.close();
  }
}

self.onmessage = async (event) => {
  const { id } = event.data;
  try {
    const result = await convertImage(event.data);
    self.postMessage({ id, ok: true, buffer: result.buffer, type: result.type }, [result.buffer]);
  } catch (err) {
    self.postMessage({ id, ok: false, error: err?.message || 'Decode failed' });
  }
};
