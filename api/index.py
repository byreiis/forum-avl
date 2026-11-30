"""Funo serverless da Vercel: expe o app Flask (varivel `app` no nvel raiz)."""
import json
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_flask_app = None
_erro_init = None

try:
    from forum import create_app  # noqa: E402
    _flask_app = create_app()
except Exception as _erro:  # noqa: BLE001
    logging.exception('Falha ao iniciar o app')
    _cfg = type(_erro).__name__ == 'ConfigError'
    _msg = (str(_erro) if _cfg else
            'Falha ao iniciar o servidor (%s). Veja os logs da função na Vercel.' % type(_erro).__name__)
    _erro_init = json.dumps({'status': 'erro', 'erro': _msg}, ensure_ascii=False).encode('utf-8')


def app(environ, start_response):
    if _flask_app is not None:
        return _flask_app(environ, start_response)
    start_response('503 Service Unavailable', [
        ('Content-Type', 'application/json; charset=utf-8'),
        ('Content-Length', str(len(_erro_init))),
        ('Cache-Control', 'no-store'),
        ('X-Content-Type-Options', 'nosniff'),
    ])
    return [_erro_init]
