"""Drivers de banco com a MESMA interface:

    db.execute(sql, params) -> Resultado
    db.batch([(sql, params), ...]) -> [Resultado, ...]   # transação atômica (tudo ou nada)
    db.ping() -> dict

* SqliteDb: arquivo local (desenvolvimento/testes). Biblioteca padrão.
* TursoDb : Turso (libSQL) pela API HTTP oficial (/v2/pipeline, protocolo Hrana). Só biblioteca padrão,
            sem dependência nativa — roda bem em função serverless da Vercel.
Cada chamada é independente (sem transação aberta entre chamadas). No Turso, a conexão HTTPS é REAPROVEITADA
(keep-alive) enquanto a instância serverless estiver quente: evita um handshake TLS por consulta.
"""
import base64
import http.client
import json
import sqlite3
import ssl
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit


class DbError(Exception):
    pass


class DbIntegrityError(DbError):
    """Violação de UNIQUE/constraint."""


class Resultado:
    __slots__ = ('rows', 'last_id', 'rowcount')

    def __init__(self, rows=None, last_id=None, rowcount=0):
        self.rows = rows or []
        self.last_id = last_id
        self.rowcount = rowcount


def _classificar(msg):
    m = str(msg).lower()
    return DbIntegrityError(msg) if ('unique' in m or 'constraint' in m) else DbError(msg)


# ============================================================ SQLite local
class SqliteDb:
    modo = 'sqlite'

    def __init__(self, caminho):
        self.caminho = str(caminho)
        if self.caminho != ':memory:':
            Path(self.caminho).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()          # uma conexão por thread, reaproveitada entre chamadas

    def _conectar(self):
        """Abrir o arquivo a cada consulta custava mais que a própria consulta: a conexão fica aberta por thread.
        WAL deixa leitores e escritor trabalharem juntos; synchronous=NORMAL é seguro com WAL (só reduz fsync)."""
        c = getattr(self._local, 'conn', None)
        if c is None:
            c = sqlite3.connect(self.caminho, timeout=10)
            c.row_factory = sqlite3.Row
            if self.caminho != ':memory:':
                try:
                    c.execute('PRAGMA journal_mode=WAL')
                    c.execute('PRAGMA synchronous=NORMAL')
                except sqlite3.Error:
                    pass                          # sistema de arquivos sem suporte a WAL: segue no modo padrão
            self._local.conn = c
        return c

    def _descartar(self):
        c = getattr(self._local, 'conn', None)
        self._local.conn = None
        if c is not None:
            try:
                c.close()
            except sqlite3.Error:
                pass

    @staticmethod
    def _rodar(c, sql, params):
        cur = c.execute(sql, tuple(params))
        rows = [dict(r) for r in cur.fetchall()] if cur.description else []
        return Resultado(rows, cur.lastrowid, cur.rowcount)

    def execute(self, sql, params=()):
        return self.batch([(sql, params)])[0]

    def batch(self, stmts):
        if not stmts:
            return []
        c = self._conectar()
        try:
            out = [self._rodar(c, s, p) for s, p in stmts]
            c.commit()
            return out
        except sqlite3.IntegrityError as e:
            c.rollback()
            raise DbIntegrityError(str(e)) from e
        except sqlite3.Error as e:
            try:
                c.rollback()
            except sqlite3.Error:
                self._descartar()                 # conexão em estado ruim: a próxima chamada abre outra
            raise DbError(str(e)) from e

    def ping(self):
        r = self.execute('SELECT sqlite_version() AS v').rows[0]
        return {'modo': self.modo, 'versao': r['v']}


# ============================================================ Turso (HTTP)
def _arg(v):
    if v is None:
        return {'type': 'null'}
    if isinstance(v, bool):
        return {'type': 'integer', 'value': str(int(v))}
    if isinstance(v, int):
        return {'type': 'integer', 'value': str(v)}
    if isinstance(v, float):
        return {'type': 'float', 'value': v}
    if isinstance(v, (bytes, bytearray)):
        return {'type': 'blob', 'base64': base64.b64encode(bytes(v)).decode()}
    return {'type': 'text', 'value': str(v)}


def _valor(c):
    t = c.get('type')
    if t == 'null':
        return None
    if t == 'integer':
        return int(c['value'])
    if t == 'float':
        return float(c['value'])
    if t == 'blob':
        return base64.b64decode(c.get('base64', ''))
    return c.get('value')


def _stmt(sql, params):
    return {'sql': sql, 'args': [_arg(p) for p in params]}


def _resultado(r):
    cols = [c.get('name') for c in r.get('cols', [])]
    rows = [dict(zip(cols, (_valor(c) for c in linha))) for linha in r.get('rows', [])]
    last = r.get('last_insert_rowid')
    return Resultado(rows, int(last) if last not in (None, '') else None, r.get('affected_row_count') or 0)


_SO_LEITURA = ('SELECT', 'PRAGMA')
# conexão que caiu por ter ficado parada (o servidor fechou o keep-alive) antes de receber a requisição
_CONEXAO_VELHA = (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError,
                  http.client.CannotSendRequest, http.client.BadStatusLine)


def _so_leitura(sql):
    return sql.lstrip().upper().startswith(_SO_LEITURA)


