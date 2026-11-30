"""Grupos de estudo.

* Ver a lista/detalhes: todos os logados.
* Criar: admin e professor verificado (quem cria vira o responsável = administrador do grupo).
* Gerenciar (editar, excluir, ADICIONAR e REMOVER alunos, apagar qualquer mensagem): o professor responsável
  ou um administrador do sistema; professores verificados promovidos a administrador do grupo gerenciam participantes
  e solicitações (editar/excluir o grupo e definir administradores ficam com o responsável e o admin geral).
  Alunos pedem entrada (uma solicitação pendente por vez) e o gestor aprova/recusa; o aluno pode sair.
* Chat (texto, foto e áudio): participantes, professor responsável e administradores. As mensagens chegam por
  consulta periódica (a Vercel não mantém conexão aberta) usando `depois=<último id>` — custa 2 idas ao banco.
"""
import base64
import binascii
import re
import time
from datetime import datetime, timedelta

from flask import Blueprint, Response, current_app, g, jsonify, request

from forum.db import DbError, DbIntegrityError
from forum.repo import agora

bp = Blueprint('grupos', __name__, url_prefix='/api/grupos')
LISTA = ("SELECT gr.id, gr.nome, gr.descricao, gr.criado_em, gr.responsavel_id, r.nome AS responsavel_nome, "
         "(COALESCE(r.foto,'')<>'') AS responsavel_foto, r.perfil AS responsavel_perfil, COALESCE(r.verificado,0) AS responsavel_verificado, "
         "(SELECT COUNT(*) FROM grupo_membros gm WHERE gm.grupo_id=gr.id) AS participantes, "
         "EXISTS(SELECT 1 FROM grupo_membros gm WHERE gm.grupo_id=gr.id AND gm.usuario_id=?) AS participando, "
         "EXISTS(SELECT 1 FROM grupo_admins ga WHERE ga.grupo_id=gr.id AND ga.usuario_id=?) AS eh_adm, "
         "(SELECT s.status FROM grupo_solicitacoes s WHERE s.grupo_id=gr.id AND s.usuario_id=? ORDER BY s.id DESC LIMIT 1) AS minha_solicitacao "
         "FROM grupos gr LEFT JOIN usuarios r ON r.id=gr.responsavel_id")
# mensagens não lidas (só conta para quem tem acesso ao chat; mensagens próprias e apagadas não contam)
NAO_LIDAS = ("(SELECT COUNT(*) FROM grupo_mensagens m WHERE m.grupo_id=gr.id AND m.excluida=0 AND COALESCE(m.autor_id,0)<>? "
             "AND m.id>COALESCE((SELECT ultimo_id FROM grupo_leituras l WHERE l.grupo_id=gr.id AND l.usuario_id=?),0)) AS nao_lidas")

TEXTO_MAX = 2000
# bytes já decodificados. Em base64 a imagem vira ~1,35 MB e o áudio ~2 MB: cabe com folga no limite de 4,5 MB da
# Vercel e mantém cada comando enviado ao Turso (HTTP /v2/pipeline) pequeno.
MIDIA_MAX = {'imagem': 1_000_000, 'audio': 1_500_000}
AUDIO_MAX_SEG = 300                                            # 5 min a 32 kbps ≈ 1,2 MB
CORPO_MAX = 2_500_000
LIMITE_MSG = 30                                                # mensagens por minuto por usuário
MIDIA = re.compile(r'^data:((?:image/(?:jpeg|png|webp))|(?:audio/(?:webm|ogg|mp4|mpeg|aac|x-m4a)))'
                   r'(?:;codecs=[\w.,"+-]+)?;base64,([A-Za-z0-9+/]+={0,2})$')


def _db():
    return current_app.extensions['repo'].db


def _repo():
    return current_app.extensions['repo']


def _log(acao):
    _repo().registrar_log(g.usuario['email'], acao, 'ok')


def _e_dono(responsavel_id):
    """Administrador geral ou professor responsável: edita/exclui o grupo e define os administradores."""
    u = g.usuario
    return u['perfil'] == 'admin' or (u['perfil'] == 'professor' and bool(u['verificado'])
                                      and responsavel_id == u['id'])


