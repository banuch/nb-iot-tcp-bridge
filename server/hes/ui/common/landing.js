// Wintek HES landing page (/ui/): pick the meter data dashboard or the configuration.
// An old link to the single page (/ui/#/meters/123, /ui/#/devices, ...) goes on to the
// configuration app; an app sends a page it does not have on to the other app.
'use strict';
if (location.hash && location.hash !== '#/') location.replace('config/' + location.hash);

const LANDING_ICONS = {
  meter: 'M13 2 4 14h7l-1 8 9-12h-7z',
  chart: 'M3 3v18h18M7 15l4-4 3 3 5-6',
  settings: 'M9 12a3 3 0 1 0 6 0a3 3 0 1 0 -6 0M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9 7 7M17 17l2.1 2.1M4.9 19.1 7 17M17 7l2.1-2.1',
};
function landingIcon(name) {
  const NS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('class', 'icon lg');
  svg.setAttribute('aria-hidden', 'true');
  const p = document.createElementNS(NS, 'path');
  p.setAttribute('d', LANDING_ICONS[name]);
  svg.append(p);
  return svg;
}
document.addEventListener('DOMContentLoaded', () => {
  const t = localStorage.getItem('hes_theme');
  if (t) document.documentElement.setAttribute('data-theme', t);
  document.getElementById('landing-mark').append(landingIcon('meter'));
  document.querySelectorAll('[data-icon]').forEach(el => el.append(landingIcon(el.dataset.icon)));
});
