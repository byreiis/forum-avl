"""Rotas administrativas incrementais. Todas protegidas no servidor por perfil admin.

Cada ação grava a alteração e o log na MESMA transação (`_gravar`): uma ida ao banco em vez de duas, e o log
nunca fica dizendo que algo aconteceu quando a alteração falhou."""
from flask import Blueprint, current_app, g, jsonify, request

from forum.auth import perfis
from forum.db import DbIntegrityError
from forum.repo import agora

bp = Blueprint('admin', __name__, url_prefix='/api/admin')

_DECREMENTA_RESPOSTAS = ("UPDATE topicos SET respostas=CASE WHEN respostas>0 AND ?='publicada' THEN respostas-1 "
                         "ELSE respostas END WHERE id=?")


def R():
    return current_app.extensions['repo']


def D():
    return R().db


def who():
    return g.usuario['email']


def body():
    return request.get_json(silent=True) or {}


def _log(acao, resultado='ok'):
    return R().sql_log(who(), acao, resultado)


def _gravar(stmt, acao):
    """Executa `stmt` + log numa transação. Devolve o resultado do comando principal."""
    return D().batch([stmt, _log(acao)])[0]


def _nao_encontrado(msg):
    return jsonify(erro=msg), 404


# ---------------------------------------------------------------- professores
@bp.get('/professores')
@perfis('admin')
def professores():
    return jsonify(D().execute("SELECT id,nome,email,formacao,especialidade,descricao_profissional,verificado,status "
                               "FROM usuarios WHERE perfil='professor' ORDER BY nome COLLATE NOCASE").rows)


@bp.patch('/professores/<int:uid>')
@perfis('admin')
def editar_professor(uid):
    d = body()
    campos = {k: str(d[k] or '').strip()[:lim]
              for k, lim in [('formacao', 180), ('especialidade', 180), ('descricao_profissional', 2000)] if k in d}
    if not campos:
        return jsonify(erro='Informe ao menos um campo.'), 400
    sets = ', '.join(k + '=?' for k in campos)
    # o log só é gravado se o UPDATE alterou alguma linha (changes() do comando anterior)
    r, _ = D().batch([(f"UPDATE usuarios SET {sets} WHERE id=? AND perfil='professor'", (*campos.values(), uid)),
                      ('INSERT INTO logs(data, usuario, acao, resultado) SELECT ?,?,?,? WHERE changes()>0',
                       (agora(), who(), f'editar dados profissionais do professor #{uid}', 'ok'))])
    if not r.rowcount:
        return _nao_encontrado('Professor não encontrado.')
    return jsonify(ok=True)


# ---------------------------------------------------------------- tópicos e respostas
@bp.get('/topicos')
@perfis('admin')
def topicos_admin():
    return jsonify(R().listar_topicos(incluir_ocultos=True))


def _alterar_topico(tid, sql, params, acao):
    r, _ = D().batch([(sql, params),
                      ('INSERT INTO logs(data, usuario, acao, resultado) SELECT ?,?,?,? WHERE changes()>0',
                       (agora(), who(), acao, 'ok'))])
    if not r.rowcount:
        return _nao_encontrado('Tópico não encontrado.')
    return jsonify(ok=True)


@bp.patch('/topicos/<int:tid>')
@perfis('admin')
def editar_topico(tid):
    d = body()
    campos = {k: str(d[k]).strip() for k in ('titulo', 'descricao') if k in d}
    if 'titulo' in campos and not 3 <= len(campos['titulo']) <= 150:
        return jsonify(erro='Título inválido.'), 400
    if not campos:
        return jsonify(erro='Nenhum campo informado.'), 400
    return _alterar_topico(tid, 'UPDATE topicos SET ' + ', '.join(k + '=?' for k in campos) + ' WHERE id=?',
                           (*campos.values(), tid), f'editar tópico #{tid}')


@bp.post('/topicos/<int:tid>/ocultar')
@perfis('admin')
def ocultar_topico(tid):
    return _alterar_topico(tid, 'UPDATE topicos SET oculto=1 WHERE id=?', (tid,), f'ocultar tópico #{tid}')


