"""Repositório: SQL puro sobre o driver (SQLite local ou Turso). Sem estado em memória.

A AVL NÃO é persistida como árvore: o banco guarda as tags (fonte da verdade) e a árvore é reconstruída
a partir delas a cada requisição (ver service.py)."""
import json
import time
from datetime import datetime, timezone

MEMBROS_INICIAIS = [
    'Hugo Leonardo Ribeiro Salomão',
    'Isaque Martins Costa',
    'Marco Túlio Chaves Portela',
    'Wanderson Henrique Reis Luz',
]

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS tags(
        key TEXT PRIMARY KEY, display_name TEXT NOT NULL,
        description TEXT DEFAULT '', usage_count INTEGER DEFAULT 0, criado_em TEXT)""",
    """CREATE TABLE IF NOT EXISTS topicos(
        id INTEGER PRIMARY KEY AUTOINCREMENT, titulo TEXT NOT NULL, descricao TEXT DEFAULT '',
        autor TEXT DEFAULT '', tags TEXT DEFAULT '[]', criado_em TEXT,
        respostas INTEGER DEFAULT 0, visualizacoes INTEGER DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS membros(
        id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT UNIQUE NOT NULL, funcao TEXT DEFAULT 'Integrante')""",
    """CREATE TABLE IF NOT EXISTS logs(
        id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT, usuario TEXT, acao TEXT, resultado TEXT)""",
    """CREATE TABLE IF NOT EXISTS rotacoes(
        id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT, tipo TEXT, no TEXT)""",
    """CREATE TABLE IF NOT EXISTS usuarios(
        id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT NOT NULL, email TEXT UNIQUE NOT NULL,
        senha TEXT NOT NULL,
        perfil TEXT NOT NULL CHECK(perfil IN ('admin','professor','aluno')),
        status TEXT NOT NULL DEFAULT 'ativo' CHECK(status IN ('ativo','bloqueado')),
        verificado INTEGER NOT NULL DEFAULT 0, principal INTEGER NOT NULL DEFAULT 0,
        criado_em TEXT, criado_por INTEGER, verificado_em TEXT, verificado_por INTEGER, ultimo_login TEXT)""",
    # no máximo UM administrador principal (garantido pelo próprio banco, mesmo com cadastros simultâneos)
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_usuarios_principal ON usuarios(principal) WHERE principal = 1",
    # sessões no servidor: guardamos só o HMAC do identificador (o cookie traz o valor original)
    """CREATE TABLE IF NOT EXISTS sessoes(
        id TEXT PRIMARY KEY, usuario_id INTEGER NOT NULL, csrf TEXT NOT NULL,
        criado_em REAL NOT NULL, ultimo_uso REAL NOT NULL, expira_em REAL NOT NULL, ip TEXT, agente TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_sessoes_usuario ON sessoes(usuario_id)",
    # limitador de requisições compartilhado entre instâncias serverless
    """CREATE TABLE IF NOT EXISTS limites(chave TEXT NOT NULL, ts REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_limites ON limites(chave, ts)",
    "CREATE TABLE IF NOT EXISTS respostas(id INTEGER PRIMARY KEY AUTOINCREMENT, topico_id INTEGER NOT NULL, autor TEXT NOT NULL, conteudo TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'publicada', criado_em TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_respostas_topico ON respostas(topico_id, id)",
    "CREATE TABLE IF NOT EXISTS palavras_restritas(id INTEGER PRIMARY KEY AUTOINCREMENT, palavra TEXT UNIQUE NOT NULL, ativo INTEGER NOT NULL DEFAULT 1, criado_em TEXT)",
    "CREATE TABLE IF NOT EXISTS moderacao(id INTEGER PRIMARY KEY AUTOINCREMENT, tipo TEXT NOT NULL, item_id INTEGER NOT NULL, motivo TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pendente', criado_em TEXT, revisado_em TEXT, revisado_por TEXT)",
    "CREATE TABLE IF NOT EXISTS notificacoes(id INTEGER PRIMARY KEY AUTOINCREMENT, usuario_id INTEGER NOT NULL, resposta_id INTEGER NOT NULL, topico_id INTEGER NOT NULL, autor_nome TEXT NOT NULL, lida INTEGER NOT NULL DEFAULT 0, criado_em TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_notif_usuario ON notificacoes(usuario_id, lida, id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_notif_resposta ON notificacoes(resposta_id)",
    "CREATE TABLE IF NOT EXISTS grupos(id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT NOT NULL UNIQUE, descricao TEXT DEFAULT '', criado_em TEXT, criado_por TEXT)",
    "CREATE TABLE IF NOT EXISTS grupo_membros(grupo_id INTEGER NOT NULL, usuario_id INTEGER NOT NULL, PRIMARY KEY(grupo_id, usuario_id))",
    "CREATE TABLE IF NOT EXISTS grupo_admins(grupo_id INTEGER NOT NULL, usuario_id INTEGER NOT NULL, PRIMARY KEY(grupo_id, usuario_id))",
    "CREATE TABLE IF NOT EXISTS grupo_solicitacoes(id INTEGER PRIMARY KEY AUTOINCREMENT, grupo_id INTEGER NOT NULL, usuario_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pendente', criado_em TEXT, decidido_em TEXT, decidido_por INTEGER)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_gsol_pendente ON grupo_solicitacoes(grupo_id, usuario_id) WHERE status='pendente'",
    "CREATE INDEX IF NOT EXISTS idx_gsol_usuario ON grupo_solicitacoes(usuario_id)",
    "CREATE TABLE IF NOT EXISTS curtidas(usuario_id INTEGER NOT NULL, alvo_tipo TEXT NOT NULL, alvo_id INTEGER NOT NULL, criado_em TEXT, PRIMARY KEY(usuario_id, alvo_tipo, alvo_id))",
    "CREATE INDEX IF NOT EXISTS idx_curtidas_alvo ON curtidas(alvo_tipo, alvo_id)",
    "CREATE TABLE IF NOT EXISTS reposts(usuario_id INTEGER NOT NULL, topico_id INTEGER NOT NULL, criado_em TEXT, PRIMARY KEY(usuario_id, topico_id))",
    "CREATE INDEX IF NOT EXISTS idx_reposts_topico ON reposts(topico_id)",
    "CREATE INDEX IF NOT EXISTS idx_moderacao_item ON moderacao(tipo, item_id)",
    # chat dos grupos de estudo: texto, foto ou áudio (a mídia fica em base64 numa coluna que as listas NUNCA leem)
    """CREATE TABLE IF NOT EXISTS grupo_mensagens(
        id INTEGER PRIMARY KEY AUTOINCREMENT, grupo_id INTEGER NOT NULL, autor_id INTEGER,
        tipo TEXT NOT NULL CHECK(tipo IN ('texto','imagem','audio')), texto TEXT NOT NULL DEFAULT '',
        midia_mime TEXT, midia TEXT, duracao REAL, criado_em TEXT,
        excluida INTEGER NOT NULL DEFAULT 0, excluida_em TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_grupo_mensagens ON grupo_mensagens(grupo_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_grupo_mensagens_excl ON grupo_mensagens(grupo_id, excluida_em)",
    # última mensagem lida por usuário em cada grupo (contador de não lidas)
    "CREATE TABLE IF NOT EXISTS grupo_leituras(grupo_id INTEGER NOT NULL, usuario_id INTEGER NOT NULL, ultimo_id INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(grupo_id, usuario_id))",
    # controle interno: versão do esquema já aplicada (usado pela migração automática na Vercel)
    "CREATE TABLE IF NOT EXISTS meta(chave TEXT PRIMARY KEY, valor TEXT)",
    # backup administrativo: histórico das operações e cópias de segurança automáticas (feitas antes de cada restauração)
    "CREATE TABLE IF NOT EXISTS backup_historico(id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT, admin TEXT, acao TEXT, resultado TEXT, detalhes TEXT DEFAULT '')",
    "CREATE TABLE IF NOT EXISTS backups_seguranca(id INTEGER PRIMARY KEY AUTOINCREMENT, criado_em TEXT, criado_por TEXT, motivo TEXT, tamanho INTEGER, checksum TEXT, conteudo TEXT NOT NULL)",
]
# Índices sobre colunas criadas por migração (ALTER TABLE): só podem ser criados DEPOIS dela, em `inicializar`.
INDICES = [
    "CREATE INDEX IF NOT EXISTS idx_topicos_autor ON topicos(autor_id)",
    "CREATE INDEX IF NOT EXISTS idx_respostas_autor ON respostas(autor_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_notif_topico ON notificacoes(topico_id)",
    "CREATE INDEX IF NOT EXISTS idx_grupo_membros_usuario ON grupo_membros(usuario_id)",
    "CREATE INDEX IF NOT EXISTS idx_moderacao_status ON moderacao(status)",
    "CREATE INDEX IF NOT EXISTS idx_limites_ts ON limites(ts)",
    "CREATE INDEX IF NOT EXISTS idx_sessoes_expira ON sessoes(expira_em)",
]
# Aumente quando mudar SCHEMA ou as migrações de `inicializar`: as instâncias na Vercel reaplicam sozinhas.
SCHEMA_VERSAO = '2026.11.6'
TABELAS = ['tags', 'topicos', 'membros', 'logs', 'rotacoes', 'usuarios', 'sessoes', 'limites', 'respostas',
           'palavras_restritas', 'moderacao', 'grupos', 'grupo_membros', 'notificacoes', 'curtidas', 'reposts',
           'grupo_mensagens', 'grupo_leituras', 'backup_historico', 'backups_seguranca']


def agora():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class Repositorio:
    def __init__(self, db):
        self.db = db

    # ---- esquema / saúde
    def _colunas(self, tabela):
        return {r['name'] for r in self.db.execute(f'PRAGMA table_info({tabela})').rows}

    def _add_coluna(self, tabela, nome, tipo, existentes):
        """ALTER TABLE ... ADD COLUMN tolerante: outra instância serverless pode ter criado a coluna agora há pouco.
        Devolve True se esta chamada criou a coluna."""
        if nome in existentes:
            return False
        from forum.db import DbError
        try:
            self.db.execute(f'ALTER TABLE {tabela} ADD COLUMN {nome} {tipo}')
            return True
        except DbError as e:
            if 'duplicate column' in str(e).lower():
                return False
            raise

    def inicializar(self):
        from forum.db import DbError, DbIntegrityError
        self.db.batch([(s, ()) for s in SCHEMA])
        # Migrações aditivas: preservam os dados e não recriam tabelas existentes.
        cols = self._colunas('usuarios')
        for nome, tipo in [('formacao', "TEXT DEFAULT ''"), ('especialidade', "TEXT DEFAULT ''"), ('descricao_profissional', "TEXT DEFAULT ''"),
                           ('foto', "TEXT DEFAULT ''"), ('biografia', "TEXT DEFAULT ''"), ('informacoes', "TEXT DEFAULT ''")]:
            self._add_coluna('usuarios', nome, tipo, cols)
        cols = self._colunas('respostas')
        self._add_coluna('respostas', 'autor_id', 'INTEGER', cols)
        self._add_coluna('respostas', 'parent_id', 'INTEGER', cols)      # resposta a outra resposta
        if self._add_coluna('grupos', 'responsavel_id', 'INTEGER', self._colunas('grupos')):
            self.db.execute('UPDATE grupos SET responsavel_id=(SELECT id FROM usuarios WHERE email=grupos.criado_por)')
        self.db.execute('DELETE FROM grupo_membros WHERE usuario_id NOT IN (SELECT id FROM usuarios) '
                        'OR grupo_id NOT IN (SELECT id FROM grupos)')
        top_cols = self._colunas('topicos')
        if self._add_coluna('topicos', 'autor_id', 'INTEGER', top_cols):
            self.db.execute('UPDATE topicos SET autor_id=(SELECT id FROM usuarios WHERE nome=topicos.autor) WHERE '
                            '(SELECT COUNT(*) FROM usuarios WHERE nome=topicos.autor)=1')
        for nome, tipo in [('oculto', 'INTEGER NOT NULL DEFAULT 0'), ('status_moderacao', "TEXT NOT NULL DEFAULT 'aprovado'")]:
            self._add_coluna('topicos', nome, tipo, top_cols)
        self.db.batch([(s, ()) for s in INDICES])
        try:
            self._migrar_admins_antigos()
        except DbError:
            if 'admins' in self.tabelas_existentes():     # se outra instância já migrou, a tabela sumiu: tudo certo
                raise
        if self.db.execute('SELECT COUNT(*) AS n FROM membros').rows[0]['n'] == 0:
            try:
                self.db.batch([('INSERT INTO membros(nome) VALUES(?)', (n,)) for n in MEMBROS_INICIAIS])
            except DbIntegrityError:
                pass                                      # outra instância inseriu primeiro
        self.db.execute('INSERT OR REPLACE INTO meta(chave, valor) VALUES(?, ?)', ('schema', SCHEMA_VERSAO))

    def versao_esquema(self):
        """Versão gravada no banco, ou None se a tabela meta ainda não existir."""
        from forum.db import DbError
        try:
            rows = self.db.execute("SELECT valor FROM meta WHERE chave='schema'").rows
        except DbError as e:
            if 'no such table' in str(e).lower():
                return None
            raise
        return rows[0]['valor'] if rows else None

    def garantir_esquema(self):
        """Aplica o esquema/migrações só se a versão gravada for diferente da do código. Devolve True se migrou."""
        if self.versao_esquema() == SCHEMA_VERSAO:
            return False
        self.inicializar()
        return True

    def _migrar_admins_antigos(self):
        """Fluxo antigo removido: contas da tabela `admins` viram administradores em `usuarios`
        (o hash da senha é o mesmo; o mais antigo vira o principal) e a tabela é descartada."""
        if 'admins' not in self.tabelas_existentes():
            return
        stmts = []
        if self.contar_usuarios() == 0:
            stmts += [("""INSERT INTO usuarios(nome, email, senha, perfil, status, criado_em)
                          SELECT COALESCE(NULLIF(nome, ''), email), lower(email), senha, 'admin', 'ativo', ?
                          FROM admins ORDER BY id""", (agora(),)),
                      ('UPDATE usuarios SET principal = 1 WHERE id = (SELECT MIN(id) FROM usuarios)', ())]
        self.db.batch(stmts + [('DROP TABLE admins', ())])

    def tabelas_existentes(self):
        rows = self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").rows
        return sorted(r['name'] for r in rows)

    def saude(self):
        info = self.db.ping()
        faltando = [t for t in TABELAS if t not in self.tabelas_existentes()]
        info['esquema_ok'] = not faltando
        if faltando:
            info['tabelas_faltando'] = faltando
        return info

    # ---- tags
    # Ordem de inserção (rowid): é a ordem usada para reconstruir a AVL.
    SQL_TAGS = 'SELECT key, display_name, description, usage_count FROM tags ORDER BY rowid'

    def listar_tags(self):
        return self.db.execute(self.SQL_TAGS).rows

    def contar(self, tabela):
        assert tabela in TABELAS
        return self.db.execute(f'SELECT COUNT(*) AS n FROM {tabela}').rows[0]['n']

    @staticmethod
    def _sql_rotacoes(eventos):
        return [('INSERT INTO rotacoes(data, tipo, no) VALUES(?,?,?)', (agora(), e['tipo'], e['no']))
                for e in eventos]

    def criar_tag(self, chave, nome, descricao, rotacoes):
        """Lança DbIntegrityError se a chave já existir."""
        self.db.batch([('INSERT INTO tags(key, display_name, description, usage_count, criado_em) VALUES(?,?,?,0,?)',
                        (chave, nome, descricao, agora()))] + self._sql_rotacoes(rotacoes))

    def remover_tag(self, chave, rotacoes):
        self.db.batch([('DELETE FROM tags WHERE key=?', (chave,))] + self._sql_rotacoes(rotacoes))

    def editar_tag(self, chave_antiga, chave_nova, nome_antigo, nome, descricao, uso, rotacoes):
        rows=self.db.execute('SELECT id,tags FROM topicos').rows
        stmts=[('UPDATE tags SET key=?,display_name=?,description=? WHERE key=?',(chave_nova,nome,descricao,chave_antiga))]
        for row in rows:
            tags=json.loads(row['tags'] or '[]')
            atualizadas=[nome if str(t).casefold()==nome_antigo.casefold() else t for t in tags]
            if atualizadas!=tags: stmts.append(('UPDATE topicos SET tags=? WHERE id=?',(json.dumps(atualizadas,ensure_ascii=False),row['id'])))
        stmts += self._sql_rotacoes(rotacoes)
        self.db.batch(stmts)

    def criar_topico(self, titulo, descricao, autor, tags, rotacoes, autor_id=None, motivo_moderacao=None, extras=()):
        """Em UMA transação: incrementa/cria as tags, grava o tópico (já oculto e na fila de moderação quando
        `motivo_moderacao` vem preenchido — nunca fica público nem por um instante) e as rotações.
        `tags` = [(chave, nome, descricao)]. O incremento é feito no SQL (seguro entre instâncias)."""
        t = agora()
        stmts = [("""INSERT INTO tags(key, display_name, description, usage_count, criado_em) VALUES(?,?,?,1,?)
                     ON CONFLICT(key) DO UPDATE SET usage_count = usage_count + 1""",
                  (ch, nome, desc, t)) for ch, nome, desc in tags]
        pendente = bool(motivo_moderacao)
        stmts.append(('INSERT INTO topicos(titulo, descricao, autor, tags, criado_em, autor_id, oculto, status_moderacao) '
                      'VALUES(?,?,?,?,?,?,?,?)',
                      (titulo, descricao, autor, json.dumps([n for _, n, _ in tags], ensure_ascii=False), t, autor_id,
                       1 if pendente else 0, 'pendente' if pendente else 'aprovado')))
        # o tópico gravado volta no mesmo batch (SELECT não muda last_insert_rowid(), que segue sendo o do tópico)
        stmts.append(('SELECT * FROM topicos WHERE id=last_insert_rowid()', ()))
        if pendente:      # last_insert_rowid() = id do tópico recém-inserido (mesma conexão/transação)
            stmts.append(("INSERT INTO moderacao(tipo, item_id, motivo, criado_em) VALUES('topico', last_insert_rowid(), ?, ?)",
                          (motivo_moderacao, t)))
        res = self.db.batch(stmts + self._sql_rotacoes(rotacoes) + list(extras))
        return self._topico(res[len(tags) + 1].rows[0])

    # ---- tópicos
    @staticmethod
    def _topico(r):
        d = dict(r)
        d['tags'] = json.loads(d['tags'] or '[]')
        return d

    def listar_topicos(self, incluir_ocultos=False):
        sql = 'SELECT * FROM topicos' + ('' if incluir_ocultos else ' WHERE oculto=0 AND status_moderacao=\'aprovado\'') + ' ORDER BY id DESC'
        return [self._topico(r) for r in self.db.execute(sql).rows]

    # Curtidas, reposts e "autor tem foto" calculados no próprio SELECT (subconsultas sobre índices): o feed
    # inteiro sai em UMA ida ao banco, em vez de 1 + 3. A foto (base64) nunca trafega aqui, só o booleano.
    _SQL_FEED = (
        "SELECT t.*, "
        "(SELECT COUNT(*) FROM curtidas c WHERE c.alvo_tipo='topico' AND c.alvo_id=t.id) AS curtidas, "
        "EXISTS(SELECT 1 FROM curtidas c WHERE c.usuario_id=? AND c.alvo_tipo='topico' AND c.alvo_id=t.id) AS curtiu, "
        "(SELECT COUNT(*) FROM reposts p WHERE p.topico_id=t.id) AS reposts, "
        "EXISTS(SELECT 1 FROM reposts p WHERE p.usuario_id=? AND p.topico_id=t.id) AS repostou, "
        "EXISTS(SELECT 1 FROM usuarios u WHERE u.id=t.autor_id AND COALESCE(u.foto,'')<>'') AS autor_foto "
        "FROM topicos t WHERE t.oculto=0 AND t.status_moderacao='aprovado'")

    @classmethod
    def _topico_feed(cls, r):
        d = cls._topico(r)
        for k in ('curtiu', 'repostou', 'autor_foto'):
            d[k] = bool(d[k])
        return d

    def feed(self, uid, tid=None):
        """Tópicos publicados já com curtidas/reposts/foto do autor (ou só o tópico `tid`)."""
        if tid is None:
            rows = self.db.execute(self._SQL_FEED + ' ORDER BY t.id DESC', (uid, uid)).rows
        else:
            rows = self.db.execute(self._SQL_FEED + ' AND t.id=?', (uid, uid, tid)).rows
        return [self._topico_feed(r) for r in rows]

    def respostas_do_topico(self, tid, uid):
        rows = self.db.execute(
            "SELECT r.id, r.topico_id, r.autor, r.conteudo, r.criado_em, r.autor_id, r.parent_id, "
            "(SELECT COUNT(*) FROM curtidas c WHERE c.alvo_tipo='resposta' AND c.alvo_id=r.id) AS curtidas, "
            "EXISTS(SELECT 1 FROM curtidas c WHERE c.usuario_id=? AND c.alvo_tipo='resposta' AND c.alvo_id=r.id) AS curtiu, "
            "(COALESCE(u.foto,'')<>'') AS autor_foto, u.perfil AS autor_perfil, "
            "(u.perfil='professor' AND COALESCE(u.verificado,0)<>0) AS autor_verificado "
            "FROM respostas r LEFT JOIN usuarios u ON u.id=r.autor_id "
            "WHERE r.topico_id=? AND r.status='publicada' ORDER BY r.id", (uid, tid)).rows
        for r in rows:
            for k in ('curtiu', 'autor_foto', 'autor_verificado'):
                r[k] = bool(r[k])
        return rows

    def alternar(self, tabela, uid, alvo_tipo, alvo_id, existe_sql):
        """Curtir/descurtir ou repostar/desfazer em UMA transação (antes: até 4 idas ao banco).
        Remove se existir; senão insere (changes()=0 = o DELETE não achou nada). `existe_sql` confere se o alvo
        está publicado; se não estiver, nada é alterado. Devolve (existe, total, marcado)."""
        if tabela == 'curtidas':
            filtro, chave, ins = ('usuario_id=? AND alvo_tipo=? AND alvo_id=?', (uid, alvo_tipo, alvo_id),
                                  'INSERT OR IGNORE INTO curtidas(usuario_id,alvo_tipo,alvo_id,criado_em) SELECT ?,?,?,?')
            contagem = ('SELECT COUNT(*) AS n, COALESCE(SUM(usuario_id=?),0) AS eu FROM curtidas '
                        'WHERE alvo_tipo=? AND alvo_id=?', (uid, alvo_tipo, alvo_id))
        else:
            filtro, chave, ins = ('usuario_id=? AND topico_id=?', (uid, alvo_id),
                                  'INSERT OR IGNORE INTO reposts(usuario_id,topico_id,criado_em) SELECT ?,?,?')
            contagem = ('SELECT COUNT(*) AS n, COALESCE(SUM(usuario_id=?),0) AS eu FROM reposts WHERE topico_id=?',
                        (uid, alvo_id))
        res = self.db.batch([
            (f'SELECT EXISTS({existe_sql}) AS ok', (alvo_id,)),
            (f'DELETE FROM {tabela} WHERE {filtro} AND EXISTS({existe_sql})', (*chave, alvo_id)),
            (f'{ins} WHERE changes()=0 AND EXISTS({existe_sql})', (*chave, agora(), alvo_id)),
            contagem,
        ])
        c = res[3].rows[0]
        return bool(res[0].rows[0]['ok']), c['n'], bool(c['eu'])

    # ---- consultas administrativas complementares
    def atividades_recentes(self, limite=12):
        return self.db.execute('SELECT data, usuario, acao, resultado FROM logs ORDER BY id DESC LIMIT ?', (limite,)).rows

    _SQL_CONTAGENS = ("SELECT (SELECT COUNT(*) FROM usuarios) AS usuarios, "
                      "(SELECT COUNT(*) FROM usuarios WHERE perfil='professor') AS professores, "
                      "(SELECT COUNT(*) FROM respostas) AS respostas, (SELECT COUNT(*) FROM grupos) AS grupos, "
                      "(SELECT COUNT(*) FROM moderacao WHERE status='pendente') AS pendentes, "
                      "(SELECT COUNT(*) FROM topicos WHERE oculto=1) AS topicos_ocultos, "
                      "(SELECT COUNT(*) FROM membros) AS membros, (SELECT COUNT(*) FROM topicos) AS topicos")
    _SQL_ROTACOES = 'SELECT tipo, COUNT(*) AS n FROM rotacoes GROUP BY tipo'

    @staticmethod
    def _resumo_rotacoes(rows):
        por_tipo = {'LL': 0, 'RR': 0, 'LR': 0, 'RL': 0}
        for r in rows:
            por_tipo[r['tipo']] = r['n']
        return {'total': sum(por_tipo.values()), 'por_tipo': por_tipo}

    def painel(self):
        """Tudo que o dashboard precisa em UMA ida ao banco (antes: ~11). Devolve (linhas_de_tags, dados)."""
        tags, cont, rot, ativ = self.db.batch([
            (self.SQL_TAGS, ()),
            (self._SQL_CONTAGENS, ()), (self._SQL_ROTACOES, ()),
            ('SELECT data, usuario, acao, resultado FROM logs ORDER BY id DESC LIMIT ?', (12,))])
        return tags.rows, {**cont.rows[0], 'rotacoes': self._resumo_rotacoes(rot.rows), 'atividades': ativ.rows}

    def tags_e_rotacoes(self):
        tags, rot = self.db.batch([(self.SQL_TAGS, ()), (self._SQL_ROTACOES, ())])
        return tags.rows, self._resumo_rotacoes(rot.rows)

    def dashboard_completo(self):
        c, ativ = self.db.batch([(self._SQL_CONTAGENS, ()),
                                 ('SELECT data, usuario, acao, resultado FROM logs ORDER BY id DESC LIMIT ?', (12,))])
        d = {k: c.rows[0][k] for k in ('usuarios', 'professores', 'respostas', 'grupos', 'pendentes', 'topicos_ocultos')}
        return {**d, 'atividades': ativ.rows}

    def registrar_atividade(self, usuario, acao, resultado='ok'):
        self.registrar_log(usuario, acao, resultado)

    def palavras(self):
        return self.db.execute('SELECT * FROM palavras_restritas ORDER BY palavra COLLATE NOCASE').rows

    SQL_PALAVRAS_ATIVAS = ('SELECT palavra FROM palavras_restritas WHERE ativo=1 ORDER BY palavra COLLATE NOCASE', ())

    @staticmethod
    def palavras_no_texto(linhas, texto):
        """`linhas` = resultado de SQL_PALAVRAS_ATIVAS (para buscar junto com outras consultas, numa ida só)."""
        alvo = str(texto or '').casefold()
        return [r['palavra'] for r in linhas if r['palavra'].casefold() in alvo]

    def detectar_palavras(self, texto):
        return self.palavras_no_texto(self.db.execute(*self.SQL_PALAVRAS_ATIVAS).rows, texto)

    # ---- membros
    def listar_membros(self):
        # agrupa no banco (1 linha por autor, não 1 por tópico); casefold em Python porque lower() do SQLite
        # só trata ASCII ("Túlio" x "TÚLIO")
        membros, autores = self.db.batch([('SELECT * FROM membros ORDER BY nome', ()),
                                          ('SELECT autor, COUNT(*) AS n FROM topicos GROUP BY autor', ())])
        por_nome = {}
        for r in autores.rows:
            k = (r['autor'] or '').casefold()
            por_nome[k] = por_nome.get(k, 0) + r['n']
        for m in membros.rows:
            m['n_duvidas'] = por_nome.get(m['nome'].casefold(), 0)
        return membros.rows

    # ---- logs e rotações
    @staticmethod
    def sql_log(usuario, acao, resultado):
        """Comando do log, para ir no mesmo batch da ação (economiza uma ida ao banco)."""
        return ('INSERT INTO logs(data, usuario, acao, resultado) VALUES(?,?,?,?)',
                (agora(), usuario or 'anônimo', acao, resultado))

    def registrar_log(self, usuario, acao, resultado):
        self.db.execute(*self.sql_log(usuario, acao, resultado))

    def listar_logs(self, limite=200):
        return self.db.execute('SELECT * FROM logs ORDER BY id DESC LIMIT ?', (limite,)).rows

    def resumo_rotacoes(self):
        return self._resumo_rotacoes(self.db.execute(self._SQL_ROTACOES).rows)

    # ---- usuários
    _COLS_USUARIO = ('u.id, u.nome, u.email, u.perfil, u.status, u.verificado, u.principal, u.criado_em, '
                     'u.ultimo_login, u.verificado_em, v.nome AS verificado_por_nome')
    _JOIN_USUARIO = 'FROM usuarios u LEFT JOIN usuarios v ON v.id = u.verificado_por'

    def contar_usuarios(self):
        return self.db.execute('SELECT COUNT(*) AS n FROM usuarios').rows[0]['n']

    def criar_principal(self, nome, email, senha_hash):
        """Cria o administrador principal SOMENTE se não existir nenhum usuário (uma única instrução atômica:
        dois cadastros simultâneos não geram dois principais). Devolve o id ou None."""
        r = self.db.execute("""INSERT INTO usuarios(nome, email, senha, perfil, status, verificado, principal, criado_em)
                               SELECT ?, ?, ?, 'admin', 'ativo', 0, 1, ?
                               WHERE NOT EXISTS (SELECT 1 FROM usuarios)""",
                            (nome, email, senha_hash, agora()))
        return r.last_id if r.rowcount else None

    def criar_usuario(self, nome, email, senha_hash, perfil, criado_por):
        """Devolve o id, ou None se o e-mail já existir."""
        from forum.db import DbIntegrityError
        try:
            return self.db.execute(
                'INSERT INTO usuarios(nome, email, senha, perfil, criado_em, criado_por) VALUES(?,?,?,?,?,?)',
                (nome, email, senha_hash, perfil, agora(), criado_por)).last_id
        except DbIntegrityError:
            return None

    # Colunas do login. NUNCA `SELECT *`: a foto (base64 de até ~200 KB) viria junto a cada login pela rede.
    SQL_USUARIO_LOGIN = ('SELECT id, nome, email, senha, perfil, status, verificado, principal '
                         'FROM usuarios WHERE email=?')

    def obter_usuario_por_email(self, email):
        """Dados do login (com hash da senha) — uso interno."""
        rows = self.db.execute(self.SQL_USUARIO_LOGIN, (email,)).rows
        return rows[0] if rows else None

    def tem_foto(self, uid):
        rows = self.db.execute("SELECT (COALESCE(foto,'')<>'') AS f FROM usuarios WHERE id=?", (uid,)).rows
        return bool(rows and rows[0]['f'])

    def obter_usuario(self, uid):
        rows = self.db.execute(f'SELECT {self._COLS_USUARIO} {self._JOIN_USUARIO} WHERE u.id=?', (uid,)).rows
        return rows[0] if rows else None

    # a foto (base64, até ~200 KB) NÃO vai nas listas: o front a busca em /api/perfis/<id>/foto quando tem_foto=1
    _COLS_PERFIL = ("id, nome, (COALESCE(foto,'')<>'') AS tem_foto, biografia, formacao, especialidade, "
                    "descricao_profissional, verificado")

    def perfil_proprio(self, uid):
        rows = self.db.execute('SELECT id, nome, email, perfil, verificado, foto, biografia, informacoes, formacao, '
                               'especialidade, descricao_profissional FROM usuarios WHERE id=?', (uid,)).rows
        return rows[0] if rows else None

    @staticmethod
    def sql_notificar_resposta(resposta_id=None):
        """Avisa o autor da dúvida (aluno/professor) quando um professor verificado tem uma resposta publicada.
        Um único INSERT ... SELECT (as regras ficam no WHERE), para ir no mesmo batch da resposta.
        Sem `resposta_id`, usa a resposta recém-inserida no batch (last_insert_rowid())."""
        alvo, params = ('?', (agora(), resposta_id)) if resposta_id is not None else ('last_insert_rowid()', (agora(),))
        return ("INSERT OR IGNORE INTO notificacoes(usuario_id,resposta_id,topico_id,autor_nome,criado_em) "
                "SELECT t.autor_id, r.id, r.topico_id, r.autor, ? FROM respostas r "
                "JOIN topicos t ON t.id=r.topico_id JOIN usuarios d ON d.id=t.autor_id JOIN usuarios a ON a.id=r.autor_id "
                f"WHERE r.id={alvo} AND r.status='publicada' AND a.perfil='professor' AND a.verificado<>0 "
                "AND t.autor_id<>r.autor_id AND d.perfil IN ('aluno','professor')", params)

    def notificar_resposta(self, resposta_id):
        self.db.execute(*self.sql_notificar_resposta(resposta_id))

    def listar_professores(self):
        return self.db.execute(f"SELECT {self._COLS_PERFIL} FROM usuarios WHERE perfil='professor' AND verificado=1 "
                               "AND status='ativo' ORDER BY nome COLLATE NOCASE").rows

    def obter_professor(self, uid):
        rows = self.db.execute(f"SELECT {self._COLS_PERFIL} FROM usuarios WHERE id=? AND perfil='professor' "
                               "AND verificado=1 AND status='ativo'", (uid,)).rows
        return rows[0] if rows else None

    def listar_usuarios(self, limite=500):
        return self.db.execute(f'SELECT {self._COLS_USUARIO} {self._JOIN_USUARIO} ORDER BY u.principal DESC, u.nome '
                               'COLLATE NOCASE LIMIT ?', (limite,)).rows

    def atualizar_usuario(self, uid, campos, revogar_sessoes=False):
        """`campos`: dict coluna->valor (colunas controladas pelo código, nunca vindas do cliente).
        Devolve False se o e-mail novo já existir."""
        from forum.db import DbIntegrityError
        colunas = {'nome', 'email', 'senha', 'perfil', 'status', 'verificado', 'verificado_em', 'verificado_por',
                   'ultimo_login', 'foto', 'biografia', 'informacoes', 'formacao', 'especialidade',
                   'descricao_profissional'}
        assert campos and set(campos) <= colunas
        stmts = [(f"UPDATE usuarios SET {', '.join(c + '=?' for c in campos)} WHERE id=?", (*campos.values(), uid))]
        if revogar_sessoes:
            stmts.append(('DELETE FROM sessoes WHERE usuario_id=?', (uid,)))
        try:
            self.db.batch(stmts)
            return True
        except DbIntegrityError:
            return False

    @staticmethod
    def sql_limpar_topico(tid):
        """Comandos que removem o que pendura em um tópico (respostas, curtidas, reposts, notificações e a fila de
        moderação das respostas). O chamador acrescenta a exclusão do próprio tópico."""
        resp = 'SELECT id FROM respostas WHERE topico_id=?'
        return [(f"DELETE FROM curtidas WHERE alvo_tipo='resposta' AND alvo_id IN ({resp})", (tid,)),
                (f"DELETE FROM moderacao WHERE tipo='resposta' AND item_id IN ({resp})", (tid,)),
                ("DELETE FROM curtidas WHERE alvo_tipo='topico' AND alvo_id=?", (tid,)),
                ('DELETE FROM reposts WHERE topico_id=?', (tid,)),
                ('DELETE FROM notificacoes WHERE topico_id=?', (tid,)),
                ('DELETE FROM respostas WHERE topico_id=?', (tid,))]

    def excluir_usuario(self, uid):
        self.db.batch([('DELETE FROM sessoes WHERE usuario_id=?', (uid,)),
                       ('DELETE FROM curtidas WHERE usuario_id=?', (uid,)),
                       ('DELETE FROM reposts WHERE usuario_id=?', (uid,)),
                       ('DELETE FROM grupo_membros WHERE usuario_id=?', (uid,)),
                       ('DELETE FROM grupo_leituras WHERE usuario_id=?', (uid,)),
                       ('DELETE FROM notificacoes WHERE usuario_id=?', (uid,)),
                       ('UPDATE grupos SET responsavel_id=NULL WHERE responsavel_id=?', (uid,)),
                       ('DELETE FROM usuarios WHERE id=? AND principal=0', (uid,))])

    # ---- sessões
    @staticmethod
    def sql_sessao(sid, uid, csrf, expira_em, ip, agente):
        t = time.time()
        return [('DELETE FROM sessoes WHERE expira_em < ?', (t,)),      # limpeza oportunista
                ('INSERT INTO sessoes(id, usuario_id, csrf, criado_em, ultimo_uso, expira_em, ip, agente) '
                 'VALUES(?,?,?,?,?,?,?,?)', (sid, uid, csrf, t, t, expira_em, ip, (agente or '')[:200]))]

    def criar_sessao(self, sid, uid, csrf, expira_em, ip, agente, extras=()):
        """`extras`: comandos que vão na mesma transação (ex.: último login + log), numa ida só ao banco."""
        self.db.batch(list(extras) + self.sql_sessao(sid, uid, csrf, expira_em, ip, agente))

    def obter_sessao(self, sid):
        """Sessão + dados ATUAIS do usuário (perfil/status/verificação vêm sempre do banco)."""
        rows = self.db.execute(
            """SELECT s.id AS sid, s.csrf, s.criado_em AS s_criado, s.ultimo_uso, s.expira_em,
                      u.id, u.nome, u.email, u.perfil, u.status, u.verificado, u.principal
               FROM sessoes s JOIN usuarios u ON u.id = s.usuario_id WHERE s.id=?""", (sid,)).rows
        return rows[0] if rows else None

    def tocar_sessao(self, sid):
        self.db.execute('UPDATE sessoes SET ultimo_uso=? WHERE id=?', (time.time(), sid))

    def encerrar_sessao(self, sid):
        self.db.execute('DELETE FROM sessoes WHERE id=?', (sid,))

    def encerrar_sessoes_do_usuario(self, uid, exceto=None):
        if exceto:
            self.db.execute('DELETE FROM sessoes WHERE usuario_id=? AND id<>?', (uid, exceto))
        else:
            self.db.execute('DELETE FROM sessoes WHERE usuario_id=?', (uid,))

    # ---- limitador de requisições (compartilhado entre instâncias)
    @staticmethod
    def sql_contar_limite(escopo, ip, janela):
        return ('SELECT COUNT(*) AS n FROM limites WHERE chave=? AND ts>?', (f'{escopo}:{ip}', time.time() - janela))

    def limite_atingido(self, escopo, ip, janela, maximo):
        return self.db.execute(*self.sql_contar_limite(escopo, ip, janela)).rows[0]['n'] >= maximo

    @staticmethod
    def sql_registrar_limite(*escopos_chaves):
        """Comandos que registram uma tentativa para cada (escopo, chave), com a limpeza das antigas."""
        agora_ts = time.time()
        return [('DELETE FROM limites WHERE ts<?', (agora_ts - 3600,))] + [
            ('INSERT INTO limites(chave, ts) VALUES(?,?)', (f'{e}:{c}', agora_ts)) for e, c in escopos_chaves]

    def registrar_limite(self, escopo, ip):
        self.db.batch(self.sql_registrar_limite((escopo, ip)))
