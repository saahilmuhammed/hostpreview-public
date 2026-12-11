const $ = (id) => document.getElementById(id);
const form = $('previewForm'), submitBtn = $('submitBtn'), screen = $('screen'),
  screenLink = $('screenLink'), copyBtn = $('copyBtn'), openBtn = $('openBtn'), message = $('message');

const IP = /^(?:(?:25[0-5]|2[0-4]\d|[01]?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d?\d)$/;
const DOMAIN = /^([a-z0-9]+(-[a-z0-9]+)*\.)+[a-z]{2,}$/i;
let url = '';

function say(text, error) {
  message.textContent = text; // textContent: server error text is never parsed as HTML
  message.className = error ? 'error' : '';
}

function setUrl(next) {
  url = next;
  copyBtn.disabled = openBtn.disabled = screenLink.hidden = !next;
  if (next) screenLink.href = next;
}

// Scales the 1600x1000 scene to cover the window and keeps the card aligned with it.
// The iframe renders at 1280px wide inside the TV screen.
const stage = $('stage'), card = $('card'), view = $('view');
const narrow = matchMedia('(max-width:900px),(max-aspect-ratio:23/20)');
function fit() {
  const w = document.documentElement.clientWidth, h = innerHeight;
  if (narrow.matches) {
    const s = Math.min(w, 520) / 480; // crop to the TV: x 860-1340, y 150-660
    view.style.height = `${510 * s}px`;
    stage.style.transform = `translate(${w / 2 - 1100 * s}px,${-150 * s}px) scale(${s})`;
    card.style.transform = '';
    return;
  }
  const s = Math.min(Math.max(w / 1600, h / 1000), h / 750);
  const x = (w - 1600 * s) / 2, y = Math.max(h - 1000 * s, Math.min(0, h / 2 - 505 * s));
  view.style.height = '';
  stage.style.transform = `translate(${x}px,${y}px) scale(${s})`;
  card.style.transform = `translate(${x + 280 * s}px,${y + 140 * s}px) scale(${s})`;
}
addEventListener('resize', fit);
fit();

function showPreview(path) {
  screen.querySelector('iframe')?.remove();
  const frame = document.createElement('iframe');
  frame.title = 'Preview of the site';
  frame.tabIndex = -1;
  frame.setAttribute('sandbox', 'allow-same-origin allow-scripts allow-forms');
  // Don't hide a half-loaded page behind static while slow assets finish.
  const reveal = setTimeout(() => screen.classList.remove('loading'), 4000);
  frame.onload = () => {
    if (!frame.isConnected) return;
    clearTimeout(reveal);
    screen.classList.remove('loading');
    const doc = frame.contentDocument;
    // Proxy failures come back as JSON: {"detail": "..."}
    if (doc?.contentType === 'application/json') {
      let detail;
      try { detail = JSON.parse(doc.body.textContent).detail; } catch {}
      if (detail) { frame.remove(); setUrl(''); say(detail, true); return; }
    }
    say('Loaded. Click the screen to open it full size.');
  };
  frame.src = path;
  screen.querySelector('.noise').before(frame);
}

form.addEventListener('submit', async (e) => {
  e.preventDefault();
  const { domain, ip, protocol, path } = Object.fromEntries(
    [...new FormData(form)].map(([k, v]) => [k, v.trim()]));
  if (!DOMAIN.test(domain)) return say('Enter a domain like example.com, without https://', true);
  if (!IP.test(ip)) return say('Enter an IPv4 address like 203.0.113.10', true);

  submitBtn.disabled = true;
  setUrl('');
  screen.querySelector('iframe')?.remove();
  screen.classList.add('loading');
  say('Connecting to the server…');
  try {
    const res = await fetch('/api/preview-link', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ domain, ip, protocol: protocol || null, path: path || null }),
    });
    const data = await res.json();
    if (!res.ok) {
      const d = data.detail;
      throw new Error(Array.isArray(d) ? d[0].msg : d || 'Could not create the preview link');
    }
    setUrl(location.origin + data.previewUrl);
    showPreview(data.previewUrl);
  } catch (err) {
    screen.classList.remove('loading');
    say(err.message, true);
  } finally {
    submitBtn.disabled = false;
  }
});

copyBtn.addEventListener('click', () =>
  navigator.clipboard.writeText(url).then(
    () => say('Preview URL copied.'),
    () => say(url)));
openBtn.addEventListener('click', () => window.open(url, '_blank', 'noopener'));