def _e_gestor(responsavel_id, eh_adm=False):
    """Gestor = dono ou professor verificado promovido a administrador do grupo (gerencia participantes/solicitações)."""
    u = g.usuario
    return _e_dono(responsavel_id) or (bool(eh_adm) and u['perfil'] == 'professor' and bool(u['verificado']))


def _fmt(x):
    x['participando'] = bool(x['participando'])
    x['responsavel_foto'] = bool(x['responsavel_foto'])
    x['responsavel_verificado'] = bool(x['responsavel_verificado'] and x['responsavel_perfil'] == 'professor')
    x['pode_gerenciar'] = _e_gestor(x['responsavel_id'], x.pop('eh_adm', 0))
    x['pode_editar'] = _e_dono(x['responsavel_id'])
    if x['participando'] or x['pode_gerenciar']:
        x['minha_solicitacao'] = None
    x['acesso_chat'] = x['pode_gerenciar'] or x['participando']
    if 'nao_lidas' in x:
        x['nao_lidas'] = x['nao_lidas'] if x['acesso_chat'] else 0
    return x


def _grupo(gid):
    r = _db().execute(LISTA + ' WHERE gr.id=?', (g.usuario['id'],) * 3 + (gid,)).rows
    return _fmt(r[0]) if r else None


def _dados(parcial=False):
    d = request.get_json(silent=True) or {}
    c = {}
    if 'nome' in d or not parcial:
        c['nome'] = ' '.join(str(d.get('nome') or '').split())
        if not 3 <= len(c['nome']) <= 80:
            return None, 'O nome deve ter entre 3 e 80 caracteres.'
    if 'descricao' in d or not parcial:
        c['descricao'] = str(d.get('descricao') or '').strip()[:1000]
    return c, None if c else 'Nenhuma alteração informada.'


def _erro(msg, cod):
    return jsonify(erro=msg), cod


# ---------------------------------------------------------------- grupos
@bp.get('')
def listar():
    uid = g.usuario['id']
    sql = LISTA.replace(' FROM grupos gr', ', ' + NAO_LIDAS + ' FROM grupos gr', 1)
    return jsonify([_fmt(x) for x in _db().execute(sql + ' ORDER BY gr.nome COLLATE NOCASE', (uid, uid, uid, uid, uid)).rows])


@bp.get('/<int:gid>')
def detalhe(gid):
    # grupo + participantes + responsável numa ida só ao banco
    grupo, membros, resp, adms, pend = _db().batch([
        (LISTA + ' WHERE gr.id=?', (g.usuario['id'],) * 3 + (gid,)),
        ("SELECT u.id, u.nome, (COALESCE(u.foto,'')<>'') AS tem_foto, u.perfil FROM grupo_membros gm "
         'JOIN usuarios u ON u.id=gm.usuario_id WHERE gm.grupo_id=? ORDER BY u.nome COLLATE NOCASE', (gid,)),
        ("SELECT id, nome, (COALESCE(foto,'')<>'') AS tem_foto, formacao, especialidade FROM usuarios "
         'WHERE id=(SELECT responsavel_id FROM grupos WHERE id=?)', (gid,)),
        ("SELECT u.id, u.nome, (COALESCE(u.foto,'')<>'') AS tem_foto FROM grupo_admins ga JOIN usuarios u ON u.id=ga.usuario_id "
         "WHERE ga.grupo_id=? AND u.perfil='professor' AND u.verificado=1 ORDER BY u.nome COLLATE NOCASE", (gid,)),
        ('SELECT COUNT(*) AS n FROM grupo_solicitacoes WHERE grupo_id=? AND status=?', (gid, 'pendente'))])
    if not grupo.rows:
        return _erro('Grupo não encontrado.', 404)
    gr = _fmt(grupo.rows[0])
    gr['membros'] = membros.rows
    gr['admins'] = [{**a, 'tem_foto': bool(a['tem_foto'])} for a in adms.rows]
    gr['pendentes'] = pend.rows[0]['n'] if gr['pode_gerenciar'] else 0
    for m in gr['membros']:                  # a foto em si é servida por /api/perfis/<id>/foto
        m['tem_foto'] = bool(m['tem_foto'])
    if gr['responsavel_verificado'] and resp.rows:
        gr['responsavel'] = {**resp.rows[0], 'tem_foto': bool(resp.rows[0]['tem_foto'])}
    return jsonify(gr)


