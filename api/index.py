"""Função serverless da Vercel: expõe o app Flask (variável `app`).

Se o app não conseguir iniciar (ex.: variável de ambiente faltando), em vez de a função quebrar com a página
genérica FUNCTION_INVOCATION_FAILED, toda chamada a /api/* responde JSON 503 explicando o problema — o front
mostra a mensagem e o motivo aparece também em Vercel > Deployments > Logs.
"""
import json
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from forum import create_app  # noqa: E402

    app = create_app()
except Exception as _erro:  # noqa: BLE001 — qualquer falha na inicialização vira resposta legível
    logging.exception('Falha ao iniciar o app')
    _cfg = type(_erro).__name__ == 'ConfigError'
    _msg = (str(_erro) if _cfg else
            'Falha ao iniciar o servidor (%s). Veja os logs da função na Vercel.' % type(_erro).__name__)
    _corpo = json.dumps({'status': 'erro', 'erro': _msg}, ensure_ascii=False).encode('utf-8')

    def app(environ, start_response):  # WSGI mínimo
        start_response('503 Service Unavailable', [
            ('Content-Type', 'application/json; charset=utf-8'), ('Content-Length', str(len(_corpo))),
            ('Cache-Control', 'no-store'), ('X-Content-Type-Options', 'nosniff')])
        return [_corpo]
