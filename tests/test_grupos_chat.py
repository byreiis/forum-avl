"""Grupo de estudos: professor administra os alunos; chat com texto, foto e áudio."""
import base64

import pytest

JPEG = 'data:image/jpeg;base64,' + base64.b64encode(b'\xff\xd8\xff\xe0' + b'\x00' * 200).decode()
WEBM = 'data:audio/webm;codecs=opus;base64,' + base64.b64encode(b'\x1a\x45\xdf\xa3' + b'\x01' * 300).decode()
FALSO = 'data:image/png;base64,' + base64.b64encode(b'<svg onload=alert(1)>').decode()


@pytest.fixture()
def cenario(prof, aluno, criar):
    outro = criar('aluno', 'outro@escola.com')
    prof2 = criar('professor', 'prof2@escola.com')
    gid = prof.post('/api/grupos', {'nome': 'Estruturas de Dados'}).get_json()['id']
    return gid, outro, prof2


def test_aluno_nao_entra_sozinho_e_professor_adiciona(prof, aluno, cenario):
    gid, outro, prof2 = cenario
    assert aluno.post(f'/api/grupos/{gid}/entrar').status_code == 403
    nomes = [c['id'] for c in prof.get(f'/api/grupos/{gid}/candidatos?q=').get_json()]
    assert aluno.id in nomes and outro.id in nomes
    r = prof.post(f'/api/grupos/{gid}/membros', {'usuario_ids': [aluno.id, outro.id]})
    assert r.status_code == 201 and r.get_json()['participantes'] == 2
    assert prof.get(f'/api/grupos/{gid}/candidatos').get_json() == []
    # outro professor e alunos não gerenciam
    assert prof2.post(f'/api/grupos/{gid}/membros', {'usuario_id': aluno.id}).status_code == 403
    assert aluno.get(f'/api/grupos/{gid}/candidatos').status_code == 403
    # só alunos ativos podem ser adicionados
    assert prof.post(f'/api/grupos/{gid}/membros', {'usuario_id': prof2.id}).status_code == 400
    assert prof.post(f'/api/grupos/{gid}/membros', {'usuario_ids': 'x'}).status_code == 400
    assert prof.delete(f'/api/grupos/{gid}/membros/{outro.id}').get_json()['participantes'] == 1
    assert aluno.post(f'/api/grupos/{gid}/sair').status_code == 200


def test_chat_texto_acesso_e_nao_lidas(prof, aluno, admin, cenario):
    gid, outro, prof2 = cenario
    prof.post(f'/api/grupos/{gid}/membros', {'usuario_id': aluno.id})
    assert outro.get(f'/api/grupos/{gid}/mensagens').status_code == 403
    assert prof2.get(f'/api/grupos/{gid}/mensagens').status_code == 403
    assert outro.post(f'/api/grupos/{gid}/mensagens', {'texto': 'oi'}).status_code == 403
    assert aluno.post(f'/api/grupos/{gid}/mensagens', {'texto': '   '}).status_code == 400
    m1 = prof.post(f'/api/grupos/{gid}/mensagens', {'texto': 'Bem-vindos!'}).get_json()
    assert m1['minha'] and m1['tipo'] == 'texto'
    g = [x for x in aluno.get('/api/grupos').get_json() if x['id'] == gid][0]
    assert g['nao_lidas'] == 1 and g['acesso_chat']
    d = aluno.get(f'/api/grupos/{gid}/mensagens').get_json()
    assert [m['texto'] for m in d['itens']] == ['Bem-vindos!'] and not d['itens'][0]['pode_apagar']
    assert [x for x in aluno.get('/api/grupos').get_json() if x['id'] == gid][0]['nao_lidas'] == 0
    # polling incremental
    m2 = aluno.post(f'/api/grupos/{gid}/mensagens', {'texto': 'Obrigado'}).get_json()
    novas = prof.get(f"/api/grupos/{gid}/mensagens?depois={m1['id']}&desde={d['agora']}").get_json()['itens']
    assert [m['id'] for m in novas] == [m2['id']]
    # admin do sistema lê o chat
    assert admin.get(f'/api/grupos/{gid}/mensagens').status_code == 200


def test_apagar_mensagens_e_aviso_no_polling(prof, aluno, cenario):
    gid, outro, _ = cenario
    prof.post(f'/api/grupos/{gid}/membros', {'usuario_ids': [aluno.id, outro.id]})
    m = aluno.post(f'/api/grupos/{gid}/mensagens', {'texto': 'apague'}).get_json()
    d = outro.get(f'/api/grupos/{gid}/mensagens').get_json()
    assert outro.delete(f"/api/grupos/{gid}/mensagens/{m['id']}").status_code == 403
    assert aluno.delete(f"/api/grupos/{gid}/mensagens/{m['id']}").status_code == 200
    novas = outro.get(f"/api/grupos/{gid}/mensagens?depois={m['id']}&desde={d['agora']}").get_json()['itens']
    assert novas and novas[0]['excluida'] and novas[0]['texto'] == ''
    # o professor (adm do grupo) apaga a mensagem de qualquer participante
    m2 = outro.post(f'/api/grupos/{gid}/mensagens', {'texto': 'fora do tema'}).get_json()
    assert prof.delete(f"/api/grupos/{gid}/mensagens/{m2['id']}").status_code == 200