@bp.post('')
def criar():
    u = g.usuario
    if not (u['perfil'] == 'admin' or (u['perfil'] == 'professor' and u['verificado'])):
        return _erro('Somente professores verificados e administradores criam grupos.', 403)
    c, erro = _dados()
    if erro:
        return _erro(erro, 400)
    try:
        r = _db().execute('INSERT INTO grupos(nome,descricao,criado_em,criado_por,responsavel_id) VALUES(?,?,?,?,?)',
                          (c['nome'], c['descricao'], agora(), u['email'], u['id']))
    except DbIntegrityError:
        return _erro('Já existe um grupo com esse nome.', 409)
    _log(f'criar grupo #{r.last_id}')
    return jsonify(_grupo(r.last_id)), 201


def _exige_gestao(gid):
    gr = _grupo(gid)
    if not gr:
        return None, _erro('Grupo não encontrado.', 404)
    if not gr['pode_gerenciar']:
        return None, _erro('Somente o professor responsável ou um administrador do grupo pode gerenciar.', 403)
    return gr, None


def _exige_dono(gid):
    gr = _grupo(gid)
    if not gr:
        return None, _erro('Grupo não encontrado.', 404)
    if not gr['pode_editar']:
        return None, _erro('Somente o professor responsável ou o administrador geral pode fazer isso.', 403)
    return gr, None


@bp.patch('/<int:gid>')
def editar(gid):
    gr, err = _exige_dono(gid)
    if err:
        return err
    c, erro = _dados(parcial=True)
    if erro:
        return _erro(erro, 400)
    try:
        _db().execute('UPDATE grupos SET ' + ','.join(k + '=?' for k in c) + ' WHERE id=?', (*c.values(), gid))
    except DbIntegrityError:
        return _erro('Já existe um grupo com esse nome.', 409)
    _log(f'editar grupo #{gid}')
    return jsonify(_grupo(gid))


@bp.delete('/<int:gid>')
def excluir(gid):
    gr, err = _exige_dono(gid)
    if err:
        return err
    _db().batch([('DELETE FROM grupo_membros WHERE grupo_id=?', (gid,)),
                 ('DELETE FROM grupo_mensagens WHERE grupo_id=?', (gid,)),
                 ('DELETE FROM grupo_leituras WHERE grupo_id=?', (gid,)),
                 ('DELETE FROM grupo_admins WHERE grupo_id=?', (gid,)),
                 ('DELETE FROM grupo_solicitacoes WHERE grupo_id=?', (gid,)),
                 ('DELETE FROM grupos WHERE id=?', (gid,))])
    _log(f'excluir grupo #{gid}')
    return jsonify(ok=True)


# ---------------------------------------------------------------- participantes (o professor é o "adm" do grupo)
@bp.get('/<int:gid>/candidatos')
def candidatos(gid):
    """Alunos ativos que ainda não estão no grupo (busca por nome ou e-mail), para o professor adicionar."""
    gr, err = _exige_gestao(gid)
    if err:
        return err
    q = ' '.join(str(request.args.get('q') or '').split())[:80]
    like = f"%{q.replace('%', '').replace('_', '')}%"
    rows = _db().execute(
        "SELECT u.id, u.nome, u.email, (COALESCE(u.foto,'')<>'') AS tem_foto FROM usuarios u "
        "WHERE u.perfil='aluno' AND u.status='ativo' AND (u.nome LIKE ? OR u.email LIKE ?) "
        'AND NOT EXISTS(SELECT 1 FROM grupo_membros gm WHERE gm.grupo_id=? AND gm.usuario_id=u.id) '
        'ORDER BY u.nome COLLATE NOCASE LIMIT 30', (like, like, gid)).rows
    return jsonify([{**r, 'tem_foto': bool(r['tem_foto'])} for r in rows])


