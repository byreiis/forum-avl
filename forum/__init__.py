"""Fábrica da aplicação Flask (usada pelo servidor local e pela função serverless da Vercel)."""
import time

from flask import Flask, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

from forum.auth import bp as auth_bp, origem_permitida
from forum.config import carregar_config
from forum.db import DbError, criar_db
from forum.repo import Repositorio
from forum.routes import bp as api_bp
from forum.service import ServicoForum
from forum.usuarios import bp as usuarios_bp
from forum.admin import bp as admin_bp
from forum.backup import bp as backup_bp
from forum.perfis import bp as perfis_bp
from forum.grupos import bp as grupos_bp


# Mesmos cabeçalhos do vercel.json (lá valem para os arquivos estáticos servidos pela CDN; aqui, para o servidor
# local e para as respostas da API). Mantenha os dois iguais.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
       "font-src 'self' https://fonts.gstatic.com; img-src 'self' data: blob:; media-src 'self' blob: data:; connect-src 'self'; object-src 'none'; "
       "base-uri 'self'; form-action 'self'; frame-ancestors 'none'")


def create_app(overrides=None):
    cfg = carregar_config(overrides)
    app = Flask(__name__, static_folder=cfg['PUBLIC_DIR'], static_url_path='')
    app.config.update(cfg)

    repo = Repositorio(criar_db(cfg))
    if cfg['AUTO_INIT_DB']:
        repo.inicializar()           # só local por padrão; no Turso use scripts/init_db.py
    app.extensions['repo'] = repo
    app.extensions['servico'] = ServicoForum(repo)

    # Migração automática (Vercel): registrada ANTES dos blueprints para rodar antes da checagem de sessão.
    # Só a 1ª requisição de cada instância paga 1 consulta; se o banco falhar, tenta de novo depois de 30 s.
    estado_esquema = {'ok': not cfg['AUTO_MIGRATE'], 'proxima': 0.0}

    @app.before_request
    def _garantir_esquema():
        if estado_esquema['ok'] or not request.path.startswith('/api/'):
            return None
        agora_ = time.monotonic()
        if agora_ < estado_esquema['proxima']:
            return None
        try:
            if repo.garantir_esquema():
                app.logger.warning('Esquema do banco atualizado automaticamente para a versão atual.')
            estado_esquema['ok'] = True
        except DbError as e:
            estado_esquema['proxima'] = agora_ + 30
            app.logger.error('Não foi possível conferir/atualizar o esquema: %s', e)
        return None

    app.register_blueprint(api_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(usuarios_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(backup_bp)
    app.register_blueprint(perfis_bp)
    app.register_blueprint(grupos_bp)

    @app.get('/')
    def index():                      # local; na Vercel o public/ é servido pela CDN
        return send_from_directory(app.static_folder, 'index.html')

    @app.after_request
    def cabecalhos(resp):
        origem = request.headers.get('Origin', '')
        if origem and origem_permitida(origem):
            resp.headers['Access-Control-Allow-Origin'] = origem
            resp.headers['Access-Control-Allow-Credentials'] = 'true'
            resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, X-CSRF-Token'
            resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, PATCH, DELETE, OPTIONS'
            resp.headers['Vary'] = 'Origin'
        resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
        resp.headers.setdefault('Referrer-Policy', 'same-origin')
        resp.headers.setdefault('X-Frame-Options', 'DENY')
        resp.headers.setdefault('Content-Security-Policy', CSP)
        resp.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(self), geolocation=(), payment=(), usb=()')
        resp.headers.setdefault('Cross-Origin-Opener-Policy', 'same-origin')
        if request.path.startswith('/api/'):
            resp.headers.setdefault('Cache-Control', 'no-store')   # mídias do chat definem o próprio cache
        return resp

    @app.errorhandler(HTTPException)
    def erro_http(e):
        if request.path.startswith('/api/'):
            return jsonify(erro=e.description or e.name), e.code
        return e

    @app.errorhandler(DbError)
    def erro_banco(e):
        app.logger.error('Erro de banco: %s', e)
        return jsonify(erro='Banco de dados indisponível. Tente novamente em instantes.'), 503

    @app.errorhandler(Exception)
    def erro_interno(e):
        app.logger.exception('Erro interno')
        return jsonify(erro='Erro interno do servidor.'), 500

    return app
