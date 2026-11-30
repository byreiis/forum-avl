"""Backup administrativo: exportação (JSON/CSV), validação, prévia, restauração transacional e histórico.

Regras de segurança
* Só administradores (`@perfis('admin')`, aplicado centralmente em auth._guarda).
* O backup NUNCA contém: hash de senha (`usuarios.senha`), sessões/tokens CSRF, limitador de requisições, `meta`,
  variáveis de ambiente (SECRET_KEY, token do Turso) nem as tabelas internas de backup. Na restauração, quem já existe
  (mesmo id + e-mail) mantém a senha atual; usuários que não existem mais ficam com senha inválida até um admin
  redefini-la em Usuários.
* A restauração roda em UMA transação (`db.batch`): a cópia de segurança, a troca dos registros e o histórico entram
  juntos ou nenhum deles é gravado. A prévia devolve um token (HMAC, 15 min) amarrado ao conteúdo analisado: só
  esse mesmo arquivo pode ser confirmado.
* `logs` é exportado, mas NÃO é substituído ao restaurar (o histórico de auditoria não pode ser reescrito).
"""
import csv
import hashlib
import hmac
import io
import json
import secrets
import time
import zipfile
from datetime import datetime, timezone

from flask import Blueprint, Response, current_app, g, jsonify, request

from forum.auth import perfis
from forum.db import DbError
from forum.repo import SCHEMA_VERSAO, agora

bp = Blueprint('backup', __name__, url_prefix='/api/admin/backup')

FORMATO = 1
APP = 'forum-avl'
LIMITE_BODY = 4 * 1024 * 1024          # a Vercel recusa corpos acima de ~4,5 MB
LIMITE_LINHAS = 200_000
VALIDADE_TOKEN = 900                   # s
MANTER_SEGURANCA = 5                   # quantas cópias de segurança automáticas guardar
# ordem de gravação (só organização: o esquema não declara chaves estrangeiras)
SUBSTITUIVEIS = ['usuarios', 'tags', 'topicos', 'respostas', 'membros', 'palavras_restritas', 'moderacao',
                 'notificacoes', 'grupos', 'grupo_membros', 'grupo_mensagens', 'grupo_leituras', 'curtidas',
                 'reposts', 'rotacoes']
SOMENTE_EXPORTA = ['logs']
EXPORTAVEIS = SUBSTITUIVEIS + SOMENTE_EXPORTA
INTERNAS = {'sessoes', 'limites', 'meta', 'backup_historico', 'backups_seguranca'}
COLUNAS_SECRETAS = {'usuarios': {'senha'}}
UNICOS = {'usuarios': ['email'], 'tags': ['key'], 'membros': ['nome'], 'palavras_restritas': ['palavra'],
          'grupos': ['nome'], 'notificacoes': ['resposta_id']}
DOMINIOS = {('usuarios', 'perfil'): ('admin', 'professor', 'aluno'), ('usuarios', 'status'): ('ativo', 'bloqueado'),
            ('grupo_mensagens', 'tipo'): ('texto', 'imagem', 'audio'),
            ('curtidas', 'alvo_tipo'): ('topico', 'resposta'), ('moderacao', 'tipo'): ('topico', 'resposta')}
# (tabela, coluna, tabela_pai, coluna_pai, grave?)  grave => erro que bloqueia; senão => aviso
RELACOES = [
    ('topicos', 'autor_id', 'usuarios', 'id', False), ('respostas', 'topico_id', 'topicos', 'id', True),
    ('respostas', 'autor_id', 'usuarios', 'id', False), ('respostas', 'parent_id', 'respostas', 'id', True),
    ('notificacoes', 'usuario_id', 'usuarios', 'id', True), ('notificacoes', 'resposta_id', 'respostas', 'id', True),
    ('notificacoes', 'topico_id', 'topicos', 'id', True), ('grupos', 'responsavel_id', 'usuarios', 'id', False),
    ('grupo_membros', 'grupo_id', 'grupos', 'id', True), ('grupo_membros', 'usuario_id', 'usuarios', 'id', True),
    ('grupo_mensagens', 'grupo_id', 'grupos', 'id', True), ('grupo_mensagens', 'autor_id', 'usuarios', 'id', False),
    ('grupo_leituras', 'grupo_id', 'grupos', 'id', True), ('grupo_leituras', 'usuario_id', 'usuarios', 'id', True),
    ('curtidas', 'usuario_id', 'usuarios', 'id', True), ('reposts', 'usuario_id', 'usuarios', 'id', True),
    ('reposts', 'topico_id', 'topicos', 'id', True),
]


