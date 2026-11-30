"""Comportamentos que importam no deploy da Vercel: driver Turso com keep-alive, migração automática do esquema,
erro legível quando falta configuração, moderação sem janela pública, limpeza de órfãos e payload enxuto."""
import json
import os
import subprocess
import sys

import pytest

from forum import create_app
from forum.config import ConfigError, carregar_config
from forum.db import TursoDb
from forum.repo import SCHEMA_VERSAO, Repositorio
from tests.conftest import Cli
from tests.mock_turso import TOKEN

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ------------------------------------------------------------------ driver Turso
def test_turso_reaproveita_a_conexao(mock_turso):
    db = TursoDb(mock_turso.base_http, TOKEN)
    for _ in range(5):
        assert db.execute('SELECT 1 AS um').rows == [{'um': 1}]
    assert mock_turso.srv.requisicoes == 5
    assert mock_turso.srv.conexoes == 1                 # 5 consultas, 1 conexão (sem novo handshake)


def test_turso_refaz_leitura_quando_keepalive_caiu(mock_turso):
    db = TursoDb(mock_turso.base_http, TOKEN)
    db.execute('SELECT 1')
    mock_turso.srv.derrubar_proxima = True              # servidor fecha a conexão parada
    assert db.execute('SELECT 2 AS v').rows == [{'v': 2}]
    assert mock_turso.srv.conexoes == 2


def test_turso_nao_repete_escrita_se_resposta_se_perdeu(mock_turso):
    from forum.db import DbError
    db = TursoDb(mock_turso.base_http, TOKEN)
    db.execute('CREATE TABLE t(x)')
    mock_turso.srv.derrubar_proxima = True
    with pytest.raises(DbError):
        db.execute('INSERT INTO t VALUES(1)')           # pode ter sido aplicada: não arrisca duplicar
    assert db.execute('SELECT COUNT(*) AS n FROM t').rows[0]['n'] == 0   # (o mock descarta antes de executar)


# ------------------------------------------------------------------ configuração na Vercel
def test_vercel_sem_turso_da_erro_claro(monkeypatch, tmp_path):
    monkeypatch.setenv('VERCEL', '1')
    monkeypatch.delenv('TURSO_DATABASE_URL', raising=False)
    with pytest.raises(ConfigError, match='TURSO_DATABASE_URL'):
        carregar_config({'SECRET_KEY': 'x', 'DATA_DIR': str(tmp_path)})


def test_vercel_sem_secret_key_da_erro_claro(monkeypatch, tmp_path):
    monkeypatch.setenv('VERCEL', '1')
    monkeypatch.delenv('SECRET_KEY', raising=False)
    with pytest.raises(ConfigError, match='SECRET_KEY'):
        carregar_config({'DATA_DIR': str(tmp_path), 'TURSO_DATABASE_URL': 'libsql://x.turso.io'})


