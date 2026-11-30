# Fórum de Dúvidas Acadêmicas — Dicionário de Tags com Árvore AVL

Disciplina **Algoritmos e Estrutura de Dados Avançado** (Anhanguera São Luís — MA, 2026).
Stack: **Python + Flask** (API), **HTML/CSS/JS puro** (front), **Turso (libSQL)** (persistência), **Vercel** (deploy serverless).

## Arquitetura
```
public/            frontend estático (index.html, login.html, css/, js/)   -> CDN da Vercel
api/index.py       função serverless: expõe o app Flask                              -> /api/*
forum/             avl.py (AVL manual, INALTERADA) · service.py · repo.py · db.py · config.py
                   auth.py (sessões, login, permissões) · usuarios.py (gestão de contas) · routes.py (fórum)
scripts/           init_db.py (cria tabelas) · check_connection.py (testa banco)
tests/             ~400 testes (AVL, API, autenticação, permissões e drivers; API roda em SQLite e em Turso simulado)
vercel.json        rewrite /api/* -> api/index ; cabeçalhos de segurança
```
**Serverless e a AVL:** funções da Vercel não guardam estado. O banco (tabela `tags`) é a fonte da verdade; a
cada requisição a árvore AVL manual é **reconstruída em memória** a partir das tags, a operação roda nela
(inserção, busca, remoção, rotações, prefixo) e o resultado é gravado em **uma transação** (tags + tópico + rotações).
O contador de uso é incrementado no SQL (`usage_count = usage_count + 1`), seguro entre instâncias concorrentes.
Limitador de tentativas e rotações também ficam no banco.

**Drivers** (`forum/db.py`, só biblioteca padrão): `SqliteDb` (local) e `TursoDb` (API HTTP `/v2/pipeline` do Turso,
sem dependência nativa). Se `TURSO_DATABASE_URL` estiver vazia, usa SQLite em `data/forum.db`.

## Rodar localmente (VS Code)
```bash
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python run_local.py                                       # http://127.0.0.1:5000
```
Windows/Linux: `run.bat` / `./run.sh` fazem o mesmo. Sem `.env`, usa SQLite local e gera
o `SECRET_KEY` em `data/`. No primeiro acesso, abra o endereço e crie o administrador principal. No VS Code: **Terminal > Run Task** (instalar, iniciar,
criar tabelas, testar conexão, testes) ou **F5** (`.vscode/launch.json`).

## Variáveis de ambiente (`.env.example`)
| Variável | Local | Vercel |
|---|---|---|
| `TURSO_DATABASE_URL` / `TURSO_AUTH_TOKEN` | opcional (vazio = SQLite) | **obrigatório** |
| `SECRET_KEY` | gerado em `data/` se vazio | **obrigatório** |
| `SESSION_MAX_AGE` / `SESSION_IDLE` | 8 h / 2 h | idem (opcional) |
| `AUTO_INIT_DB` | padrão 1 (SQLite) | padrão 0 |
| `AUTO_MIGRATE` | padrão 0 | padrão 1 (confere/aplica o esquema na 1ª requisição) |

## Turso
```bash
turso db create forum-avl
turso db show forum-avl --url          # TURSO_DATABASE_URL  (libsql://...)
turso db tokens create forum-avl       # TURSO_AUTH_TOKEN
```
Coloque os dois no `.env`, depois:
```bash
python scripts/init_db.py                      # cria as tabelas no Turso (idempotente)
python scripts/check_connection.py --remote    # testa conexão + escrita/leitura
python scripts/check_connection.py --local     # idem, em SQLite temporário
```

## Deploy na Vercel
1. Suba o projeto ao GitHub e importe na Vercel (framework: *Other*; sem build command; Output Directory vazio —
   a pasta `public/` é servida automaticamente).
2. Em *Settings > Environment Variables* cadastre `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`, `SECRET_KEY`
   (ex.: `python -c "import secrets;print(secrets.token_hex(32))"`) para **Production e Preview**.
   Variável nova só vale depois de um **Redeploy**.
3. Deploy. As tabelas e migrações são aplicadas **sozinhas** na 1ª requisição (`AUTO_MIGRATE`, ligado por padrão
   na Vercel; depois disso custa 1 consulta por instância). `python scripts/init_db.py` continua funcionando, mas
   não é mais obrigatório.
4. **Abra o site imediatamente e crie o administrador principal** (ver abaixo). Verifique
   `https://SEU-PROJETO.vercel.app/api/health` → `{"status":"ok", ...}`.
5. Desempenho: em *Settings > Functions > Function Region* escolha a região **mais próxima do banco Turso**
   (`turso db show forum-avl` mostra a região). Cada consulta atravessa essa distância.