class TursoDb:
    modo = 'turso'
    MAX_OCIOSO = 20          # s: conexão parada há mais tempo que isso é reaberta antes de usar

    def __init__(self, url, token, timeout=10):
        url = (url or '').strip().rstrip('/')
        for pref in ('libsql://', 'wss://', 'ws://'):
            if url.startswith(pref):
                url = 'https://' + url[len(pref):]
        if not url.startswith(('https://', 'http://')):
            raise DbError('TURSO_DATABASE_URL inválida (esperado libsql://nome-org.turso.io).')
        self.base = url
        self.token = (token or '').strip()
        self.timeout = timeout
        p = urlsplit(url)
        if not p.hostname:
            raise DbError('TURSO_DATABASE_URL inválida (esperado libsql://nome-org.turso.io).')
        self._https = p.scheme == 'https'
        self._host, self._port = p.hostname, p.port
        self._caminho = p.path.rstrip('/') + '/v2/pipeline'
        self._ssl = ssl.create_default_context() if self._https else None
        self._local = threading.local()          # uma conexão por thread (seguro com concorrência)

    # ---- conexão HTTP reaproveitável
    def _conexao(self):
        loc = self._local
        c = getattr(loc, 'conn', None)
        if c is not None and time.monotonic() - getattr(loc, 'uso', 0) > self.MAX_OCIOSO:
            self._descartar()
            c = None
        if c is None:
            if self._https:
                c = http.client.HTTPSConnection(self._host, self._port, timeout=self.timeout, context=self._ssl)
            else:
                c = http.client.HTTPConnection(self._host, self._port, timeout=self.timeout)
            loc.conn, loc.nova = c, True
        else:
            loc.nova = False
        return c

    def _descartar(self):
        c = getattr(self._local, 'conn', None)
        self._local.conn = None
        if c is not None:
            try:
                c.close()
            except OSError:
                pass

    def _pipeline(self, requests, leitura=False):
        corpo = json.dumps({'requests': requests + [{'type': 'close'}]}).encode()
        cab = {'Content-Type': 'application/json', 'Content-Length': str(len(corpo)), 'Connection': 'keep-alive'}
        if self.token:
            cab['Authorization'] = 'Bearer ' + self.token
        for tentativa in (1, 2):
            c = self._conexao()
            reaproveitada = not self._local.nova
            try:
                c.request('POST', self._caminho, body=corpo, headers=cab)
                r = c.getresponse()
                dados = r.read()
            except _CONEXAO_VELHA as e:
                self._descartar()
                # Conexão reaproveitada que o servidor já tinha fechado: repete UMA vez. Escrita só é repetida
                # quando a falha foi no envio (o servidor não recebeu nada); leitura pode sempre ser repetida.
                no_envio = isinstance(e, (BrokenPipeError, http.client.CannotSendRequest))
                if tentativa == 1 and reaproveitada and (leitura or no_envio):
                    continue
                raise DbError(f'Falha ao contatar o Turso: {e}') from e
            except (OSError, http.client.HTTPException) as e:     # timeout, DNS, TLS, recusada...
                self._descartar()
                raise DbError(f'Falha ao contatar o Turso: {e}') from e
            self._local.uso = time.monotonic()
            if r.will_close:
                self._descartar()
            if r.status != 200:
                detalhe = dados.decode(errors='replace')[:200]
                raise DbError(f'Turso respondeu HTTP {r.status}: {detalhe}')
            try:
                return json.loads(dados.decode())['results']
            except (ValueError, KeyError, TypeError) as e:
                raise DbError(f'Resposta inválida do Turso: {e}') from e
        raise DbError('Falha ao contatar o Turso.')          # inalcançável (o laço sempre retorna ou lança)

    def execute(self, sql, params=()):
        res = self._pipeline([{'type': 'execute', 'stmt': _stmt(sql, params)}], leitura=_so_leitura(sql))[0]
        if res.get('type') == 'error':
            raise _classificar(res['error'].get('message', 'erro'))
        return _resultado(res['response']['result'])

    def batch(self, stmts):
        """BEGIN + comandos encadeados por condição + COMMIT; ROLLBACK se algum falhar."""
        if not stmts:
            return []
        n = len(stmts)
        passos = [{'stmt': {'sql': 'BEGIN'}}]
        for i, (sql, params) in enumerate(stmts, start=1):
            passos.append({'stmt': _stmt(sql, params), 'condition': {'type': 'ok', 'step': i - 1}})
        passos.append({'stmt': {'sql': 'COMMIT'}, 'condition': {'type': 'ok', 'step': n}})
        passos.append({'stmt': {'sql': 'ROLLBACK'},
                       'condition': {'type': 'not', 'cond': {'type': 'ok', 'step': n + 1}}})
        res = self._pipeline([{'type': 'batch', 'batch': {'steps': passos}}],
                             leitura=all(_so_leitura(s) for s, _ in stmts))[0]
        if res.get('type') == 'error':
            raise _classificar(res['error'].get('message', 'erro'))
        r = res['response']['result']
        erros = r.get('step_errors') or []
        for e in erros[:n + 2]:
            if e:
                raise _classificar(e.get('message', 'erro'))
        return [_resultado(x) for x in (r.get('step_results') or [])[1:n + 1]]

    def ping(self):
        r = self.execute('SELECT sqlite_version() AS v').rows[0]
        return {'modo': self.modo, 'versao': r['v'], 'host': self.base.split('://', 1)[1]}


def criar_db(cfg):
    if cfg.get('TURSO_DATABASE_URL'):
        return TursoDb(cfg['TURSO_DATABASE_URL'], cfg.get('TURSO_AUTH_TOKEN'))
    return SqliteDb(cfg['LOCAL_DB_PATH'])
