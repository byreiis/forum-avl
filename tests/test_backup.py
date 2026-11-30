"""Backup administrativo: exportação, validação, prévia/confirmação, restauração atômica e histórico."""
import copy
import io
import json
import zipfile

from tests.conftest import SENHA


def _dados(aluno, prof):
    t = aluno.post('/api/topicos', json={'titulo': 'duvida de backup', 'descricao': 'texto', 'tags': ['avl', 'backup']}).get_json()['id']
    r = prof.post(f'/api/topicos/{t}/respostas', json={'conteudo': 'resposta'}).get_json()['id']
    prof.post(f'/api/topicos/{t}/curtir')
    return t, r


def _exportar(admin):
    r = admin.get('/api/admin/backup/exportar?formato=json')
    assert r.status_code == 200 and 'attachment' in r.headers['Content-Disposition']
    return json.loads(r.data)


def _restaurar(admin, b):
    p = admin.post('/api/admin/backup/previa', json={'backup': b}).get_json()
    assert p['ok'], p
    return admin.post('/api/admin/backup/restaurar', json={'backup': b, 'token': p['token'], 'confirmar': True})


def test_somente_admin(anon, aluno, prof):
    assert anon.get('/api/admin/backup/exportar').status_code == 401
    for c in (aluno, prof):
        assert c.get('/api/admin/backup/exportar').status_code == 403
        assert c.post('/api/admin/backup/previa', json={'backup': {}}).status_code == 403
        assert c.get('/api/admin/backup/historico').status_code == 403


def test_exporta_json_e_csv_sem_segredos(admin, aluno, prof, app):
    _dados(aluno, prof)
    b = _exportar(admin)
    assert b['meta']['app'] == 'forum-avl' and b['meta']['contagens']['usuarios'] == 3
    assert not (set(b['tabelas']) & {'sessoes', 'limites', 'meta'})
    assert all('senha' not in u for u in b['tabelas']['usuarios'])
    assert SENHA not in json.dumps(b) and 'scrypt' not in json.dumps(b)
    z = zipfile.ZipFile(io.BytesIO(admin.get('/api/admin/backup/exportar?formato=csv').data))
    assert 'usuarios.csv' in z.namelist() and 'meta.json' in z.namelist()
    assert 'senha' not in z.read('usuarios.csv').decode('utf-8-sig').splitlines()[0].split(',')
    assert admin.get('/api/admin/backup/exportar?formato=xml').status_code == 400


def test_restaura_preserva_relacoes_senha_e_cria_copia_de_seguranca(admin, aluno, prof):
    tid, rid = _dados(aluno, prof)
    b = _exportar(admin)
    assert admin.delete(f'/api/admin/topicos/{tid}').status_code == 200
    assert aluno.get(f'/api/topicos/{tid}').status_code == 404
    r = _restaurar(admin, b)
    assert r.status_code == 200, r.get_json()
    t = aluno.get(f'/api/topicos/{tid}').get_json()
    assert t['titulo'] == 'duvida de backup'
    resp = aluno.get(f'/api/topicos/{tid}/respostas').get_json()
    assert [x['id'] for x in resp] == [rid]
    assert prof.get('/api/topicos').get_json()[0]['curtidas'] == 1
    assert [t['key'] for t in _exportar(admin)['tabelas']['tags']] == [t['key'] for t in b['tabelas']['tags']]
    assert aluno.entrar('aluno@escola.com').status_code == 200            # a senha atual foi mantida
    seg = admin.get('/api/admin/backup/seguranca').get_json()
    assert len(seg) == 1
    copia = json.loads(admin.get(f'/api/admin/backup/seguranca/{seg[0]["id"]}/baixar').data)
    assert 'senha' not in copia['tabelas']['usuarios'][0]
    acoes = [(h['acao'], h['resultado'], h['admin']) for h in admin.get('/api/admin/backup/historico').get_json()]
    assert ('restaurar', 'ok', 'admin@escola.com') in acoes and ('prévia de importação', 'ok', 'admin@escola.com') in acoes