@bp.post('/topicos/<int:tid>/mostrar')
@perfis('admin')
def mostrar_topico(tid):
    return _alterar_topico(tid, "UPDATE topicos SET oculto=0,status_moderacao='aprovado' WHERE id=?", (tid,),
                           f'reexibir tópico #{tid}')


@bp.delete('/topicos/<int:tid>')
@perfis('admin')
def excluir_topico(tid):
    D().batch(R().sql_limpar_topico(tid) + [('DELETE FROM moderacao WHERE tipo=? AND item_id=?', ('topico', tid)),
                                            ('DELETE FROM topicos WHERE id=?', (tid,)),
                                            _log(f'excluir tópico #{tid}')])
    return jsonify(ok=True)


@bp.get('/respostas')
@perfis('admin')
def respostas():
    return jsonify(D().execute('SELECT * FROM respostas ORDER BY id DESC').rows)


@bp.delete('/respostas/<int:rid>')
@perfis('admin')
def excluir_resposta(rid):
    alvo = D().execute('SELECT topico_id,status FROM respostas WHERE id=?', (rid,)).rows
    if not alvo:
        return _nao_encontrado('Resposta não encontrada.')
    a = alvo[0]
    D().batch([("DELETE FROM curtidas WHERE alvo_tipo='resposta' AND alvo_id=?", (rid,)),
               ('DELETE FROM notificacoes WHERE resposta_id=?', (rid,)),
               ("DELETE FROM moderacao WHERE tipo='resposta' AND item_id=?", (rid,)),
               ('DELETE FROM respostas WHERE id=?', (rid,)),
               (_DECREMENTA_RESPOSTAS, (a['status'], a['topico_id'])),
               _log(f'excluir resposta #{rid}')])
    return jsonify(ok=True)


# ---------------------------------------------------------------- moderação
@bp.get('/moderacao')
@perfis('admin')
def fila_moderacao():
    return jsonify(D().execute(
        "SELECT m.*, CASE m.tipo WHEN 'resposta' THEN (SELECT substr(conteudo,1,300) FROM respostas WHERE id=m.item_id) "
        "ELSE (SELECT titulo FROM topicos WHERE id=m.item_id) END AS conteudo FROM moderacao m ORDER BY m.id DESC").rows)


def _sinalizacao(mid):
    rows = D().execute('SELECT * FROM moderacao WHERE id=?', (mid,)).rows
    if not rows:
        return None, _nao_encontrado('Sinalização não encontrada.')
    if rows[0]['status'] != 'pendente':
        return None, (jsonify(erro='Sinalização já revisada.'), 409)
    return rows[0], None


def _fechar(mid, status):
    """Marca a sinalização como revisada SÓ se ainda estiver pendente (dois admins clicando juntos não
    aplicam a decisão duas vezes)."""
    return ("UPDATE moderacao SET status=?, revisado_em=?, revisado_por=? WHERE id=? AND status='pendente'",
            (status, agora(), who(), mid))


@bp.post('/moderacao/<int:mid>/aprovar')
@perfis('admin')
def aprovar(mid):
    m, err = _sinalizacao(mid)
    if err:
        return err
    item = m['item_id']
    stmts = [_fechar(mid, 'aprovado')]
    if m['tipo'] == 'topico':
        stmts.append(("UPDATE topicos SET status_moderacao='aprovado',oculto=0 WHERE id=? AND changes()>0", (item,)))
    elif m['tipo'] == 'resposta':
        # antes eram até 4 chamadas separadas (sem transação); agora tudo ou nada
        stmts += [("UPDATE respostas SET status='publicada' WHERE id=? AND status='pendente' AND changes()>0", (item,)),
                  ('UPDATE topicos SET respostas=respostas+1 WHERE changes()>0 AND '
                   'id=(SELECT topico_id FROM respostas WHERE id=?)', (item,)),
                  R().sql_notificar_resposta(item)]
    res = D().batch(stmts + [_log(f'aprovar sinalização #{mid}')])
    if not res[0].rowcount:
        return jsonify(erro='Sinalização já revisada.'), 409
    return jsonify(ok=True)