@bp.post('/<int:gid>/membros')
def adicionar(gid):
    gr, err = _exige_gestao(gid)
    if err:
        return err
    d = request.get_json(silent=True) or {}
    ids = d.get('usuario_ids', [d.get('usuario_id')] if 'usuario_id' in d else [])
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 50
            or any(not isinstance(i, int) or isinstance(i, bool) for i in ids)):
        return _erro('Informe os alunos a adicionar.', 400)
    ids = sorted(set(ids))
    marcas = ','.join('?' * len(ids))
    validos = {r['id'] for r in _db().execute(
        f"SELECT id FROM usuarios WHERE id IN ({marcas}) AND perfil='aluno' AND status='ativo'", tuple(ids)).rows}
    if len(validos) != len(ids):
        return _erro('Só é possível adicionar alunos com conta ativa.', 400)
    _db().batch([('INSERT OR IGNORE INTO grupo_membros(grupo_id,usuario_id) VALUES(?,?)', (gid, i)) for i in ids]
                + [_repo().sql_log(g.usuario['email'], f'adicionar aluno(s) {ids} ao grupo #{gid}', 'ok')])
    return jsonify(_grupo(gid)), 201


@bp.delete('/<int:gid>/membros/<int:uid>')
def remover(gid, uid):
    gr, err = _exige_gestao(gid)
    if err:
        return err
    _db().batch([('DELETE FROM grupo_membros WHERE grupo_id=? AND usuario_id=?', (gid, uid)),
                 ('DELETE FROM grupo_leituras WHERE grupo_id=? AND usuario_id=?', (gid, uid))])
    _log(f'remover usuário #{uid} do grupo #{gid}')
    return jsonify(_grupo(gid))


@bp.post('/<int:gid>/solicitar')
def solicitar(gid):
    """Aluno pede para entrar. Uma única solicitação pendente por aluno/grupo (índice único no banco)."""
    u = g.usuario
    gr = _grupo(gid)
    if not gr:
        return _erro('Grupo não encontrado.', 404)
    if u['perfil'] != 'aluno':
        return _erro('Somente alunos solicitam entrada em grupos.', 403)
    if gr['participando']:
        return _erro('Você já participa deste grupo.', 409)
    try:
        _db().execute("INSERT INTO grupo_solicitacoes(grupo_id,usuario_id,status,criado_em) "
                      "SELECT ?,?,'pendente',? WHERE NOT EXISTS(SELECT 1 FROM grupo_membros WHERE grupo_id=? AND usuario_id=?)",
                      (gid, u['id'], agora(), gid, u['id']))
    except DbIntegrityError:
        return _erro('Você já tem uma solicitação pendente para este grupo.', 409)
    return jsonify(_grupo(gid)), 201


@bp.delete('/<int:gid>/solicitar')
def cancelar_solicitacao(gid):
    r = _db().execute("DELETE FROM grupo_solicitacoes WHERE grupo_id=? AND usuario_id=? AND status='pendente'",
                      (gid, g.usuario['id']))
    if not r.rowcount:
        return _erro('Nenhuma solicitação pendente.', 404)
    return jsonify(_grupo(gid))


@bp.get('/<int:gid>/solicitacoes')
def solicitacoes(gid):
    gr, err = _exige_gestao(gid)
    if err:
        return err
    rows = _db().execute(
        "SELECT s.id, s.usuario_id, u.nome, u.email, (COALESCE(u.foto,'')<>'') AS tem_foto, s.criado_em FROM grupo_solicitacoes s "
        "JOIN usuarios u ON u.id=s.usuario_id WHERE s.grupo_id=? AND s.status='pendente' ORDER BY s.id LIMIT 200", (gid,)).rows
    return jsonify([{**r, 'tem_foto': bool(r['tem_foto'])} for r in rows])