def test_exige_previa_do_mesmo_arquivo_e_confirmacao(admin, aluno, prof):
    _dados(aluno, prof)
    b = _exportar(admin)
    p = admin.post('/api/admin/backup/previa', json={'backup': b}).get_json()
    assert admin.post('/api/admin/backup/restaurar', json={'backup': b, 'token': p['token']}).status_code == 400
    assert admin.post('/api/admin/backup/restaurar', json={'backup': b, 'confirmar': True}).status_code == 409
    outro = copy.deepcopy(b)
    outro['tabelas']['topicos'][0]['titulo'] = 'adulterado depois da prévia'
    assert admin.post('/api/admin/backup/restaurar', json={'backup': outro, 'token': p['token'], 'confirmar': True}).status_code == 409
    assert admin.get('/api/admin/backup/seguranca').get_json() == []         # nada foi feito


def test_validacao_bloqueia_dados_inconsistentes(admin, aluno, prof):
    tid, _ = _dados(aluno, prof)
    b = _exportar(admin)

    def previa(m):
        x = copy.deepcopy(b)
        m(x)
        return admin.post('/api/admin/backup/previa', json={'backup': x}).get_json()

    r = previa(lambda x: x['tabelas']['respostas'][0].update(topico_id=9999))
    assert not r['ok'] and 'token' not in r and any('respostas.topico_id' in e for e in r['erros'])
    assert not previa(lambda x: x['tabelas']['usuarios'][0].update(perfil='root'))['ok']
    assert not previa(lambda x: x['tabelas']['usuarios'].append(dict(x['tabelas']['usuarios'][0])))['ok']
    assert not previa(lambda x: x['tabelas']['usuarios'][0].update(token='x'))['ok']              # coluna desconhecida
    assert not previa(lambda x: x['tabelas'].pop('topicos'))['ok']
    assert not previa(lambda x: x['meta'].update(app='outro'))['ok']
    assert not previa(lambda x: [u.update(perfil='aluno') for u in x['tabelas']['usuarios']])['ok']   # sem admin
    sem_eu = previa(lambda x: x['tabelas']['usuarios'].pop(0))                                     # tira o próprio admin
    assert not sem_eu['ok']
    r = previa(lambda x: x['tabelas']['usuarios'][0].update(senha='hack'))                          # senha do arquivo é ignorada
    assert r['ok'] and any('ignoradas' in a for a in r['avisos'])
    assert admin.post('/api/admin/backup/previa', json={'backup': 'lixo'}).get_json()['ok'] is False
    assert aluno.get(f'/api/topicos/{tid}').status_code == 200


def test_restauracao_atomica_em_falha(admin, aluno, prof, monkeypatch):
    tid, _ = _dados(aluno, prof)
    b = _exportar(admin)
    import forum.backup as bk
    orig = bk._inserts
    monkeypatch.setattr(bk, '_inserts', lambda t, l, extra=None: orig(t, l) + ([('INSERT INTO tabela_que_nao_existe VALUES(1)', ())] if t == 'reposts' else []))
    p = admin.post('/api/admin/backup/previa', json={'backup': b}).get_json()
    r = admin.post('/api/admin/backup/restaurar', json={'backup': b, 'token': p['token'], 'confirmar': True})
    assert r.status_code == 500
    assert aluno.get(f'/api/topicos/{tid}').status_code == 200                # dados intactos
    assert admin.get('/api/admin/backup/seguranca').get_json() == []          # nem a cópia de segurança ficou
    assert any(h['acao'] == 'restaurar' and h['resultado'] == 'falhou' for h in admin.get('/api/admin/backup/historico').get_json())


def test_usuario_inexistente_fica_sem_senha_valida(admin, aluno, prof, criar):
    b = _exportar(admin)
    fantasma = {**b['tabelas']['usuarios'][-1], 'id': 77, 'email': 'fantasma@escola.com', 'nome': 'Fantasma', 'principal': 0}
    b['tabelas']['usuarios'].append(fantasma)
    r = _restaurar(admin, b)
    assert r.status_code == 200 and r.get_json()['usuarios_sem_senha'] == 1
    from tests.conftest import Cli
    c = Cli(admin.app, ip='10.0.9.9')
    assert c.entrar('fantasma@escola.com').status_code in (400, 401)
    assert c.entrar('fantasma@escola.com', '!' + 'a' * 32).status_code in (400, 401)