**Se algo der errado:** se faltar variável, `/api/*` responde `503` com a mensagem dizendo qual (em vez da página
genérica `FUNCTION_INVOCATION_FAILED`) e o motivo aparece em *Deployments > (deploy) > Logs*.
Ao mudar o esquema do banco no código, aumente `SCHEMA_VERSAO` em `forum/repo.py` para as instâncias migrarem.
Teste local do ambiente Vercel: `vercel dev` (usa `.env.local` gerado por `vercel env pull`).

`/api/health` responde 503 com `esquema_pendente` (tabelas não criadas) ou `erro` (banco inacessível).

## Autenticação e permissões
**Primeiro acesso:** enquanto não existe nenhum usuário, `login.html` mostra a criação do **administrador principal**
(`POST /api/auth/setup`). Depois disso a rota responde 409 para sempre e **somente administradores cadastram contas**.
Quem abrir um deploy novo primeiro vira o principal — por isso crie-o logo após o deploy.

| Perfil | Pode |
|---|---|
| **Aluno** | ler tags, dúvidas e membros; publicar dúvidas (o autor é sempre o nome da sessão) |
| **Professor** (verificado) | tudo do aluno + criar tags, ver árvore AVL, rotações, painel e teste de carga |
| **Administrador** | tudo + remover tags, ver logs e gerenciar usuários |

* **Professor precisa de verificação administrativa:** nasce "aguardando verificação" e não consegue entrar até um
  administrador usar *Verificar professor*. A verificação cai se o e-mail mudar, se o perfil mudar ou se for
  revogada (a sessão aberta é derrubada na hora).
* **Administrador principal:** só ele mesmo o altera; ninguém (nem ele) o bloqueia, exclui ou rebaixa — o sistema nunca fica sem administrador.
  Ninguém bloqueia, exclui ou muda o próprio perfil; a própria senha só muda em *Minha conta* (exige a senha atual).
* **Sessões:** cookie `forum_sid` aleatório (256 bits), `HttpOnly`, `SameSite=Strict`, `Secure` em HTTPS; o banco guarda só o
  HMAC dele. Expira em 8 h (absoluto) ou 2 h sem uso, e é revogada ao bloquear, excluir, trocar perfil/senha ou revogar verificação.
  Perfil, status e verificação são relidos do banco **a cada requisição**.
* **Backend nega por padrão:** toda rota `/api/*` exige sessão, exceto `health`, `auth/estado`, `auth/setup` e `auth/login`;
  o perfil exigido é declarado com `@perfis(...)`. Ações que alteram dados exigem o cabeçalho `X-CSRF-Token` e origem do mesmo site.
* **Senhas:** scrypt com sal; mínimo 10 caracteres, letras e números; login com mesma mensagem para e-mail inexistente/senha errada;
  limite de 8 falhas/15 min por IP e 20 por e-mail.
* Contas do fluxo antigo (tabela `admins`) são migradas para administradores por `scripts/init_db.py` (ou ao iniciar, no SQLite local).
* Local com front em outra porta (ex.: Live Server): abra a página com o mesmo host do backend (`127.0.0.1` com `127.0.0.1`),
  senão o navegador não envia o cookie.

## API
| Método | Rota | Acesso |
|---|---|---|
| GET | `/api/health`, `/api/auth/estado` | público |
| POST | `/api/auth/setup` (só sem usuários), `/api/auth/login` | público (8 falhas/15 min por IP) |
| GET/POST | `/api/auth/eu`, `/api/auth/logout`, `/api/auth/senha` | logado |
| GET | `/api/tags`, `/api/tags/autocomplete?q=`, `/api/topicos`, `/api/membros` | logado |
| POST | `/api/topicos` `{titulo, descricao, tags[]}` | logado (20/min por usuário) |
| POST | `/api/tags` | professor, admin |
| GET | `/api/avl`, `/api/avl/rotacoes`, `/api/dashboard` · POST `/api/avl/teste` | professor, admin |
| DELETE | `/api/tags/<nome>` · GET `/api/logs` | admin |
| GET | `/api/grupos`, `/api/grupos/<id>` | logado |
| POST/PATCH/DELETE | `/api/grupos` · `/api/grupos/<id>` | professor verificado (responsável), admin |
| GET | `/api/grupos/<id>/candidatos?q=` · POST `/api/grupos/<id>/membros` `{usuario_ids:[...]}` · DELETE `/api/grupos/<id>/membros/<uid>` | professor responsável, admin |
| POST | `/api/grupos/<id>/sair` | aluno participante |
| GET/POST | `/api/grupos/<id>/mensagens` (`?depois=<id>&desde=<iso>` para as novas · `?antes=<id>` para as antigas) | participantes, professor responsável, admin |
| GET | `/api/grupos/<id>/mensagens/<mid>/midia` · DELETE `/api/grupos/<id>/mensagens/<mid>` | idem (apagar: o autor ou o professor responsável/admin) |
| GET/POST | `/api/usuarios` (listar / cadastrar) | admin |
| GET/PATCH/DELETE | `/api/usuarios/<id>` | admin |
| POST | `/api/usuarios/<id>/bloquear`, `/desbloquear`, `/verificar`, `/revogar-verificacao` | admin |