def _decidir(gid, sid, aprovar):
    gr, err = _exige_gestao(gid)
    if err:
        return err
    s = _db().execute("SELECT usuario_id FROM grupo_solicitacoes WHERE id=? AND grupo_id=? AND status='pendente'", (sid, gid)).rows
    if not s:
        return _erro('Solicitação não encontrada ou já decidida.', 404)
    uid = s[0]['usuario_id']
    stmts = [("UPDATE grupo_solicitacoes SET status=?, decidido_em=?, decidido_por=? WHERE id=? AND status='pendente'",
              ('aprovada' if aprovar else 'recusada', agora(), g.usuario['id'], sid))]
    if aprovar:
        stmts.append(("INSERT OR IGNORE INTO grupo_membros(grupo_id,usuario_id) SELECT ?,id FROM usuarios "
                      "WHERE id=? AND perfil='aluno' AND status='ativo'", (gid, uid)))
    stmts.append(_repo().sql_log(g.usuario['email'], f"{'aprovar' if aprovar else 'recusar'} solicitação #{sid} do grupo #{gid}", 'ok'))
    _db().batch(stmts)
    return jsonify(_grupo(gid))


@bp.post('/<int:gid>/solicitacoes/<int:sid>/aprovar')
def aprovar(gid, sid):
    return _decidir(gid, sid, True)


@bp.post('/<int:gid>/solicitacoes/<int:sid>/recusar')
def recusar(gid, sid):
    return _decidir(gid, sid, False)


# ---------------------------------------------------------------- administradores do grupo (professores)
@bp.get('/<int:gid>/candidatos-admin')
def candidatos_admin(gid):
    gr, err = _exige_dono(gid)
    if err:
        return err
    q = ' '.join(str(request.args.get('q') or '').split())[:80]
    like = f"%{q.replace('%', '').replace('_', '')}%"
    rows = _db().execute(
        "SELECT u.id, u.nome, u.email, (COALESCE(u.foto,'')<>'') AS tem_foto FROM usuarios u "
        "WHERE u.perfil='professor' AND u.verificado=1 AND u.status='ativo' AND u.id<>COALESCE((SELECT responsavel_id FROM grupos WHERE id=?),0) "
        "AND (u.nome LIKE ? OR u.email LIKE ?) AND NOT EXISTS(SELECT 1 FROM grupo_admins ga WHERE ga.grupo_id=? AND ga.usuario_id=u.id) "
        'ORDER BY u.nome COLLATE NOCASE LIMIT 30', (gid, like, like, gid)).rows
    return jsonify([{**r, 'tem_foto': bool(r['tem_foto'])} for r in rows])


@bp.post('/<int:gid>/admins')
def add_admin(gid):
    gr, err = _exige_dono(gid)
    if err:
        return err
    uid = (request.get_json(silent=True) or {}).get('usuario_id')
    if not isinstance(uid, int) or isinstance(uid, bool):
        return _erro('Informe o professor.', 400)
    if uid == gr['responsavel_id']:
        return _erro('O professor responsável já administra o grupo.', 409)
    ok = _db().execute("SELECT 1 FROM usuarios WHERE id=? AND perfil='professor' AND verificado=1 AND status='ativo'", (uid,)).rows
    if not ok:
        return _erro('Só é possível adicionar professores verificados e ativos.', 400)
    _db().batch([('INSERT OR IGNORE INTO grupo_admins(grupo_id,usuario_id) VALUES(?,?)', (gid, uid)),
                 _repo().sql_log(g.usuario['email'], f'adicionar administrador #{uid} ao grupo #{gid}', 'ok')])
    return jsonify(_grupo(gid)), 201


@bp.delete('/<int:gid>/admins/<int:uid>')
def del_admin(gid, uid):
    gr, err = _exige_dono(gid)
    if err:
        return err
    _db().batch([('DELETE FROM grupo_admins WHERE grupo_id=? AND usuario_id=?', (gid, uid)),
                 _repo().sql_log(g.usuario['email'], f'remover administrador #{uid} do grupo #{gid}', 'ok')])
    return jsonify(_grupo(gid))


@bp.post('/<int:gid>/entrar')
def entrar(gid):
    """Mantida por compatibilidade: agora quem coloca o aluno no grupo é o professor responsável."""
    if not _grupo(gid):
        return _erro('Grupo não encontrado.', 404)
    return _erro('Use a solicitação de entrada (POST /solicitar).', 403)