@bp.post('/moderacao/<int:mid>/excluir')
@perfis('admin')
def excluir_sinalizado(mid):
    m, err = _sinalizacao(mid)
    if err:
        return err
    item = m['item_id']
    stmts = [_fechar(mid, 'excluido')]
    if m['tipo'] == 'topico':
        stmts += R().sql_limpar_topico(item) + [('DELETE FROM topicos WHERE id=?', (item,))]
    elif m['tipo'] == 'resposta':   # rejeita sem apagar: o texto fica no histórico, fora da publicação
        alvo = D().execute('SELECT topico_id,status FROM respostas WHERE id=?', (item,)).rows
        if alvo:
            stmts += [("UPDATE respostas SET status='rejeitada' WHERE id=?", (item,)),
                      (_DECREMENTA_RESPOSTAS, (alvo[0]['status'], alvo[0]['topico_id']))]
    res = D().batch(stmts + [_log(f'excluir conteúdo sinalizado #{mid}')])
    if not res[0].rowcount:
        return jsonify(erro='Sinalização já revisada.'), 409
    return jsonify(ok=True)


# ---------------------------------------------------------------- palavras restritas
@bp.get('/palavras-restritas')
@perfis('admin')
def palavras():
    return jsonify(R().palavras())


@bp.post('/palavras-restritas')
@perfis('admin')
def criar_palavra():
    palavra = ' '.join(str(body().get('palavra', '')).split())[:80]
    if not palavra:
        return jsonify(erro='Informe a palavra.'), 400
    try:   # só UNIQUE vira 409: banco fora do ar continua respondendo 503 (antes virava "já cadastrada")
        _gravar(('INSERT INTO palavras_restritas(palavra,criado_em) VALUES(?,?)', (palavra, agora())),
                f'adicionar palavra restrita: {palavra}')
    except DbIntegrityError:
        return jsonify(erro='Palavra já cadastrada.'), 409
    return jsonify(ok=True), 201


@bp.patch('/palavras-restritas/<int:pid>')
@perfis('admin')
def editar_palavra(pid):
    d = body()
    sets, vals = [], []
    if 'palavra' in d:
        sets.append('palavra=?')
        vals.append(' '.join(str(d['palavra']).split())[:80])
    if 'ativo' in d:
        sets.append('ativo=?')
        vals.append(1 if d['ativo'] else 0)
    if not sets:
        return jsonify(erro='Nenhum campo informado.'), 400
    try:
        r = D().execute('UPDATE palavras_restritas SET ' + ','.join(sets) + ' WHERE id=?', (*vals, pid))
    except DbIntegrityError:
        return jsonify(erro='Palavra já cadastrada.'), 409
    if not r.rowcount:
        return _nao_encontrado('Palavra não encontrada.')
    R().registrar_log(who(), f'editar palavra restrita #{pid}', 'ok')
    return jsonify(ok=True)


@bp.delete('/palavras-restritas/<int:pid>')
@perfis('admin')
def excluir_palavra(pid):
    r = D().execute('DELETE FROM palavras_restritas WHERE id=?', (pid,))
    if not r.rowcount:
        return _nao_encontrado('Palavra não encontrada.')
    R().registrar_log(who(), f'remover palavra restrita #{pid}', 'ok')
    return jsonify(ok=True)


# ---------------------------------------------------------------- grupos (visão administrativa)
@bp.get('/grupos')
@perfis('admin')
def grupos():
    return jsonify(D().execute('SELECT g.*, COUNT(gm.usuario_id) membros FROM grupos g LEFT JOIN grupo_membros gm '
                               'ON gm.grupo_id=g.id GROUP BY g.id ORDER BY g.nome').rows)


@bp.post('/grupos')
@perfis('admin')
def criar_grupo():
    d = body()
    nome = ' '.join(str(d.get('nome', '')).split())
    if not nome:
        return jsonify(erro='Informe o nome do grupo.'), 400
    try:
        r = D().execute('INSERT INTO grupos(nome,descricao,criado_em,criado_por,responsavel_id) VALUES(?,?,?,?,?)',
                        (nome, str(d.get('descricao', ''))[:1000], agora(), who(), g.usuario['id']))
    except DbIntegrityError:
        return jsonify(erro='Grupo já existente.'), 409
    R().registrar_log(who(), f'criar grupo #{r.last_id}', 'ok')
    return jsonify(id=r.last_id), 201


