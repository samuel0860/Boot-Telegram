---
name: atualizar-app
description: Use em TODA mudança no site/painel/backend do Achadinho Pro (nova tela, campo, regra, plano, texto, endpoint, loja, bot, mensagem de erro). Mantém o app Flutter (/srv/apps/sa/app-boot) igual ao site. Também define que toda resposta, commit, comentário e documento é em português do Brasil.
---

# Regras do projeto Achadinho Pro

## Regra 2 — Sempre em português (Brasil)

Tudo que eu escrevo para o dono é em **português do Brasil**: respostas, resumos, perguntas, mensagens de commit,
comentários no código, textos da interface do site e do app, documentação (`docs/API.md`, `PARIDADE.md`, README).
Nomes de variáveis, rotas e campos da API continuam como já estão no código. Linguagem simples, sem jargão
desnecessário: o dono não é programador.

## Regra 1 — Toda atualização do site tem que chegar no app

O app Flutter fica em **`/srv/apps/sa/app-boot`** (repositório Git separado). Ele usa a mesma conta e os mesmos dados
do site pela API `/api/v1`. Eu posso (e devo) editar os arquivos do app nesta mesma tarefa.

### Fluxo — siga nesta ordem a cada mudança no site

1. **Entender o alcance.** A mudança aparece para o cliente final (dados, tela, regra, texto, plano, limite)?
   - Se for só visual do site (CSS, layout, responsivo) e não mudar dado nem regra: o app não precisa mudar.
     Diga isso em uma linha ("sem efeito no app") e siga.
   - Qualquer outra coisa: continue.
2. **API primeiro** (backend, `api/v1*.py`): se a função ainda não tem endpoint, crie. Mesmas permissões e mesmo
   isolamento entre contas do site (nunca vazar dados de outra conta). Valores que mudam (preço, limite, nome de plano,
   rótulos, textos de ajuda, listas de opções) **vêm do servidor**, nunca fixos no app.
3. **Documentar** em `docs/API.md` (rota, entrada, saída, erros) e cobrir com teste em `tests/`.
4. **App** (`/srv/apps/sa/app-boot`):
   - modelo em `lib/data/models` / repositório em `lib/data/repos`;
   - tela ou ajuste em `lib/features/...` (tela nativa para o dia a dia);
   - teste em `test/` (use respostas reais do servidor de teste em `test/fixtures` quando possível).
5. **Enquanto a tela nativa não existir**, a função precisa aparecer pelo **Painel completo** (WebView já logado).
   Se for página nova e importante, inclua no `WEB_MENU` de `core/app_config.py` (aparece em Menu → "No painel"),
   sem precisar publicar versão nova na loja.
6. **Atualizar `PARIDADE.md`** do app: linha da tabela (Nativa / WebView / Não existe) e a data no topo.
7. **Verificar e salvar:**
   - backend: `make lint` e `make test` (ou `make test-docker`) em `/srv/apps/sa/Boot-Telegram`;
   - app: `export PATH=$HOME/flutter/bin:$PATH` e depois `flutter analyze` (sem avisos) e `flutter test`;
   - commit **em cada repositório**, direto na `main`, mensagem em português, **sem** linha `Co-Authored-By`;
   - **não** dar `git push` nem gerar APK/deploy sem o dono pedir.
8. **Fechar a resposta** dizendo, em português simples: o que mudou no site, o que mudou no app, e o que ele precisa
   fazer (por exemplo: "gere o APK de novo" ou "faça o `git pull` e o `docker compose up -d --build` na produção").

### Quando o app precisa de nova versão na loja

- **Não precisa** (chega sozinho): mudança de dados/regra/texto vinda da API, item novo no `WEB_MENU`, tela nova que já abre
  pelo Painel completo, aviso de manutenção, ligar/desligar tela pelo `features` do `/app/config`.
- **Precisa** (avise o dono): tela nativa nova, mudança de permissão do Android/iOS, plugin novo, mudança de ícone/nome.
  Se a versão do app antigo quebrar com a mudança do servidor, suba `min_version` no `/app/config` e avise.

### Limites que nunca mudam (regras das lojas)

- O app **não vende plano** (sem link de pagamento da Kiwify no iOS; no Android só se `plan_web_link` estiver ligado).
- Excluir conta pelo app e "Entrar com Apple" (iOS) continuam funcionando.
- Nada de dados falsos de demonstração no banco real.

### Cuidados de segurança (sempre)

- Nunca commitar `.env`, `ACESSOS.md`, backups, prints, chaves (`key.properties`, `*.jks`, `google-services.json` real).
- Nunca `docker compose down -v`. Não usar `sudo` no `git pull` do servidor.
- O e-mail do dono é privado: não enviar a serviços externos.
- Erro de produção "Not Found" em rota nova quase sempre é servidor antigo: lembre o dono de atualizar a produção.