def test_funcao_vercel_responde_json_quando_config_falta(tmp_path):
    """api/index.py não pode quebrar: devolve 503 JSON com o motivo."""
    codigo = ('import sys, json; sys.path.insert(0, "api"); import index;'
              'out = {}; corpo = b"".join(index.app({"REQUEST_METHOD": "GET", "PATH_INFO": "/api/auth/eu"},'
              ' lambda s, h: out.update(s=s, h=dict(h))));'
              'print(json.dumps({"s": out["s"], "h": out["h"]["Content-Type"], "c": json.loads(corpo)}))')
    env = {k: v for k, v in os.environ.items() if k not in ('SECRET_KEY', 'TURSO_DATABASE_URL')}
    env.update(VERCEL='1', SECRET_KEY='segredo-de-teste')
    r = subprocess.run([sys.executable, '-c', codigo], cwd=RAIZ, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    d = json.loads(r.stdout.strip().splitlines()[-1])
    assert d['s'].startswith('503') and d['h'].startswith('application/json')
    assert 'TURSO_DATABASE_URL' in d['c']['erro']


# ------------------------------------------------------------------ migração automática
def test_migracao_automatica_na_primeira_requisicao(cfg):
    app = create_app({**cfg, 'AUTO_INIT_DB': False, 'AUTO_MIGRATE': True})
    repo = app.extensions['repo']
    assert repo.versao_esquema() is None                # banco vazio
    r = app.test_client().get('/api/health')
    assert r.status_code == 200 and r.get_json()['db']['esquema_ok'] is True
    assert repo.versao_esquema() == SCHEMA_VERSAO
    assert repo.garantir_esquema() is False             # já em dia: não refaz nada


def test_migracao_completa_banco_antigo(cfg):
    """Banco criado por uma versão antiga (sem curtidas/reposts e sem colunas novas) é atualizado sozinho."""
    app = create_app({**cfg, 'AUTO_INIT_DB': False, 'AUTO_MIGRATE': True})
    db = app.extensions['repo'].db
    db.batch([('CREATE TABLE topicos(id INTEGER PRIMARY KEY AUTOINCREMENT, titulo TEXT NOT NULL, descricao TEXT, '
               "autor TEXT, tags TEXT DEFAULT '[]', criado_em TEXT, respostas INTEGER DEFAULT 0, visualizacoes INTEGER DEFAULT 0)", ()),
              ("INSERT INTO topicos(titulo, autor) VALUES('antiga', 'Fulano')", ())])
    assert app.test_client().get('/api/health').status_code == 200
    cols = {r['name'] for r in db.execute('PRAGMA table_info(topicos)').rows}
    assert {'autor_id', 'oculto', 'status_moderacao'} <= cols
    assert db.execute('SELECT titulo, oculto FROM topicos').rows == [{'titulo': 'antiga', 'oculto': 0}]


def test_inicializar_concorrente_nao_quebra(cfg):
    """Duas instâncias migrando ao mesmo tempo: a segunda encontra colunas já criadas e segue normalmente."""
    app = create_app({**cfg, 'AUTO_INIT_DB': False})
    repo = app.extensions['repo']
    repo.inicializar()
    db = repo.db
    db.execute('DELETE FROM meta')
    cols = repo._colunas('topicos')
    assert repo._add_coluna('topicos', 'oculto', 'INTEGER', cols - {'oculto'}) is False   # "duplicate column"
    assert Repositorio(db).garantir_esquema() is True


# ------------------------------------------------------------------ moderação sem janela pública
@pytest.fixture()
def restrita(admin):
    assert admin.post('/api/admin/palavras-restritas', {'palavra': 'proibida'}).status_code == 201


def test_duvida_com_palavra_restrita_ja_nasce_oculta(restrita, aluno, admin):
    r = aluno.post('/api/topicos', {'titulo': 'texto proibida aqui', 'descricao': 'x', 'tags': ['t1']})
    assert r.status_code == 201
    t = r.get_json()
    assert (t['oculto'], t['status_moderacao'], t['autor_id']) == (1, 'pendente', aluno.id)
    assert all(x['id'] != t['id'] for x in aluno.get('/api/topicos').get_json())
    assert aluno.get(f"/api/topicos/{t['id']}").status_code == 404
    fila = admin.get('/api/admin/moderacao').get_json()
    assert [(m['tipo'], m['item_id']) for m in fila] == [('topico', t['id'])]


def test_resposta_com_palavra_restrita_vai_para_fila(restrita, aluno, prof, admin):
    tid = aluno.post('/api/topicos', {'titulo': 'duvida ok', 'tags': ['t1']}).get_json()['id']
    r = prof.post(f'/api/topicos/{tid}/respostas', {'conteudo': 'isso e PROIBIDA'})
    assert r.status_code == 201 and r.get_json()['status'] == 'pendente'
    rid = r.get_json()['id']
    assert aluno.get(f'/api/topicos/{tid}/respostas').get_json() == []
    assert aluno.get(f'/api/topicos/{tid}').get_json()['respostas'] == 0
    assert [(m['tipo'], m['item_id']) for m in admin.get('/api/admin/moderacao').get_json()] == [('resposta', rid)]
    assert aluno.get('/api/notificacoes').get_json()['itens'] == []


def test_resposta_normal_conta_e_notifica(aluno, prof):
    tid = aluno.post('/api/topicos', {'titulo': 'duvida ok', 'tags': ['t1']}).get_json()['id']
    assert prof.post(f'/api/topicos/{tid}/respostas', {'conteudo': 'resposta'}).get_json()['status'] == 'publicada'
    assert aluno.get(f'/api/topicos/{tid}').get_json()['respostas'] == 1
    assert aluno.get('/api/notificacoes').get_json()['nao_lidas'] == 1


# ------------------------------------------------------------------ tópico único e limpeza de órfãos
def test_obter_topico_unico(aluno, prof):
    tid = aluno.post('/api/topicos', {'titulo': 'duvida ok', 'tags': ['t1']}).get_json()['id']
    prof.post(f'/api/topicos/{tid}/curtir')
    t = aluno.get(f'/api/topicos/{tid}').get_json()
    assert (t['id'], t['curtidas'], t['curtiu'], t['reposts']) == (tid, 1, False, 0)
    assert aluno.get('/api/topicos/99999').status_code == 404


def test_excluir_topico_limpa_orfaos(app, aluno, prof, admin):
    tid = aluno.post('/api/topicos', {'titulo': 'duvida ok', 'tags': ['t1']}).get_json()['id']
    rid = prof.post(f'/api/topicos/{tid}/respostas', {'conteudo': 'resp'}).get_json()['id']
    prof.post(f'/api/topicos/{tid}/curtir'); prof.post(f'/api/topicos/{tid}/repostar'); aluno.post(f'/api/respostas/{rid}/curtir')
    assert admin.delete(f'/api/admin/topicos/{tid}').status_code == 200
    db = app.extensions['repo'].db
    for tabela in ('curtidas', 'reposts', 'notificacoes', 'respostas'):
        assert db.execute(f'SELECT COUNT(*) AS n FROM {tabela}').rows[0]['n'] == 0, tabela


def test_excluir_resposta_limpa_curtidas_e_notificacao(app, aluno, prof, admin):
    tid = aluno.post('/api/topicos', {'titulo': 'duvida ok', 'tags': ['t1']}).get_json()['id']
    rid = prof.post(f'/api/topicos/{tid}/respostas', {'conteudo': 'resp'}).get_json()['id']
    aluno.post(f'/api/respostas/{rid}/curtir')
    assert admin.delete(f'/api/admin/respostas/{rid}').status_code == 200
    db = app.extensions['repo'].db
    assert db.execute('SELECT COUNT(*) AS n FROM curtidas').rows[0]['n'] == 0
    assert db.execute('SELECT COUNT(*) AS n FROM notificacoes').rows[0]['n'] == 0
    assert aluno.get(f'/api/topicos/{tid}').get_json()['respostas'] == 0


# ------------------------------------------------------------------ payload e limites
FOTO_GRANDE = 'data:image/jpeg;base64,' + 'A' * 150_000      # ~110 KB de imagem: antes dava 413


def test_foto_de_ate_150kb_e_aceita(aluno):
    r = aluno.patch('/api/perfil', {'foto': FOTO_GRANDE})
    assert r.status_code == 200, r.get_json()


def test_listas_nao_carregam_base64_das_fotos(aluno, prof, criar):
    assert prof.patch('/api/perfil', {'foto': FOTO_GRANDE}).status_code == 200
    assert aluno.patch('/api/perfil', {'foto': FOTO_GRANDE}).status_code == 200
    gid = prof.post('/api/grupos', {'nome': 'Grupo A'}).get_json()['id']
    assert prof.post(f'/api/grupos/{gid}/membros', {'usuario_id': aluno.id}).status_code == 201
    for url in ('/api/professores', f'/api/professores/{prof.id}', '/api/grupos', f'/api/grupos/{gid}'):
        r = aluno.get(url)
        assert r.status_code == 200 and len(r.data) < 5000, (url, len(r.data))
        assert 'AAAA' not in r.get_data(as_text=True)
    g = aluno.get(f'/api/grupos/{gid}').get_json()
    assert g['membros'][0]['tem_foto'] is True and g['responsavel']['tem_foto'] is True
    assert aluno.get('/api/professores').get_json()[0]['tem_foto'] is True


# ------------------------------------------------------------------ origem (anti-CSRF) atrás do edge da Vercel
def test_origem_pelo_x_forwarded_host_na_vercel(cfg):
    app = create_app({**cfg})
    app.config['IS_VERCEL'] = True
    c = Cli(app)
    cab = {'Origin': 'https://forum.meudominio.com.br', 'X-Forwarded-Host': 'forum.meudominio.com.br'}
    r = c.post('/api/auth/login', {'email': 'a@b.com', 'senha': 'x'}, headers=cab)
    assert r.status_code == 401                                    # passou da checagem de origem
    r = c.post('/api/auth/login', {'email': 'a@b.com', 'senha': 'x'},
               headers={'Origin': 'https://site-malicioso.com', 'X-Forwarded-Host': 'forum.meudominio.com.br'})
    assert r.status_code == 403


# ------------------------------------------------------------------ vercel.json
def test_vercel_json_coerente():
    from forum import CSP
    with open(os.path.join(RAIZ, 'vercel.json'), encoding='utf-8') as f:
        v = json.load(f)
    cab = {h['key']: h['value'] for bloco in v['headers'] for h in bloco['headers']}
    assert cab['Content-Security-Policy'] == CSP                 # mesmo CSP no Flask e na CDN
    assert 'immutable' not in json.dumps(v)                      # css/js sem hash no nome: nada de cache eterno
    assert v['rewrites'] == [{'source': '/api/(.*)', 'destination': '/api/index'}]


def test_paginas_sem_script_inline():
    """A CSP usa script-src 'self': qualquer <script> inline ou on*= nas páginas seria bloqueado."""
    import re
    for nome in ('index.html', 'login.html'):
        with open(os.path.join(RAIZ, 'public', nome), encoding='utf-8') as f:
            html = f.read()
        assert not re.search(r'<script(?![^>]*\bsrc=)[^>]*>', html), nome
        assert not re.search(r'\son[a-z]+\s*=', html), nome