@bp.post('/<int:gid>/sair')
def sair(gid):
    if g.usuario['perfil'] != 'aluno':
        return _erro('Somente alunos saem de grupos.', 403)
    if not _grupo(gid):
        return _erro('Grupo não encontrado.', 404)
    r, _ = _db().batch([('DELETE FROM grupo_membros WHERE grupo_id=? AND usuario_id=?', (gid, g.usuario['id'])),
                        ('DELETE FROM grupo_leituras WHERE grupo_id=? AND usuario_id=?', (gid, g.usuario['id']))])
    if not r.rowcount:
        return _erro('Você não participa deste grupo.', 409)
    return jsonify(_grupo(gid))


# ---------------------------------------------------------------- chat
SQL_ACESSO = ('SELECT gr.responsavel_id, EXISTS(SELECT 1 FROM grupo_admins ga WHERE ga.grupo_id=gr.id AND ga.usuario_id=?) AS eh_adm, EXISTS(SELECT 1 FROM grupo_membros gm WHERE gm.grupo_id=gr.id AND gm.usuario_id=?) '
              'AS membro FROM grupos gr WHERE gr.id=?')
CAMPOS_MSG = ("m.id, m.autor_id, u.nome AS autor_nome, u.perfil AS autor_perfil, (COALESCE(u.foto,'')<>'') AS autor_foto, "
              'm.tipo, m.texto, m.midia_mime, m.duracao, m.excluida, m.criado_em '
              'FROM grupo_mensagens m LEFT JOIN usuarios u ON u.id=m.autor_id')


def _acesso(res):
    """(erro, gestor) a partir do resultado de SQL_ACESSO."""
    if not res.rows:
        return _erro('Grupo não encontrado.', 404), False
    a = res.rows[0]
    gestor = _e_gestor(a['responsavel_id'], a['eh_adm'])
    if not (gestor or a['membro']):
        return _erro('Você não participa deste grupo.', 403), False
    return None, gestor


def _fmt_msg(m, gestor):
    eu = g.usuario['id']
    apagada = bool(m['excluida'])
    return {'id': m['id'], 'autor_id': m['autor_id'], 'autor_nome': m['autor_nome'] or 'Usuário removido',
            'autor_perfil': m['autor_perfil'], 'autor_foto': bool(m['autor_foto']), 'tipo': m['tipo'],
            'texto': '' if apagada else m['texto'], 'midia_mime': None if apagada else m['midia_mime'],
            'duracao': m['duracao'], 'excluida': apagada, 'criado_em': m['criado_em'], 'minha': m['autor_id'] == eu,
            'pode_apagar': not apagada and (gestor or m['autor_id'] == eu)}


def _int_arg(nome, padrao=0):
    try:
        return max(0, int(request.args.get(nome, padrao)))
    except (TypeError, ValueError):
        return padrao


@bp.get('/<int:gid>/mensagens')
def mensagens(gid):
    """Sem parâmetros: as 50 últimas. `depois=<id>&desde=<iso>`: só as novas + as apagadas desde a última consulta
    (usado a cada poucos segundos). `antes=<id>`: página anterior (rolar para cima)."""
    uid = g.usuario['id']
    depois, antes = _int_arg('depois'), _int_arg('antes')
    desde = str(request.args.get('desde') or '')[:40].replace(' ', '+')   # '+' sem codificar na URL vira espaço
    limite = min(max(_int_arg('limit', 50), 1), 100)
    if depois:
        # duas consultas que usam índice (um OR aqui faria o Turso varrer o grupo inteiro a cada 3 s: "rows read")
        novas = (f'SELECT {CAMPOS_MSG} WHERE m.grupo_id=? AND m.id>? ORDER BY m.id LIMIT ?', (gid, depois, limite))
        apagadas = (f'SELECT {CAMPOS_MSG} WHERE m.grupo_id=? AND m.excluida_em>=? AND m.id<=? LIMIT 200',
                    (gid, _recuar(desde), depois))
    elif antes:
        novas = (f'SELECT * FROM (SELECT {CAMPOS_MSG} WHERE m.grupo_id=? AND m.id<? ORDER BY m.id DESC LIMIT ?) ORDER BY id',
                 (gid, antes, limite))
    else:
        novas = (f'SELECT * FROM (SELECT {CAMPOS_MSG} WHERE m.grupo_id=? ORDER BY m.id DESC LIMIT ?) ORDER BY id',
                 (gid, limite))
    servidor_agora = agora()
    res = _db().batch([(SQL_ACESSO, (uid, uid, gid)), novas] + ([apagadas] if depois else []))
    err, gestor = _acesso(res[0])
    if err:
        return err
    itens = [_fmt_msg(m, gestor) for m in res[1].rows]
    maior = max((m['id'] for m in itens), default=0)
    if depois:
        itens = [_fmt_msg(m, gestor) for m in res[2].rows] + itens
    if maior and not antes:                          # marca como lido (só escreve quando chegou algo novo)
        _db().execute('INSERT INTO grupo_leituras(grupo_id,usuario_id,ultimo_id) VALUES(?,?,?) '
                      'ON CONFLICT(grupo_id,usuario_id) DO UPDATE SET ultimo_id=MAX(ultimo_id, excluded.ultimo_id)',
                      (gid, uid, maior))
    return jsonify(itens=itens, agora=servidor_agora, gestor=gestor,
                   mais_antigas=bool(not depois and len(itens) == limite))