## Grupos de estudo (chat)
* **O professor responsável é o administrador do grupo:** cria o grupo, **adiciona e remove alunos** (busca por nome/e-mail),
  edita, exclui e apaga qualquer mensagem. Administradores do sistema podem o mesmo em qualquer grupo. Alunos **não entram
  sozinhos** (`/entrar` responde 403); podem sair quando quiserem.
* **Chat** só para participantes, o professor responsável e administradores: texto (até 2.000 caracteres, links clicáveis),
  **fotos** (reduzidas no navegador para até ~1 MB, JPEG) com legenda e **áudios** gravados pelo microfone (até 5 min,
  Opus ~32 kbps). O servidor confere o tipo e a assinatura real do arquivo (nada de SVG/HTML disfarçado).
* **Tempo real na Vercel:** funções serverless não mantêm conexão aberta, então a tela consulta só as mensagens novas
  (`depois=<último id>`) e as apagadas desde a última consulta, em consultas que usam índice. O intervalo é adaptativo:
  3 s com a conversa ativa, subindo até 15 s sem novidade, e **pausa com a aba escondida**. Cada consulta é uma invocação
  na Vercel (Hobby inclui 1 milhão/mês) — dá para uma turma, mas acompanhe em *Usage* se o uso crescer.
* A mídia fica em base64 numa coluna que as listas nunca leem; é servida por `/midia` com cache privado de 1 dia. Contador
  de mensagens não lidas aparece na lista de grupos. Limite: 30 mensagens/min por usuário; corpo de até 2,5 MB só nesta rota (a Vercel recusa acima de 4,5 MB).
* O microfone exige HTTPS (a Vercel já é) e `Permissions-Policy: microphone=(self)` — já configurado no `vercel.json`.

## AVL (resumo)
`forum/avl.py` é a implementação manual original, **sem nenhuma alteração**: nós com ponteiros, altura,
FB = h(esq) − h(dir), rotações LL/RR/LR/RL, remoção com sucessor in-order, prefixo com poda. Busca, inserção e
remoção O(log n); autocomplete O(log n + k). Tags comparadas sem acento/caixa.

## Testes
```bash
python -m pytest -q      # ~400 testes (a suíte de API roda duas vezes: SQLite e Turso simulado)
```
`tests/mock_turso.py` simula o endpoint `/v2/pipeline` do Turso sobre SQLite, então o mesmo conjunto de testes de
API roda com o driver remoto sem rede.

## Desempenho
Na Vercel cada ida ao banco atravessa a rede até o Turso, então o código agrupa as consultas de uma requisição
num único `db.batch(...)` (uma chamada HTTP `/v2/pipeline`) e calcula contagens no próprio SQL:

| Rota | Idas ao banco (antes → agora, incluindo a checagem de sessão) |
|---|---|
| `POST /api/auth/login` | 6 → 2 |
| `GET /api/topicos` (feed) | 5 → 2 |
| `POST /api/topicos` | 8 → 3 |
| curtir / repostar | 5 → 2 |
| `POST /api/topicos/<id>/respostas` | 6 → 3 |
| `GET /api/dashboard` | 12 → 2 |
| `GET /api/perfis/<id>` | 4 → 2 |

* A foto de perfil (base64, até ~200 KB) não trafega mais no login, em `/api/auth/eu` nem no cartão de perfil —
  só o booleano `tem_foto`; a imagem continua em `/api/perfis/<id>/foto`.
* Curtir/repostar e a aprovação/exclusão na moderação rodam em **uma transação** (antes eram comandos soltos).
* Índices novos para autor de tópicos/respostas, notificações, membros de grupo, fila de moderação, limites e sessões.
* SQLite local: conexão reaproveitada por thread, modo WAL. A suíte de testes caiu de ~175 s para ~25 s.

## Limitações conhecidas (próximas etapas)
* Reconstrução da AVL a cada requisição: ideal para centenas/milhares de tags; a forma da árvore após remoções
  pode diferir da anterior (as chaves e contadores são idênticos).
* Sem recuperação de senha por e-mail (um administrador redefine a senha em *Usuários*).
* Sem paginação de tópicos; respostas/visualizações ainda não implementadas.
* O ranking do dashboard ainda usa `sorted()` (fora da AVL).
