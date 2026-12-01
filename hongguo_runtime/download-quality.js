const DOWNLOAD_QUALITIES = ['auto', 'prefer1080', '1080p', '720p'];

function normalizeDownloadQuality(value = 'auto') {
  if (!DOWNLOAD_QUALITIES.includes(value)) throw new Error('下载清晰度无效，请选择自动、优先1080p、1080p 或 720p');
  return value;
}

function meetsDownloadQuality({ width, height } = {}, quality = 'auto') {
  quality = normalizeDownloadQuality(quality);
  if (quality === 'auto') return true;
  const dimensions = [Number(width), Number(height)];
  if (!dimensions.every(value => Number.isFinite(value) && value > 0)) return false;
  if (quality === 'prefer1080') return dimensions.every(value => Number.isSafeInteger(value) && value <= 16384);
  const shortEdge = Math.min(...dimensions);
  // A 1080p batch must not mix resolutions, even when a higher tier exists.
  return quality === '1080p' ? shortEdge === 1080 : shortEdge >= Number.parseInt(quality, 10);
}

module.exports = { normalizeDownloadQuality, meetsDownloadQuality };
