"""Rotas do fórum. Só /api/health é pública; todas as demais exigem sessão (ver auth.py) e algumas restringem
o perfil com @perfis:

  qualquer perfil logado : ler tags/tópicos/membros, autocomplete, criar dúvida
  admin + professor      : criar tag, árvore AVL, rotações, dashboard, teste de carga
  admin                  : remover tag, logs (e gestão de usuários em usuarios.py)
"""
import time

from flask import Blueprint, current_app, g, jsonify, request

from forum.auth import perfis
from forum.db import DbError
from forum.repo import agora
from forum.service import Conflito, ErroValidacao

bp = Blueprint('api', __name__, url_prefix='/api')


def _svc():
    return current_app.extensions['servico']


def _repo():
    return current_app.extensions['repo']


def _quem():
    return g.usuario['email']


@bp.get('/health')
def health():
    """Testa a conexão com o banco (SQLite local ou Turso) e a existência das tabelas."""
    try:
        info = _repo().saude()
    except DbError as e:
        return jsonify(status='erro', db={'conectado': False, 'erro': str(e)[:200]}), 503
    info['conectado'] = True
    ok = info['esquema_ok']
    return jsonify(status='ok' if ok else 'esquema_pendente', db=info), 200 if ok else 503


# ---------------------------------------------------------------- tags
@bp.get('/tags')
def listar_tags():
    return jsonify(_svc().listar_tags())


@bp.get('/tags/autocomplete')
def autocompletar():
    q = request.args.get('q', '')
    try:
        limite = max(1, min(int(request.args.get('limit', 8)), 20))
    except ValueError:
        limite = 8
    return jsonify(_svc().autocompletar(q, limite))


@bp.post('/tags')
@perfis('admin', 'professor')
def criar_tag():
    d = request.get_json(silent=True) or {}
    try:
        tag, rot = _svc().criar_tag(d.get('nome') or d.get('tag'), d.get('descricao', ''))
    except ErroValidacao as e:
        return jsonify(erro=str(e)), 400
    except Conflito as e:
        return jsonify(erro=str(e)), 409
    _repo().registrar_log(_quem(), f"criar tag '{tag['display_name']}'", f'ok ({len(rot)} rotação(ões))')
    return jsonify(tag=tag, rotacoes=rot), 201


@bp.patch('/tags/<path:nome>')
@perfis('admin')
def editar_tag(nome):
    d=request.get_json(silent=True) or {}; novo=str(d.get('nome',nome)).strip(); desc=str(d.get('descricao','')).strip()[:200]
    try: resultado=_svc().editar_tag(nome,novo,desc)
    except ErroValidacao as e:return jsonify(erro=str(e)),400
    except Conflito as e:return jsonify(erro=str(e)),409
    if not resultado:return jsonify(erro='Tag não encontrada.'),404
    tag,rot=resultado
    _repo().registrar_log(_quem(),f"editar tag '{nome}' para '{novo}'",f'ok ({len(rot)} rotação(ões))')
    return jsonify(tag=tag,rotacoes=rot)

@bp.delete('/tags/<path:nome>')
@perfis('admin')
def remover_tag(nome):
    tag=_svc().buscar_tag(nome)
    if tag and tag['usage_count'] > 0:
        return jsonify(erro='Esta tag já está sendo utilizada e não pode ser removida.'), 409
    if not _svc().remover_tag(nome):
        return jsonify(erro='Tag não encontrada.'), 404
    _repo().registrar_log(_quem(), f"remover tag '{nome}'", 'ok')
    return jsonify(ok=True)


# ---------------------------------------------------------------- curtidas e reposts
_TOPICO_PUBLICO = "SELECT 1 FROM topicos WHERE id=? AND oculto=0 AND status_moderacao='aprovado'"
_RESPOSTA_PUBLICA = "SELECT 1 FROM respostas WHERE id=? AND status='publicada'"


def _alternar(tabela, tipo, alvo_id, existe_sql, chaves, erro):
    """Alterna curtida/repost numa única transação (confere o alvo, remove ou insere e devolve o total)."""
    existe, total, marcado = _repo().alternar(tabela, g.usuario['id'], tipo, alvo_id, existe_sql)
    if not existe:
        return jsonify(erro=erro), 404
    return jsonify({chaves[0]: total, chaves[1]: marcado})


@bp.post('/topicos/<int:tid>/repostar')
def repostar_topico(tid):
    return _alternar('reposts', 'topico', tid, _TOPICO_PUBLICO, ('reposts', 'repostou'), 'Tópico não encontrado.')


@bp.post('/topicos/<int:tid>/curtir')
def curtir_topico(tid):
    return _alternar('curtidas', 'topico', tid, _TOPICO_PUBLICO, ('curtidas', 'curtiu'), 'Tópico não encontrado.')


@bp.post('/respostas/<int:rid>/curtir')
def curtir_resposta(rid):
    return _alternar('curtidas', 'resposta', rid, _RESPOSTA_PUBLICA, ('curtidas', 'curtiu'), 'Resposta não encontrada.')


# ---------------------------------------------------------------- tópicos
@bp.get('/topicos')
def listar_topicos():
    # curtidas, reposts e foto do autor vêm no mesmo SELECT: uma ida ao banco para o feed inteiro
    return jsonify(_repo().feed(g.usuario['id']))


@bp.get('/topicos/<int:tid>')
def obter_topico(tid):
    """Uma dúvida publicada (usado ao abrir uma notificação, sem baixar o feed inteiro)."""
    t = _repo().feed(g.usuario['id'], tid)
    return jsonify(t[0]) if t else (jsonify(erro='Tópico não encontrado.'), 404)