def _recuar(desde, segundos=15):
    """Volta alguns segundos no `desde`: as instâncias da Vercel podem ter relógios levemente diferentes e uma
    exclusão gravada por outra instância não pode escapar da consulta (repetir uma exclusão é inofensivo)."""
    try:
        return (datetime.fromisoformat(desde) - timedelta(seconds=segundos)).isoformat(timespec='seconds')
    except (TypeError, ValueError):
        return '9'                                      # sem `desde` válido: não traz exclusões (nada casa com '9')


def _decodificar(tipo, data_url):
    m = MIDIA.match(data_url)
    if not m:
        return None, None, 'Formato de arquivo não aceito.'
    mime = m.group(1)
    if (tipo == 'imagem') != mime.startswith('image/'):
        return None, None, 'O arquivo não corresponde ao tipo da mensagem.'
    try:
        bruto = base64.b64decode(m.group(2), validate=True)
    except (binascii.Error, ValueError):
        return None, None, 'Arquivo corrompido.'
    if not bruto:
        return None, None, 'Arquivo vazio.'
    if len(bruto) > MIDIA_MAX[tipo]:
        lim = MIDIA_MAX[tipo] / 1_000_000
        return None, None, f'Arquivo grande demais (máximo de {lim:.1f} MB).'.replace('.', ',', 1)
    # confere a assinatura do arquivo: não confia só no tipo declarado
    cab = bruto[:16]
    ok = {
        'image/jpeg': cab[:3] == b'\xff\xd8\xff',
        'image/png': cab[:8] == b'\x89PNG\r\n\x1a\n',
        'image/webp': cab[:4] == b'RIFF' and cab[8:12] == b'WEBP',
        'audio/webm': cab[:4] == b'\x1a\x45\xdf\xa3',
        'audio/ogg': cab[:4] == b'OggS',
        'audio/mp4': cab[4:8] == b'ftyp', 'audio/x-m4a': cab[4:8] == b'ftyp',
        'audio/mpeg': cab[:3] == b'ID3' or (cab[0] == 0xFF and cab[1] & 0xE0 == 0xE0),
        'audio/aac': cab[0] == 0xFF and cab[1] & 0xF0 == 0xF0,
    }.get(mime, False)
    if not ok:
        return None, None, 'O conteúdo do arquivo não confere com o formato informado.'
    return mime, m.group(2), None