def R():
    return current_app.extensions['repo']


def D():
    return R().db


def _quem():
    return g.usuario['email']


def _erro(msg, codigo=400):
    return jsonify(erro=msg), codigo


def _historico(acao, resultado, detalhes=''):
    return ('INSERT INTO backup_historico(data, admin, acao, resultado, detalhes) VALUES(?,?,?,?,?)',
            (agora(), _quem(), acao, resultado, str(detalhes)[:500]))


def _registrar(acao, resultado, detalhes=''):
    try:
        D().batch([_historico(acao, resultado, detalhes), R().sql_log(_quem(), 'backup: ' + acao, resultado)])
    except DbError:                      # o histórico nunca pode derrubar a operação principal
        current_app.logger.error('Falha ao gravar o histórico de backup (%s)', acao)


# ---------------------------------------------------------------- esquema
def _esquema(tabela):
    return [{'nome': r['name'], 'tipo': (r['type'] or '').upper(), 'obrigatoria': bool(r['notnull']),
             'padrao': r['dflt_value'], 'pk': r['pk']} for r in D().execute(f'PRAGMA table_info({tabela})').rows]


def _colunas_backup(tabela, esq):
    return [c['nome'] for c in esq if c['nome'] not in COLUNAS_SECRETAS.get(tabela, ())]


