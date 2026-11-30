// Efeitos visuais "tech": só decoração, não altera dados nem eventos do sistema. Respeita prefers-reduced-motion.
(() => {
  const calmo = matchMedia('(prefers-reduced-motion: reduce)').matches, $ = s => document.querySelector(s);
  const mk = (id, tag = 'div') => { const e = document.createElement(tag); e.id = id; e.setAttribute('aria-hidden', 'true'); document.body.prepend(e); return e; };
  mk('fx-grid'); const scan = mk('fx-scan');

  // onda de clique nos botões
  document.addEventListener('pointerdown', e => {
    const b = e.target.closest && e.target.closest('.btn'); if (!b || b.disabled) return;
    const r = b.getBoundingClientRect(), d = Math.max(r.width, r.height) * 2, s = document.createElement('span');
    s.className = 'rip'; s.style.cssText = `width:${d}px;height:${d}px;left:${e.clientX - r.left - d / 2}px;top:${e.clientY - r.top - d / 2}px`;
    b.append(s); setTimeout(() => s.remove(), 650);
  });

  // partículas ao curtir / repostar (roda depois do handler que alterna o estado)
  document.addEventListener('click', e => {
    const b = e.target.closest && e.target.closest('[data-like],[data-rt]');
    if (!b || calmo || !b.classList.contains('on')) return;
    const r = b.querySelector('svg').getBoundingClientRect(), cx = r.left + r.width / 2, cy = r.top + r.height / 2, cor = b.dataset.like ? '#ff4d79' : '#00B2FF';
    for (let i = 0; i < 6; i++) {
      const p = document.createElement('i'), a = (Math.PI * 2 * i) / 6 + Math.random() * .5, k = 22 + Math.random() * 18;
      p.className = 'fx-p'; p.style.cssText = `left:${cx}px;top:${cy}px;background:${cor}`; document.body.append(p);
      p.animate([{ transform: 'translate(-50%,-50%) scale(1)', opacity: 1 }, { transform: `translate(calc(-50% + ${Math.cos(a) * k}px),calc(-50% + ${Math.sin(a) * k}px)) scale(.2)`, opacity: 0 }], { duration: 560, easing: 'cubic-bezier(.2,.8,.3,1)' }).onfinish = () => p.remove();
    }
  }, true);

  // a cada troca de página: linha de varredura "decodificando" e contadores subindo
  // a cada troca de página: linha de varredura e contadores subindo (um único rAF compartilhado)
  const fila = new Set(); let raf = 0;
  const tick = t => {
    fila.forEach(c => { const p = Math.min(1, (t - c.t0) / 700); c.el.textContent = p < 1 ? Math.round(c.n * (1 - Math.pow(1 - p, 3))) : c.n; if (p >= 1) fila.delete(c); });
    raf = fila.size ? requestAnimationFrame(tick) : 0;
  };
  const conta = el => {
    const n = +el.textContent.trim(); if (!Number.isInteger(n) || n <= 0) return;
    el.textContent = '0'; fila.add({ el, n, t0: performance.now() }); if (!raf) raf = requestAnimationFrame(tick);
  };
  document.addEventListener('visibilitychange', () => document.documentElement.classList.toggle('pausa', document.hidden));
  const v = $('#view');
  if (v && !calmo) new MutationObserver(() => {
    scan.classList.remove('go'); void scan.offsetWidth; scan.classList.add('go');
    v.querySelectorAll('.kpi b').forEach(conta);
  }).observe(v, { childList: true });
})();