@bp.post('/<int:gid>/mensagens')
def enviar(gid):
    request.max_content_length = CORPO_MAX            # só esta rota aceita corpo maior (foto/áudio)
    d = request.get_json(silent=True) or {}
    tipo = d.get('tipo') or 'texto'
    if tipo not in ('texto', 'imagem', 'audio'):
        return _erro('Tipo de mensagem inválido.', 400)
    texto = str(d.get('texto') or '').strip()
    if len(texto) > TEXTO_MAX:
        return _erro(f'A mensagem pode ter no máximo {TEXTO_MAX} caracteres.', 400)
    if tipo == 'texto' and not texto:
        return _erro('Escreva uma mensagem.', 400)
    mime = midia = duracao = None
    if tipo != 'texto':
        mime, midia, erro = _decodificar(tipo, str(d.get('midia') or ''))
        if erro:
            return _erro(erro, 400)
        if tipo == 'audio':
            try:
                duracao = round(float(d.get('duracao') or 0), 1)
            except (TypeError, ValueError):
                duracao = 0
            if not 0 <= duracao <= AUDIO_MAX_SEG + 5:
                return _erro('Áudio longo demais (máximo de 5 minutos).', 400)
            texto = ''
    repo, uid = _repo(), g.usuario['id']
    sql_n, params_n = repo.sql_contar_limite('chat', f'u{uid}', 60)
    acesso, cont, _, _ = repo.db.batch([
        (SQL_ACESSO, (uid, uid, gid)), (sql_n, params_n),
        ('DELETE FROM limites WHERE ts<?', (time.time() - 3600,)),
        (f'INSERT INTO limites(chave, ts) SELECT ?, ? WHERE ({sql_n}) < ?', (f'chat:u{uid}', time.time(), *params_n, LIMITE_MSG))])
    err, gestor = _acesso(acesso)
    if err:
        return err
    if cont.rows[0]['n'] >= LIMITE_MSG:
        return _erro('Muitas mensagens em pouco tempo. Aguarde um instante.', 429)
    try:
        r = repo.db.execute('INSERT INTO grupo_mensagens(grupo_id,autor_id,tipo,texto,midia_mime,midia,duracao,criado_em) '
                            'VALUES(?,?,?,?,?,?,?,?)', (gid, uid, tipo, texto, mime, midia, duracao, agora()))
    except DbError as e:
        if not midia:
            raise
        current_app.logger.error('Falha ao gravar mídia do chat (%s bytes em base64): %s', len(midia), e)
        return _erro('Não foi possível salvar o arquivo agora. Tente de novo ou envie um arquivo menor.', 503)
    m = repo.db.execute(f'SELECT {CAMPOS_MSG} WHERE m.id=?', (r.last_id,)).rows[0]
    return jsonify(_fmt_msg(m, gestor)), 201


@bp.get('/<int:gid>/mensagens/<int:mid>/midia')
def midia(gid, mid):
    acesso, res = _db().batch([(SQL_ACESSO, (g.usuario['id'],) * 2 + (gid,)),
                               ('SELECT midia_mime, midia FROM grupo_mensagens WHERE id=? AND grupo_id=? AND excluida=0',
                                (mid, gid))])
    err, _ = _acesso(acesso)
    if err:
        return err
    if not res.rows or not res.rows[0]['midia']:
        return _erro('Arquivo não encontrado.', 404)
    x = res.rows[0]
    resp = Response(base64.b64decode(x['midia']), mimetype=x['midia_mime'])
    # o conteúdo de uma mensagem nunca muda: o navegador pode guardar (só para este usuário)
    resp.headers['Cache-Control'] = 'private, max-age=86400'
    resp.headers['Content-Disposition'] = 'inline'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.add_etag()
    return resp.make_conditional(request)


@bp.delete('/<int:gid>/mensagens/<int:mid>')
def apagar(gid, mid):
    uid = g.usuario['id']
    acesso, res = _db().batch([(SQL_ACESSO, (uid, uid, gid)),
                               ('SELECT autor_id, excluida FROM grupo_mensagens WHERE id=? AND grupo_id=?', (mid, gid))])
    err, gestor = _acesso(acesso)
    if err:
        return err
    if not res.rows or res.rows[0]['excluida']:
        return _erro('Mensagem não encontrada.', 404)
    if not (gestor or res.rows[0]['autor_id'] == uid):
        return _erro('Você só pode apagar as suas mensagens.', 403)
    stmts = [("UPDATE grupo_mensagens SET excluida=1, excluida_em=?, texto='', midia=NULL WHERE id=?", (agora(), mid))]
    if res.rows[0]['autor_id'] != uid:
        stmts.append(_repo().sql_log(g.usuario['email'], f'apagar mensagem #{mid} do grupo #{gid}', 'ok'))
    _db().batch(stmts)
    return jsonify(ok=True)