def _canonico(tabelas):
    return json.dumps(tabelas, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def _checksum(tabelas):
    return hashlib.sha256(_canonico(tabelas).encode('utf-8')).hexdigest()


# ---------------------------------------------------------------- exportação
def montar_backup():
    """Lê todas as tabelas exportáveis. `tabelas` é {nome: [linhas]} sem nenhuma coluna secreta."""
    tabelas, esquemas = {}, {}
    for t in EXPORTAVEIS:
        esq = _esquema(t)
        esquemas[t] = esq
        cols = _colunas_backup(t, esq)
        tabelas[t] = D().execute(f"SELECT {', '.join(cols)} FROM {t} ORDER BY rowid").rows
    meta = {'app': APP, 'formato': FORMATO, 'esquema': SCHEMA_VERSAO, 'gerado_em': agora(), 'gerado_por': _quem(),
            'contagens': {t: len(v) for t, v in tabelas.items()}, 'checksum': _checksum(tabelas),
            'aviso': 'Senhas, sessões e credenciais não fazem parte deste arquivo.'}
    return {'meta': meta, 'tabelas': tabelas}


def _guarda_segredos(texto):
    """Última barreira: se algum segredo de configuração aparecer no conteúdo, o arquivo não sai."""
    cfg = current_app.config
    for k in ('SECRET_KEY', 'TURSO_AUTH_TOKEN'):
        v = cfg.get(k)
        if v and len(str(v)) >= 8 and str(v) in texto:
            return False
    return True


def _celula_csv(v):
    if v is None:
        return ''
    if isinstance(v, str) and v[:1] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + v                    # evita fórmula ao abrir no Excel/Sheets (o CSV não serve para restaurar)
    return v


def _zip_csv(b):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for t, linhas in b['tabelas'].items():
            saida = io.StringIO(newline='')
            cols = list(linhas[0].keys()) if linhas else _colunas_backup(t, _esquema(t))
            w = csv.writer(saida)
            w.writerow(cols)
            for l in linhas:
                w.writerow([_celula_csv(l.get(c)) for c in cols])
            z.writestr(f'{t}.csv', '\ufeff' + saida.getvalue())
        z.writestr('meta.json', json.dumps(b['meta'], ensure_ascii=False, indent=2))
        z.writestr('LEIA-ME.txt', 'Exportação em CSV para consulta e planilhas (valores vazios = NULL).\n'
                                  'Para restaurar dados use a exportação em JSON, na área Backup do painel.\n')
    return buf.getvalue()


def _nome_arquivo(ext):
    return 'forum-avl-backup-' + datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S') + '.' + ext


@bp.get('/exportar')
@perfis('admin')
def exportar():
    formato = (request.args.get('formato') or 'json').lower()
    if formato not in ('json', 'csv'):
        return _erro('Formato inválido. Use json ou csv.')
    b = montar_backup()
    if formato == 'json':
        corpo, mime = json.dumps(b, ensure_ascii=False).encode('utf-8'), 'application/json'
    else:
        corpo, mime = _zip_csv(b), 'application/zip'
    if not _guarda_segredos(corpo.decode('latin-1') if formato == 'csv' else corpo.decode('utf-8')):
        _registrar('exportar ' + formato, 'bloqueado', 'credencial detectada no conteúdo')
        return _erro('Exportação bloqueada: o conteúdo continha uma credencial do sistema.', 500)
    _registrar('exportar ' + formato, 'ok', f"{sum(b['meta']['contagens'].values())} registros")
    return Response(corpo, mimetype=mime, headers={
        'Content-Disposition': f'attachment; filename="{_nome_arquivo("json" if formato == "json" else "zip")}"',
        'Cache-Control': 'no-store'})


# ---------------------------------------------------------------- validação
class _Relatorio:
    def __init__(self):
        self.erros, self.avisos = [], []

    def erro(self, m):
        self.erros.append(m)

    def aviso(self, m):
        self.avisos.append(m)

    @staticmethod
    def _cortar(lista, n=40):
        return lista[:n] + ([f'… e mais {len(lista) - n} ocorrência(s).'] if len(lista) > n else [])

    def saida(self):
        return {'erros': self._cortar(self.erros), 'avisos': self._cortar(self.avisos)}


def _tipo_ok(coluna, v):
    if v is None:
        return True
    t = coluna['tipo']
    if 'INT' in t:
        return isinstance(v, int) and not isinstance(v, bool)
    if t in ('REAL', 'FLOAT', 'DOUBLE', 'NUMERIC'):
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    return isinstance(v, str)


def validar(backup, uid_admin):
    """Valida estrutura, tipos, chaves, relacionamentos e regras de acesso. Não grava nada.
    Devolve (relatório, tabelas_limpas, resumo)."""
    rel = _Relatorio()
    if not isinstance(backup, dict) or not isinstance(backup.get('meta'), dict) or not isinstance(backup.get('tabelas'), dict):
        rel.erro('Arquivo inválido: esperado um JSON gerado pela exportação (com "meta" e "tabelas").')
        return rel, {}, {}
    meta, tabelas = backup['meta'], backup['tabelas']
    if meta.get('app') != APP:
        rel.erro('Este arquivo não é um backup do Fórum AVL.')
    if meta.get('formato') != FORMATO:
        rel.erro(f'Versão de formato não suportada ({meta.get("formato")!r}); esperado {FORMATO}.')
    if rel.erros:
        return rel, {}, {}
    if meta.get('esquema') != SCHEMA_VERSAO:
        rel.aviso(f'Backup gerado com o esquema {meta.get("esquema")}; o atual é {SCHEMA_VERSAO}. As colunas foram conferidas uma a uma.')
    for nome in tabelas:
        if nome in EXPORTAVEIS and nome not in SUBSTITUIVEIS:
            rel.aviso(f'A tabela "{nome}" é histórico de auditoria e não será substituída.')
        elif nome not in EXPORTAVEIS:
            rel.aviso(f'Tabela "{nome}" ignorada ({"interna/sensível" if nome in INTERNAS else "desconhecida"}).')

    limpas, total = {}, 0
    for t in SUBSTITUIVEIS:
        linhas = tabelas.get(t)
        if not isinstance(linhas, list):
            rel.erro(f'Tabela "{t}" ausente ou inválida no arquivo (restaurar apagaria todos os registros dela).')
            continue
        total += len(linhas)
        esq = _esquema(t)
        por_nome = {c['nome']: c for c in esq}
        permitidas = set(_colunas_backup(t, esq))
        secretas = COLUNAS_SECRETAS.get(t, set())
        pks = [c['nome'] for c in esq if c['pk']]
        vistos_pk, vistos_un, saida = set(), {c: set() for c in UNICOS.get(t, [])}, []
        ignorou_secreta = False
        for i, l in enumerate(linhas, start=1):
            if not isinstance(l, dict):
                rel.erro(f'{t}[{i}]: linha inválida (esperado objeto).')
                continue
            l = dict(l)
            for s in secretas & set(l):
                del l[s]                  # nunca aceitamos hash de senha vindo de arquivo
                ignorou_secreta = True
            desconhecidas = set(l) - permitidas
            if desconhecidas:
                rel.erro(f'{t}[{i}]: coluna(s) desconhecida(s): {", ".join(sorted(map(str, desconhecidas)))}.')
                continue
            ok = True
            for c in esq:
                n = c['nome']
                if n in secretas:
                    continue
                v = l.get(n)
                if n in l and not _tipo_ok(c, v):
                    rel.erro(f'{t}[{i}].{n}: tipo inválido ({type(v).__name__}).')
                    ok = False
                if v is None and (c['obrigatoria'] or c['pk']) and not (n not in l and c['padrao'] is not None):
                    rel.erro(f'{t}[{i}].{n}: valor obrigatório ausente.')
                    ok = False
            if not ok:
                continue
            for (tab, col), validos in DOMINIOS.items():
                if tab == t and l.get(col) is not None and l.get(col) not in validos:
                    rel.erro(f'{t}[{i}].{col}: valor "{l.get(col)}" não permitido.')
                    ok = False
            chave = tuple(l.get(c) for c in pks)
            if pks and chave in vistos_pk:
                rel.erro(f'{t}[{i}]: chave primária duplicada {chave}.')
                ok = False
            vistos_pk.add(chave)
            for c in UNICOS.get(t, []):
                v = l.get(c)
                v = v.lower() if isinstance(v, str) and c == 'email' else v
                if v is not None and v in vistos_un[c]:
                    rel.erro(f'{t}[{i}].{c}: valor duplicado "{str(v)[:60]}".')
                    ok = False
                vistos_un[c].add(v)
            if ok:
                saida.append(l)
        if ignorou_secreta:
            rel.aviso('Senhas presentes no arquivo foram ignoradas por segurança.')
        limpas[t] = saida
    if total > LIMITE_LINHAS:
        rel.erro(f'Arquivo grande demais ({total} registros; máximo {LIMITE_LINHAS}).')
    if rel.erros:
        return rel, limpas, {}

    ids = {t: {l.get('id') for l in limpas[t]} for t in ('usuarios', 'topicos', 'respostas', 'grupos')}
    for tab, col, pai, col_pai, grave in RELACOES:
        alvo = ids[pai]
        orfas = [l for l in limpas[tab] if l.get(col) is not None and l[col] not in alvo]
        if orfas:
            (rel.erro if grave else rel.aviso)(
                f'{tab}.{col}: {len(orfas)} registro(s) apontam para {pai} inexistente (ex.: {tab} #{orfas[0].get("id", orfas[0].get(col))}).')
    for tab in ('curtidas', 'moderacao'):
        for l in limpas[tab]:
            alvo_id = l.get('alvo_id') if tab == 'curtidas' else l.get('item_id')
            tipo = l.get('alvo_tipo') if tab == 'curtidas' else l.get('tipo')
            if alvo_id not in ids['topicos' if tipo == 'topico' else 'respostas']:
                rel.aviso(f'{tab}: referência a {tipo} #{alvo_id} que não existe no arquivo.')
                break
    usuarios = limpas['usuarios']
    if sum(1 for u in usuarios if u.get('principal') == 1) > 1:
        rel.erro('usuarios: mais de um administrador principal.')
    admins = [u for u in usuarios if u.get('perfil') == 'admin' and u.get('status', 'ativo') == 'ativo']
    if not admins:
        rel.erro('O backup não tem nenhum administrador ativo: a restauração bloquearia o acesso ao painel.')
    eu = next((u for u in usuarios if u.get('id') == uid_admin), None)
    if not eu or eu.get('perfil') != 'admin' or eu.get('status', 'ativo') != 'ativo':
        rel.erro('Sua conta de administrador não existe (ativa) no backup; a restauração a desconectaria.')

    atuais = {r['id']: r['email'] for r in D().execute('SELECT id, email FROM usuarios').rows}
    sem_senha = sum(1 for u in usuarios if atuais.get(u.get('id')) != u.get('email'))
    if sem_senha:
        rel.aviso(f'{sem_senha} usuário(s) do backup não existem hoje (ou mudaram de e-mail): ficarão sem senha válida '
                  'até um administrador redefinir em Usuários.')
    if meta.get('checksum') and meta['checksum'] != _checksum(tabelas):
        rel.aviso('O checksum do arquivo não confere: ele foi alterado depois de exportado.')
    resumo = {'tabelas': {t: {'backup': len(limpas.get(t, [])),
                              'atual': D().execute(f'SELECT COUNT(*) AS n FROM {t}').rows[0]['n']} for t in SUBSTITUIVEIS},
              'usuarios_sem_senha': sem_senha, 'gerado_em': meta.get('gerado_em'), 'gerado_por': meta.get('gerado_por')}
    return rel, limpas, resumo


# ---------------------------------------------------------------- token da prévia
def _token(checksum, uid, exp):
    chave = str(current_app.config['SECRET_KEY']).encode()
    return f'{exp}.' + hmac.new(chave, f'backup|{checksum}|{uid}|{exp}'.encode(), hashlib.sha256).hexdigest()


def _token_ok(token, checksum, uid):
    try:
        exp = int(str(token).split('.', 1)[0])
    except (ValueError, TypeError):
        return False
    return exp >= time.time() and hmac.compare_digest(str(token), _token(checksum, uid, exp))


def _ler_corpo():
    request.max_content_length = LIMITE_BODY
    d = request.get_json(silent=True)
    return d if isinstance(d, dict) else {}


@bp.post('/previa')
@perfis('admin')
def previa():
    b = _ler_corpo().get('backup')
    rel, limpas, resumo = validar(b, g.usuario['id'])
    out = {'ok': not rel.erros, **rel.saida(), **resumo}
    if not rel.erros:
        exp = int(time.time()) + VALIDADE_TOKEN
        out['token'] = _token(_checksum(limpas), g.usuario['id'], exp)
    _registrar('prévia de importação', 'ok' if not rel.erros else f'inválido ({len(rel.erros)} erro(s))',
               f'{sum(v["backup"] for v in resumo["tabelas"].values())} registros no arquivo' if resumo else '')
    return jsonify(out)


# ---------------------------------------------------------------- restauração
def _inserts(tabela, linhas, extra=None):
    """INSERTs em blocos, agrupando só linhas CONSECUTIVAS com as mesmas colunas (preserva a ordem de inserção,
    que é a ordem usada para reconstruir a AVL a partir das tags)."""
    stmts, i = [], 0
    while i < len(linhas):
        chaves = tuple(linhas[i].keys())
        grupo = []
        while i < len(linhas) and tuple(linhas[i].keys()) == chaves and len(grupo) < 40:
            grupo.append(linhas[i])
            i += 1
        marcas = '(' + ','.join('?' * len(chaves)) + ')'
        params = [l[c] for l in grupo for c in chaves]
        stmts.append((f"INSERT INTO {tabela}({','.join(chaves)}) VALUES {','.join([marcas] * len(grupo))}", params))
    return stmts


@bp.post('/restaurar')
@perfis('admin')
def restaurar():
    d = _ler_corpo()
    if d.get('confirmar') is not True:
        return _erro('Confirmação ausente.')
    rel, limpas, resumo = validar(d.get('backup'), g.usuario['id'])
    if rel.erros:
        _registrar('restaurar', 'recusado', f'{len(rel.erros)} erro(s) de validação')
        return jsonify(erro='O backup não passou na validação.', **rel.saida()), 422
    if not _token_ok(d.get('token'), _checksum(limpas), g.usuario['id']):
        _registrar('restaurar', 'recusado', 'prévia ausente, expirada ou de outro arquivo')
        return _erro('Gere a prévia deste mesmo arquivo antes de confirmar (a prévia vale por 15 minutos).', 409)

    atual = montar_backup()                                   # cópia de segurança (sem senhas)
    texto = json.dumps(atual, ensure_ascii=False)
    atuais = {r['id']: (r['email'], r['senha']) for r in D().execute('SELECT id, email, senha FROM usuarios').rows}
    usuarios = []
    for u in limpas['usuarios']:
        u = dict(u)
        email, senha = atuais.get(u.get('id'), (None, None))
        u['senha'] = senha if email == u.get('email') else '!' + secrets.token_hex(16)   # '!…' nunca valida no login
        usuarios.append(u)
    limpas['usuarios'] = usuarios

    n = sum(len(limpas[t]) for t in SUBSTITUIVEIS)
    stmts = [('INSERT INTO backups_seguranca(criado_em, criado_por, motivo, tamanho, checksum, conteudo) VALUES(?,?,?,?,?,?)',
              (agora(), _quem(), 'antes de restaurar backup', len(texto.encode('utf-8')), atual['meta']['checksum'], texto))]
    stmts += [(f'DELETE FROM {t}', ()) for t in SUBSTITUIVEIS]
    for t in SUBSTITUIVEIS:
        stmts += _inserts(t, limpas[t])
    stmts += [('DELETE FROM backups_seguranca WHERE id NOT IN (SELECT id FROM backups_seguranca ORDER BY id DESC LIMIT ?)',
               (MANTER_SEGURANCA,)),
              _historico('restaurar', 'ok', f'{n} registros restaurados; cópia de segurança criada'),
              R().sql_log(_quem(), 'backup: restaurar', 'ok')]
    try:
        D().batch(stmts)                                       # tudo ou nada
    except DbError as e:
        current_app.logger.error('Falha ao restaurar backup: %s', e)
        _registrar('restaurar', 'falhou', 'nenhuma alteração foi gravada (transação desfeita)')
        return _erro('A restauração falhou e nada foi alterado. Os dados continuam como estavam.', 500)
    return jsonify(ok=True, registros=n, usuarios_sem_senha=resumo['usuarios_sem_senha'])


# ---------------------------------------------------------------- histórico e cópias de segurança
@bp.get('/historico')
@perfis('admin')
def historico():
    return jsonify(D().execute('SELECT id, data, admin, acao, resultado, detalhes FROM backup_historico '
                               'ORDER BY id DESC LIMIT 100').rows)


@bp.get('/seguranca')
@perfis('admin')
def listar_seguranca():
    return jsonify(D().execute('SELECT id, criado_em, criado_por, motivo, tamanho FROM backups_seguranca '
                               'ORDER BY id DESC').rows)


@bp.get('/seguranca/<int:bid>/baixar')
@perfis('admin')
def baixar_seguranca(bid):
    rows = D().execute('SELECT conteudo FROM backups_seguranca WHERE id=?', (bid,)).rows
    if not rows:
        return _erro('Cópia de segurança não encontrada.', 404)
    _registrar('baixar cópia de segurança', 'ok', f'#{bid}')
    return Response(rows[0]['conteudo'], mimetype='application/json', headers={
        'Content-Disposition': f'attachment; filename="{_nome_arquivo("json").replace("backup", "seguranca")}"',
        'Cache-Control': 'no-store'})
