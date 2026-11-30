// Tela de login / primeiro acesso (era um <script> inline no login.html; separado para permitir CSP sem 'unsafe-inline').
const el = id => document.getElementById(id);
const msg = (t, ok) => { el('msg').textContent = t || ''; el('msg').className = 'msg' + (ok ? ' ok' : ''); };

async function iniciar() {
  msg(''); el('retry').hidden = true; el('carregando').hidden = false;
  el('f-login').hidden = el('f-setup').hidden = true;
  try {
    try { await req(EP.eu); location.replace('index.html'); return; } catch (e) { if (e.status !== 401) throw e; }
    const { configurado } = await req(EP.estado);
    el('carregando').hidden = true;
    el(configurado ? 'f-login' : 'f-setup').hidden = false;
    el(configurado ? 'l-email' : 's-nome').focus();
  } catch (e) {
    el('carregando').hidden = true; el('retry').hidden = false; msg(e.message);
  }
}

async function enviar(ev, caminho, corpo) {
  ev.preventDefault();
  const b = ev.target.querySelector('button[type=submit]');
  b.disabled = true; b.classList.add('load'); msg('');
  try {
    await post(caminho, corpo);                 // o servidor grava o cookie de sessão (HttpOnly)
    location.replace('index.html');
  } catch (e) {
    msg(e.message); b.disabled = false; b.classList.remove('load');
    const c = document.querySelector('.login-card'); c.classList.remove('shake'); void c.offsetWidth; c.classList.add('shake');
  }
}

el('f-login').onsubmit = ev => enviar(ev, EP.login, { email: el('l-email').value, senha: el('l-senha').value });
el('f-setup').onsubmit = ev => {
  if (el('s-senha').value !== el('s-conf').value) { ev.preventDefault(); msg('As senhas não coincidem.'); return; }
  enviar(ev, EP.setup, { nome: el('s-nome').value, email: el('s-email').value, senha: el('s-senha').value });
};
document.querySelectorAll('input[type=password]').forEach(i => {
  const w = document.createElement('div'), b = document.createElement('button');
  w.className = 'pw'; b.type = 'button'; b.className = 'pwt'; b.textContent = 'Mostrar'; b.setAttribute('aria-label', 'Mostrar senha');
  i.replaceWith(w); w.append(i, b);
  b.onclick = () => { const v = i.type === 'password'; i.type = v ? 'text' : 'password'; b.textContent = v ? 'Ocultar' : 'Mostrar'; b.setAttribute('aria-label', v ? 'Ocultar senha' : 'Mostrar senha'); };
});
el('retry').onclick = iniciar;
iniciar();