def test_foto_e_audio(prof, aluno, cenario):
    gid, outro, _ = cenario
    prof.post(f'/api/grupos/{gid}/membros', {'usuario_id': aluno.id})
    f = aluno.post(f'/api/grupos/{gid}/mensagens', {'tipo': 'imagem', 'midia': JPEG, 'texto': 'exercício 3'})
    assert f.status_code == 201, f.get_json()
    f = f.get_json()
    assert f['midia_mime'] == 'image/jpeg' and f['texto'] == 'exercício 3'
    a = aluno.post(f'/api/grupos/{gid}/mensagens', {'tipo': 'audio', 'midia': WEBM, 'duracao': 12.3}).get_json()
    assert a['midia_mime'] == 'audio/webm' and a['duracao'] == 12.3
    # a lista não carrega o base64
    lista = prof.get(f'/api/grupos/{gid}/mensagens')
    assert 'AAAA' not in lista.get_data(as_text=True)
    r = prof.get(f"/api/grupos/{gid}/mensagens/{f['id']}/midia")
    assert r.status_code == 200 and r.mimetype == 'image/jpeg' and r.data.startswith(b'\xff\xd8\xff')
    assert 'max-age' in r.headers['Cache-Control']
    assert prof.get(f"/api/grupos/{gid}/mensagens/{a['id']}/midia").mimetype == 'audio/webm'
    assert outro.get(f"/api/grupos/{gid}/mensagens/{f['id']}/midia").status_code == 403
    # assinatura falsa, tipo trocado e formato não aceito são recusados
    assert aluno.post(f'/api/grupos/{gid}/mensagens', {'tipo': 'imagem', 'midia': FALSO}).status_code == 400
    assert aluno.post(f'/api/grupos/{gid}/mensagens', {'tipo': 'imagem', 'midia': WEBM}).status_code == 400
    svg = 'data:image/svg+xml;base64,' + base64.b64encode(b'<svg/>').decode()
    assert aluno.post(f'/api/grupos/{gid}/mensagens', {'tipo': 'imagem', 'midia': svg}).status_code == 400
    # apagada: a mídia some
    aluno.delete(f"/api/grupos/{gid}/mensagens/{f['id']}")
    assert prof.get(f"/api/grupos/{gid}/mensagens/{f['id']}/midia").status_code == 404


def test_foto_grande_passa_do_limite_geral_mas_respeita_o_do_chat(prof, aluno, cenario):
    gid, _, _ = cenario
    prof.post(f'/api/grupos/{gid}/membros', {'usuario_id': aluno.id})
    ok = 'data:image/jpeg;base64,' + base64.b64encode(b'\xff\xd8\xff' + b'\x00' * 950_000).decode()
    assert aluno.post(f'/api/grupos/{gid}/mensagens', {'tipo': 'imagem', 'midia': ok}).status_code == 201
    grande = 'data:image/jpeg;base64,' + base64.b64encode(b'\xff\xd8\xff' + b'\x00' * 1_100_000).decode()
    assert aluno.post(f'/api/grupos/{gid}/mensagens', {'tipo': 'imagem', 'midia': grande}).status_code == 400


def test_excluir_grupo_apaga_o_chat(prof, aluno, cenario):
    gid, _, _ = cenario
    prof.post(f'/api/grupos/{gid}/membros', {'usuario_id': aluno.id})
    prof.post(f'/api/grupos/{gid}/mensagens', {'texto': 'x'})
    assert prof.delete(f'/api/grupos/{gid}').status_code == 200
    db = prof.app.extensions['repo'].db
    assert db.execute('SELECT COUNT(*) AS n FROM grupo_mensagens').rows[0]['n'] == 0


def test_solicitacoes_e_administradores(prof, aluno, admin, cenario):
    gid, outro, prof2 = cenario
    b = f'/api/grupos/{gid}'
    assert prof2.post(f'{b}/admins', {'usuario_id': prof2.id}).status_code == 403
    assert prof.post(f'{b}/solicitar').status_code == 403                      # só aluno solicita
    assert aluno.post(f'{b}/solicitar').status_code == 201
    assert aluno.post(f'{b}/solicitar').status_code == 409                     # sem duplicar
    assert aluno.get(b).get_json()['minha_solicitacao'] == 'pendente'
    sid = prof.get(f'{b}/solicitacoes').get_json()[0]['id']
    assert outro.get(f'{b}/solicitacoes').status_code == 403
    # professor comum (não admin do grupo) não decide
    assert prof2.post(f'{b}/solicitacoes/{sid}/aprovar').status_code == 403
    # responsável promove prof2; ele passa a gerenciar, mas não edita nem define admins
    assert prof.post(f'{b}/admins', {'usuario_id': prof2.id}).status_code == 201
    assert prof2.post(f'{b}/admins', {'usuario_id': prof2.id}).status_code == 403
    assert prof2.patch(b, {'nome': 'Outro nome'}).status_code == 403
    assert prof2.post(f'{b}/solicitacoes/{sid}/aprovar').get_json()['participantes'] == 1
    assert aluno.get(b).get_json()['acesso_chat']
    assert prof2.get(f'{b}/mensagens').status_code == 200
    # recusa + nova solicitação permitida
    assert outro.post(f'{b}/solicitar').status_code == 201
    sid2 = prof2.get(f'{b}/solicitacoes').get_json()[0]['id']
    assert prof2.post(f'{b}/solicitacoes/{sid2}/recusar').status_code == 200
    assert outro.get(b).get_json()['minha_solicitacao'] == 'recusada'
    assert outro.post(f'{b}/solicitar').status_code == 201
    # remover admin revoga o acesso; admin geral continua podendo tudo
    assert prof.delete(f'{b}/admins/{prof2.id}').status_code == 200
    assert prof2.get(f'{b}/solicitacoes').status_code == 403
    assert admin.get(f'{b}/solicitacoes').status_code == 200