@bp.post('/topicos')
def criar_topico():
    repo, chave = _repo(), f"u{g.usuario['id']}"
    d = request.get_json(silent=True) or {}
    # 1 ida ao banco: confere o limite, registra a tentativa (só se ainda não bloqueou, como antes), lê as
    # palavras restritas e as tags (para a AVL)
    sql_n, params_n = repo.sql_contar_limite('post', chave, 60)
    cont, _, _, pal, tags = repo.db.batch([
        (sql_n, params_n),
        ('DELETE FROM limites WHERE ts<?', (time.time() - 3600,)),
        (f'INSERT INTO limites(chave, ts) SELECT ?, ? WHERE ({sql_n}) < 20', (f'post:{chave}', time.time(), *params_n)),
        repo.SQL_PALAVRAS_ATIVAS, (repo.SQL_TAGS, ())])
    if cont.rows[0]['n'] >= 20:
        return jsonify(erro='Muitas dúvidas em pouco tempo. Aguarde um minuto.'), 429
    # palavras restritas são checadas ANTES de gravar: a dúvida já nasce oculta e na fila de moderação
    palavras = repo.palavras_no_texto(pal.rows, f"{d.get('titulo') or ''} {d.get('descricao') or ''}")
    titulo_log = ' '.join(str(d.get('titulo') or '').split())

    def log(nos):        # vai na mesma transação do tópico
        return [repo.sql_log(_quem(), f"nova dúvida '{titulo_log}'",
                             'encaminhada à moderação' if palavras else f'ok ({len(nos)} tag(s))')]
    try:
        # o autor vem SEMPRE da sessão (o campo "autor" enviado pelo cliente é ignorado)
        t = _svc().criar_topico(d.get('titulo'), d.get('descricao'), g.usuario['nome'], d.get('tags'),
                                autor_id=g.usuario['id'],
                                motivo_moderacao=('Palavras restritas: ' + ', '.join(palavras)) if palavras else None,
                                linhas_tags=tags.rows, extras=log)
    except ErroValidacao as e:
        return jsonify(erro=str(e)), 400
    return jsonify(t), 201


# ---------------------------------------------------------------- membros
@bp.get('/membros')
def listar_membros():
    return jsonify(_repo().listar_membros())


# ---------------------------------------------------------------- administração
@bp.get('/avl')
@perfis('admin', 'professor')
def avl():
    return jsonify(_svc().snapshot())


@bp.get('/avl/rotacoes')
@perfis('admin', 'professor')
def rotacoes():
    return jsonify(_repo().resumo_rotacoes())


@bp.post('/avl/teste')
@perfis('admin', 'professor')
def teste():
    r = _svc().teste_carga('aula', 20)
    _repo().registrar_log(_quem(), 'teste de carga aula1→aula20',
                          f"ok ({r['resumo']['rotacoes']} rotações, altura {r['resumo']['altura']})")
    return jsonify(r)


@bp.get('/logs')
@perfis('admin')
def logs():
    return jsonify(_repo().listar_logs())


@bp.get('/dashboard')
@perfis('admin')
def dashboard():
    return jsonify(_svc().dashboard())


# ---------------------------------------------------------------- respostas
@bp.get('/topicos/<int:tid>/respostas')
def listar_respostas(tid):
    return jsonify(_repo().respostas_do_topico(tid, g.usuario['id']))


@bp.post('/topicos/<int:tid>/respostas')
def criar_resposta(tid):
    repo = _repo()
    d = request.get_json(silent=True) or {}
    conteudo = str(d.get('conteudo', '')).strip()
    pai = d.get('pai_id')
    pai_ok = pai is None or (isinstance(pai, int) and not isinstance(pai, bool))
    # 1 ida ao banco: tópico publicado? resposta-pai válida? palavras restritas
    stmts = [(_TOPICO_PUBLICO, (tid,)), repo.SQL_PALAVRAS_ATIVAS]
    if pai is not None and pai_ok:
        stmts.append(("SELECT 1 FROM respostas WHERE id=? AND topico_id=? AND status='publicada'", (pai, tid)))
    res = repo.db.batch(stmts)
    if not res[0].rows:
        return jsonify(erro='Tópico não encontrado.'), 404
    if not conteudo or len(conteudo) > 5000:
        return jsonify(erro='A resposta deve ter entre 1 e 5000 caracteres.'), 400
    if pai is not None and (not pai_ok or not res[2].rows):
        return jsonify(erro='Resposta original não encontrada.'), 404
    # palavras restritas checadas ANTES de gravar; resposta + contador + notificação (ou + fila de moderação)
    # numa transação só
    palavras = repo.palavras_no_texto(res[1].rows, conteudo)
    status, t = ('pendente' if palavras else 'publicada'), agora()
    stmts = [('INSERT INTO respostas(topico_id,autor,conteudo,criado_em,autor_id,parent_id,status) VALUES(?,?,?,?,?,?,?)',
              (tid, g.usuario['nome'], conteudo, t, g.usuario['id'], pai, status))]
    if palavras:
        stmts.append(("INSERT INTO moderacao(tipo,item_id,motivo,criado_em) VALUES('resposta',last_insert_rowid(),?,?)",
                      ('Palavras restritas: ' + ', '.join(palavras), t)))
    else:   # UPDATE não altera last_insert_rowid(): a notificação ainda enxerga o id da resposta
        stmts += [('UPDATE topicos SET respostas=respostas+1 WHERE id=?', (tid,)), repo.sql_notificar_resposta()]
    rid = repo.db.batch(stmts)[0].last_id
    return jsonify(id=rid, topico_id=tid, status=status), 201