@bp.patch('/grupos/<int:gid>')
@perfis('admin')
def editar_grupo(gid):
    d = body()
    fields = {k: str(d[k]).strip() for k in ('nome', 'descricao') if k in d}
    if not fields:
        return jsonify(erro='Nenhum campo informado.'), 400
    try:
        r = D().execute('UPDATE grupos SET ' + ','.join(k + '=?' for k in fields) + ' WHERE id=?',
                        (*fields.values(), gid))
    except DbIntegrityError:
        return jsonify(erro='Já existe grupo com esse nome.'), 409
    if not r.rowcount:
        return _nao_encontrado('Grupo não encontrado.')
    R().registrar_log(who(), f'editar grupo #{gid}', 'ok')
    return jsonify(ok=True)


@bp.delete('/grupos/<int:gid>')
@perfis('admin')
def excluir_grupo(gid):
    D().batch([('DELETE FROM grupo_membros WHERE grupo_id=?', (gid,)), ('DELETE FROM grupo_mensagens WHERE grupo_id=?', (gid,)),
               ('DELETE FROM grupo_leituras WHERE grupo_id=?', (gid,)), ('DELETE FROM grupo_admins WHERE grupo_id=?', (gid,)),
               ('DELETE FROM grupo_solicitacoes WHERE grupo_id=?', (gid,)), ('DELETE FROM grupos WHERE id=?', (gid,)),
               _log(f'excluir grupo #{gid}')])
    return jsonify(ok=True)


@bp.get('/grupos/<int:gid>/membros')
@perfis('admin')
def listar_membros_grupo(gid):
    existe, membros = D().batch([
        ('SELECT 1 FROM grupos WHERE id=?', (gid,)),
        ('SELECT u.id,u.nome,u.email,u.perfil FROM grupo_membros gm JOIN usuarios u ON u.id=gm.usuario_id '
         'WHERE gm.grupo_id=? ORDER BY u.nome', (gid,))])
    if not existe.rows:
        return _nao_encontrado('Grupo não encontrado.')
    return jsonify(membros.rows)


@bp.delete('/grupos/<int:gid>/membros/<int:uid>')
@perfis('admin')
def remover_membro_grupo(gid, uid):
    _gravar(('DELETE FROM grupo_membros WHERE grupo_id=? AND usuario_id=?', (gid, uid)),
            f'remover usuário #{uid} do grupo #{gid}')
    return jsonify(ok=True)


@bp.post('/grupos/<int:gid>/membros')
@perfis('admin')
def adicionar_membro_grupo(gid):
    uid = body().get('usuario_id')
    grupo_ok, usuario_ok = D().batch([('SELECT 1 FROM grupos WHERE id=?', (gid,)),
                                      ('SELECT 1 FROM usuarios WHERE id=?', (uid,))])
    if not grupo_ok.rows:
        return _nao_encontrado('Grupo não encontrado.')
    if not usuario_ok.rows:
        return _nao_encontrado('Usuário não encontrado.')
    if not isinstance(uid, int) or isinstance(uid, bool):
        return jsonify(erro='Usuário inválido.'), 400
    _gravar(('INSERT OR IGNORE INTO grupo_membros(grupo_id,usuario_id) VALUES(?,?)', (gid, uid)),
            f'adicionar usuário #{uid} ao grupo #{gid}')
    return jsonify(ok=True)


# ---------------------------------------------------------------- configurações
@bp.get('/configuracoes')
@perfis('admin')
def configuracoes():
    try:
        info = R().saude()
        info.update(R().dashboard_completo())
        return jsonify(sistema={'app': 'Fórum AVL', 'modo': current_app.config.get('ENV', 'production')}, banco=info)
    except Exception as e:  # noqa: BLE001 — a tela de configurações mostra o erro em vez de quebrar
        return jsonify(sistema={'app': 'Fórum AVL'}, banco={'conectado': False, 'erro': str(e)[:200]}), 503
