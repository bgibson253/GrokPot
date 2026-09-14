/* Each platform is released independently. Missing or invalid metadata fails closed. */
document.getElementById('year').textContent = new Date().getFullYear();
const platformLabels = { macos: 'macOS', linux: 'Linux', windows: 'Windows' };

function releaseUrl(release) {
  if (!release || release.available !== true || typeof release.url !== 'string') return null;
  const value = release.url.trim();
  if (!value || /[\\\\\u0000-\u0020\u007f]/.test(value)) return null;
  const local = value.startsWith('/downloads/');
  if (!local && !/^https:\/\//i.test(value)) return null;
  try {
    const url = new URL(value, location.origin);
    if (url.protocol !== 'https:' || url.username || url.password) return null;
    if (local && (url.origin !== location.origin || !url.pathname.startsWith('/downloads/'))) return null;
    if (url.pathname.endsWith('/')) return null;
    return url;
  } catch {
    return null;
  }
}

fetch('/release.json', { cache: 'no-store' })
  .then(response => response.ok ? response.json() : null)
  .then(manifest => {
    if (!manifest || manifest.schemaVersion !== 1 || !manifest.platforms || Array.isArray(manifest.platforms)) return;
    const available = [];
    for (const [platform, label] of Object.entries(platformLabels)) {
      const release = manifest.platforms[platform];
      const url = releaseUrl(release);
      const action = document.querySelector('[data-platform="' + platform + '"]');
      if (!url || !action) continue;
      const link = document.createElement('a');
      link.className = 'button primary';
      link.href = url.href;
      link.textContent = 'Download for ' + label;
      if (url.origin === location.origin) link.setAttribute('download', '');
      const detail = document.createElement('p');
      detail.className = 'release-detail';
      detail.textContent = [release.version, release.details]
        .filter(value => typeof value === 'string' && value.trim())
        .map(value => value.trim()).join(' · ') || label + ' installer';
      action.replaceChildren(link, detail);
      available.push(label);
    }
    if (!available.length) return;
    document.getElementById('download-intro').textContent = 'Choose an available version and start your next project.';
    document.querySelector('.release-note').textContent = 'Now available for ' + available.join(', ');
    document.getElementById('download-status').textContent = 'Ready to download for ' + available.join(', ') + '.'
      + (available.length < 3 ? ' Other versions are unavailable.' : '');
  })
  .catch(() => { /* The static per-platform unavailable states remain usable. */ });
