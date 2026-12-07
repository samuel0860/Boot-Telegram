# API do app (v1)

API JSON que o app Flutter usa. É o mesmo servidor do painel: o que muda no app aparece no site e vice-versa.

- Base: `https://<seu-domínio>/api/v1`
- Formato: JSON, UTF-8
- Dinheiro vem como texto com ponto e 2 casas (`"14.30"`), para não perder centavos. No app, converta com `Decimal`, e não com `double`.
- Datas: ISO 8601 com fuso (`2026-11-30T13:05:00+00:00`). Dias soltos: `2026-11-30`.
- Erros vêm sempre neste formato:

  ```json
  {"detail": {"message": "texto para mostrar ao usuário", "code": "codigo_fixo"}}
  ```

  O app decide o que fazer pelo `code` e mostra o `message` ao usuário. Os erros de validação (422) seguem o formato padrão do FastAPI.

## Configuração do app: `GET /app/config`

Público (não precisa de token). O app lê ao abrir. A resposta pode ficar em cache por 5 minutos (`Cache-Control: public, max-age=300`).

```json
{"min_version": "1.0.0", "latest_version": "1.0.0",
 "store_urls": {"android": "https://play.google.com/store/apps/details?id=br.com.raizdev.achadinhopro", "ios": null},
 "maintenance_message": null,
 "features": {"dashboard": true, "bots": true, "offers": true, "offer_import": true, "finance": true,
              "plan": true, "account": true, "google_login": true, "apple_login": true},
 "web_menu": [{"title": "Lojas e APIs", "icon": "store", "path": "/admin/offers/settings"}],
 "web_base_url": "https://bot.salesstack.tech",
 "terms_url": "https://bot.salesstack.tech/termos", "privacy_url": "https://bot.salesstack.tech/privacidade"}
```

- Versão do app menor que `min_version`: bloqueie e mande atualizar (link de `store_urls`). Menor que `latest_version`: só avise.
- `maintenance_message`: se vier preenchido, mostre o aviso.
- `features`: tela com `false` fica escondida. `google_login` e `apple_login` dizem se o servidor está pronto para Entrar com Google/Apple (esconda o botão se vier `false`).
- `web_menu`: atalhos para telas que só existem no site. Ao tocar, peça o link em `POST /web-session` com o `path` do item e abra no navegador. Ícones usados: `bot`, `store`, `chart`, `sales`, `orders`, `coupon`, `history`, `settings`, `help`. Se chegar um nome que o app não conhece, use um ícone padrão.

Hoje o menu traz: Configurar bots (`/admin/offers/bots`), Lojas e APIs (`/admin/offers/settings`), Estatísticas (`/admin/offers/stats`), Bot de vendas (`/admin/sales-bot`), Pedidos e vendas (`/admin/orders`), Cupons (`/admin/coupons`), Histórico (`/admin/logs`), Minha conta no site (`/admin/account`) e Guia rápido (`/admin/ajuda`).

Versões, links das lojas, aviso de manutenção e telas ligadas são mudados pela equipe da plataforma no site, em **Clientes da plataforma → Aplicativo**, sem publicar versão nova. Os valores iniciais vêm do `.env` (`APP_MIN_VERSION`, `APP_LATEST_VERSION`, `APP_STORE_ANDROID`, `APP_STORE_IOS`).

## Autenticação

1. O app faz login e recebe um `token` (começa com `ap_`). Cada aparelho tem o seu.
2. Envie o token em todas as chamadas: `Authorization: Bearer ap_...`.
3. Guarde o token no armazenamento seguro do aparelho (`flutter_secure_storage`).
4. Cada uso renova o token. Ele expira depois de `API_TOKEN_DAYS` dias (padrão 60) sem uso.
5. Se a resposta for `401`, apague o token e volte para a tela de login.

O token deixa de valer quando:
- o usuário troca a senha;
- o usuário desconecta o aparelho em **Minha conta → Google e aplicativo**;
- a conta (assinatura) é suspensa.

O cookie do painel não serve para a API.

### `POST /auth/signup`: criar conta (plano Grátis)

```json
{"name": "Ana Souza", "email": "ana@email.com", "phone": "(11) 91234-5678", "document": "CPF ou CNPJ",
 "password": "mínimo 10, letras e números", "accept_terms": true, "device": "iPhone de Ana"}
```

Para criar a conta com Google, mande `id_token` (do `google_sign_in`) no lugar de `email` e `password`.

Para criar a conta com Apple, mande `apple_identity_token` (o `identityToken` do `sign_in_with_apple`) no lugar de `email` e `password`. O e-mail vem da Apple e pode ser o e-mail privado dela (`...@privaterelay.appleid.com`): ele é aceito. A Apple só manda o nome no primeiro login, então envie o `name` que o usuário digitou ou que a Apple entregou. Mande só um dos dois: `id_token` ou `apple_identity_token`.

Resposta `201`: igual à do login. A conta já sai logada, com o token do aparelho.

Erros:

| Erro | `code` | Quando |
|---|---|---|
| 422 | `signup_invalid` | Dados com problema. A lista `errors` traz um texto por problema |

Cada e-mail e cada CPF/CNPJ só pode ter uma conta. Mostre os links de `/termos` e `/privacidade` junto da caixa de aceite.

### `POST /auth/login`: usuário e senha

```json
{"username": "dono", "password": "...", "device": "iPhone de Ana", "code": "123456"}
```

`code` só é necessário quando a verificação em duas etapas está ligada. O fluxo é este:
1. Envie sem `code`.
2. Se voltar `401` com `code: "2fa_required"`, peça o código ao usuário.
3. Envie de novo com usuário, senha e o `code`.

Resposta `200`:

```json
{"token": "ap_...", "token_type": "Bearer", "expires_at": "...",
 "user": {"id": 1, "username": "dono", "email": "...", "is_superuser": true, "totp_enabled": false, "google_email": null},
 "account": {"id": 1, "name": "Loja", "plan": "pro"}, "app_name": "ShotPromo"}
```

| Erro | `code` |
|---|---|
| 401 | `invalid_credentials`, `2fa_required`, `2fa_invalid` |
| 429 | `too_many_attempts` |

### `POST /auth/google`: Entrar com Google

No Flutter, use o pacote `google_sign_in` com `serverClientId` igual ao `GOOGLE_CLIENT_ID` (o cliente Web), e pegue o `idToken`:

```json
{"id_token": "<idToken do google_sign_in>", "device": "Pixel 8", "code": "123456"}
```

O servidor confere três coisas: a assinatura do Google, o `aud` (precisa ser um dos IDs configurados) e se o e-mail está verificado.

O primeiro login com Google funciona sozinho quando o e-mail do Google é **o mesmo** e-mail do acesso no painel. Caso contrário, o usuário conecta o Google uma vez pelo site, em **Minha conta → Conectar conta Google**.

A resposta é igual à do login por senha. Possíveis erros:

| Erro | `code` | Quando |
|---|---|---|
| 401 | `google_invalid` | O token do Google não foi aceito |
| 401 | `google_not_linked` | A conta Google não está ligada a nenhum acesso |
| 401 | `2fa_required` | A verificação em duas etapas está ligada |
| 503 | `google_not_configured` | Falta configurar o Google no servidor |

### `POST /auth/apple`: Entrar com Apple

No Flutter, use o pacote `sign_in_with_apple` e pegue o `identityToken`:

```json
{"identity_token": "<identityToken>", "device": "iPhone", "code": "123456", "name": "Ana Souza"}
```

`code` só é necessário com a verificação em duas etapas (mesmo fluxo do login por senha). `name` é opcional e não muda nada no login: guarde-o para o cadastro, caso a resposta seja `apple_not_linked`.

O servidor confere a assinatura da Apple, o emissor (`https://appleid.apple.com`), o `aud` (precisa estar em `APPLE_CLIENT_IDS`; no app é o bundle `br.com.raizdev.achadinhopro`), a validade e se o e-mail está verificado.

O acesso fica ligado ao identificador da Apple. No primeiro login, ele é ligado sozinho quando o e-mail da Apple é **o mesmo** e-mail do acesso no painel. Com o e-mail privado da Apple isso não acontece: o usuário entra com e-mail e senha, ou cria uma conta nova com a Apple.

A resposta é igual à do login por senha. Possíveis erros:

| Erro | `code` | Quando |
|---|---|---|
| 401 | `apple_invalid` | O token da Apple não foi aceito |
| 401 | `apple_not_linked` | A conta Apple não está ligada a nenhum acesso (ou o acesso/conta está desativado) |
| 401 | `2fa_required`, `2fa_invalid` | A verificação em duas etapas está ligada |
| 503 | `apple_not_configured` | Falta configurar `APPLE_CLIENT_IDS` no servidor |

### `POST /auth/logout` → `204`

Desconecta o aparelho atual.

### `GET /me`

Retorna `user`, `account` e `app_name`.

### Cadastro e aceite dos termos (LGPD)

Contas de clientes precisam ter telefone, CPF ou CNPJ e o aceite da versão atual dos Termos e da Política. A resposta do login e do `GET /me` traz:

```json
"signup": {"missing": ["phone", "document", "terms"], "terms_version": "2026-12-01", "terms_accepted_at": null,
           "terms_url": "https://.../termos", "privacy_url": "https://.../privacidade"}
```

Se `missing` não estiver vazio:
1. Mostre a tela de cadastro, com os links dos termos e a caixa de aceite.
2. Envie os dados:

   `POST /signup` → `{"name": "...", "phone": "(11) 91234-5678", "document": "CPF ou CNPJ", "accept_terms": true}`
3. A resposta é igual ao `GET /me`.

Envie só os campos que aparecem em `missing`. Se algum dado estiver errado, volta `422` (`signup_invalid`), com a lista `errors`.

Enquanto o cadastro não estiver completo, as outras chamadas de dados respondem `403` (`signup_required`). `/me`, `/signup`, `/devices` e `/auth/logout` continuam funcionando normalmente.

Quando a versão dos termos muda, `missing` volta a conter `terms`, e o app deve pedir o aceite de novo.

O CPF e o CNPJ chegam sempre mascarados em `account.document` (ex.: `***.982.***-25`).

### Plano: `GET /plans`

O plano é da conta: o que o cliente assina no site vale no app, e vice-versa. O `GET /me` e o login também trazem `plan`.

Resposta: `{"current": {...}, "plans": [...]}`.

`current` traz:
- plano: `key`, `name`, `price`, `max_offer_bots`, `whatsapp`, `paid_until`;
- limite: `daily_posts` (`null` = sem limite);
- uso de hoje: `posts_today`, `posts_left`, `limit_reached`.

Cada item de `plans` traz:
- `key`, `name`, `price`, `tagline`, `features[]`;
- limites: `max_offer_bots`, `whatsapp`, `daily_posts`;
- `checkout_url`: link de pagamento. Abra no navegador. Se vier `null`, o pagamento online ainda não foi configurado.

O plano **Grátis** tem limite de 3 posts por dia, somando todos os bots. Quando o limite é atingido, as ofertas ficam na fila até o dia seguinte. Mostre um aviso com o botão "Ver planos".

### `GET /account/export`

Cópia de todos os dados da conta em JSON (LGPD: acesso e portabilidade).

### `POST /account/delete-request`: pedir a exclusão da conta

Faz o mesmo que **Minha conta → Pedir a exclusão da conta e dos dados** no site.

```json
{"password": "senha do usuário"}
```

- Resposta `200`: igual ao `GET /me`, com `account.deletion_requested_at` preenchido. Pedir de novo não muda a data.
- A equipe confirma por e-mail em até 15 dias. Dados que a lei obriga a guardar (como notas fiscais) ficam pelo prazo legal.
- Funciona mesmo com o cadastro incompleto (`signup.missing`), para quem quer sair sem completar o cadastro.
- Quem criou a conta com Google ou Apple não tem uma senha que conheça. Como no site, precisa criar uma senha antes pelo "Esqueci minha senha" (`POST /auth/forgot` ou no site). Mostre esse caminho quando vier `invalid_password`.

| Erro | `code` | Quando |
|---|---|---|
| 422 | `invalid_password` | Senha errada (ou vazia) |
| 403 | `forbidden` | Não é o administrador principal da conta, ou é a conta principal da plataforma |

### `POST /account/delete-request/cancel`

Corpo vazio. Cancela o pedido. Resposta `200`: igual ao `GET /me`, com `account.deletion_requested_at: null`. Só o administrador principal pode cancelar; os outros recebem `403` (`forbidden`).

### `GET /devices` e `DELETE /devices/{id}`

Lista os aparelhos com o app conectado e desconecta um deles. O item com `"current": true` é o aparelho que fez a chamada.

## Notificações push (FCM)

O app registra o token do aparelho (pacote `firebase_messaging`) e passa a receber, como notificação, os mesmos
alertas que o Telegram já manda ao dono: bot parou, WhatsApp desconectou, falha na busca, loja fora do ar, canais sem
token e problemas de vendas. Mesmo cooldown do Telegram (6 h). O push só liga quando o servidor tem
`FIREBASE_CREDENTIALS_FILE`; sem isso os três endpoints abaixo existem, aceitam o registro e **nada é enviado**.
Todos exigem `Authorization: Bearer`.

### `POST /push/register` → `204`

```json
{"token": "<token do FCM>", "platform": "android"}
```

`platform`: `android` ou `ios`. O token fica no acesso do aparelho. Chamar de novo troca o token (o FCM renova de
tempos em tempos: registre a cada abertura do app e quando `onTokenRefresh` disparar). Um token só pertence a um
aparelho: se aparecer em outro acesso ou conta, sai do anterior. `422` se o token tiver menos de 20 ou mais de 512
caracteres ou a plataforma for outra.

### `DELETE /push/register` → `204`

```json
{"token": "<token do FCM>"}
```

Use ao sair da conta. Sair (`POST /auth/logout`), encerrar o aparelho (`DELETE /devices/{id}`) ou o acesso expirar
também para o push daquele aparelho.

### `POST /push/test`

Manda uma notificação de teste **só aos aparelhos de quem chamou**. Resposta `200`:
`{"enabled": true, "sent": 1}`. `enabled: false` = o servidor está sem credencial do Firebase (nada enviado).

### O que o aparelho recebe

```json
{"notification": {"title": "ShotPromo", "body": "🛑 Bot X: Shopee está fora do ar..."},
 "data": {"type": "offers", "route": "/bots/7"}}
```

`data.type`: `offers`, `sales`, `platform` ou `test`. `data.route`: tela do app a abrir ao tocar (`/bots/{id}`
para alertas de um bot; `/home` nos demais). O texto é o do alerta sem HTML, com até 180 caracteres, e nunca traz
senhas, tokens ou dados de clientes. Os avisos da equipe (saúde da plataforma) só vão aos administradores
principais (superusuários) da conta principal.

## Abrir o painel do site já logado: `POST /web-session`

Para as telas que o app não tem (os itens de `web_menu`). Precisa do token e do cadastro completo.

```json
{"next": "/admin/offers/settings"}
```

Resposta `200`:

```json
{"url": "https://bot.salesstack.tech/admin/app-login?t=wl_...", "expires_at": "2026-12-01T13:05:00+00:00"}
```

1. Abra a `url` no navegador (ou numa aba do app) logo em seguida.
2. O link vale **60 segundos** e **uma única vez**. Peça um novo a cada toque no menu.
3. O site cria a sessão do painel (como o login normal) e abre o caminho de `next`.
4. Se o link estiver vencido, já usado, ou se o acesso/conta estiver desativado, o site abre a tela de login com um aviso.

O link sempre entra no acesso de quem pediu. A verificação em duas etapas não é pedida de novo, porque o app já passou por ela no login.

`next` precisa ser um caminho do painel: `/admin` ou começar com `/admin/` (pode ter `?consulta`). Não pode ter `//`, `\`, `..`, endereço de outro site, espaço ou quebra de linha.

| Erro | `code` | Quando |
|---|---|---|
| 422 | `invalid_next` | `next` fora do painel ou com caracteres proibidos |
| 403 | `signup_required` | Cadastro incompleto |

## Painel

### `GET /dashboard`

Os números da tela inicial:

```json
{"shopee_connected": true, "commission_today": "9.50", "orders_today": 2, "earned_30d": "16.30",
 "posts_24h": 12, "whatsapp_24h": 4, "bots_active": 1, "bots_total": 2, "offers_module_online": true,
 "offers_waiting": 5, "attention": 0, "sales_30d": "0.00", "clients": 1,
 "daily": [{"day": "2026-11-01", "shopee": "0.00", "sales": "0.00", "total": "0.00"}]}
```

Sem a Shopee conectada, `commission_today` e `orders_today` vêm como `null`. Nesse caso, mostre "—".

### `GET /finance?period=mes`

Os valores de `period` são `hoje`, `7`, `30`, `mes` ou `90`. A resposta traz:
- totais: `total`, `confirmed` (garantida), `pending`, `cancelled`, `sales` (vendas do bot), `avg_day`;
- `forecast`: só no período `mes`;
- `daily`: um item por dia (vazio no período `hoje`);
- listas: `products` (os que mais renderam), `published` (os mais divulgados), `stores` e `plans`;
- situação do relatório: `report_error`, e `updated_at` (quando o relatório da Shopee foi lido).

## Bots de promoção

### `GET /bots`

Retorna os cartões da Central. Cada bot traz:
- identificação e situação: `id`, `name`, `is_active`, `level`, `level_label`;
  - `level` vale `ok`, `warn`, `off` ou `setup`;
- `problems`: lista de textos;
- `stores`: lojas ligadas;
- destinos: `telegram_targets`, `whatsapp_targets`;
- números: `posted_24h`, `whatsapp_24h`, `queued`, `waiting`;
- horários: `last_post_at`, `next_search_at`;
- `setup`: passos da configuração (`done`, `required`, `steps[]`); cada passo traz `label`, `done`, `optional`, `href` e `key` (`telegram_token`, `telegram_target`, `store`, `whatsapp`, `active`; campo adicional, estável para o app).

### `POST /bots/{id}/toggle`

Liga ou desliga o bot. Só o administrador principal pode fazer isso; os outros recebem `403` (`forbidden`). Se o bot não tem destino, volta `409` (`no_targets`).

## Bots — configuração completa

Tudo o que a página do bot faz no site (`/admin/offers/bots/...`) também existe aqui. O que o app mostra e o que o site mostra é a mesma coisa: mudou num, aparece no outro.

Regras gerais:
- Bot, destino ou oferta de outra conta responde `404` (`not_found`), igual a um que não existe.
- Ler (`GET`, prévia do modelo, ofertas) vale para todos os acessos da conta. **Mudar a configuração** é só do administrador principal: os outros recebem `403` (`forbidden`). O campo `can_edit` do detalhe e das opções diz se mostra os botões de editar.
- Corpo sempre em JSON. Erro de formulário: `422` com `code` e, quando é de um campo, `errors` com um texto por campo:

  ```json
  {"detail": {"message": "Confira os campos marcados.", "code": "invalid_settings",
              "errors": {"interval_minutes": "Use um valor de 10 a 1440.", "active_hours": "Horário inválido: ..."}}}
  ```
- As ações que mudam o bot respondem `{"message": "texto para mostrar", "bot": {...}}`, em que `bot` é o detalhe atualizado (igual ao `GET /bots/{id}`). Mostre o `message` e troque a tela pelo `bot`.
- Toda mudança vai para o Histórico com `via: "app"`.

### `GET /bots/options`: listas e textos dos formulários

O app não tem listas fixas: lojas, categorias, ordenações, limites, textos de ajuda e marcadores do modelo vêm daqui. Principais chaves:
- `can_edit`, `plan` (`key`, `name`, `max_offer_bots`, `whatsapp`, `daily_posts`);
- `bots`: `count`, `max`, `can_create`, `limit_message` (texto quando o plano não permite mais bots), `name_max_length`;
- `stores[]`: `key` (`shopee`, `mercadolivre`, `amazon`, `tiktok`, `aliexpress`), `name`, `short`, `label`, `account_ready` (a conta da loja está cadastrada), `missing_message`, `settings_web_path`;
- `ml_categories[]` (`id`, `name`), `modes[]`, `rank_by[]` (`value`, `label`, `help`), `sorts.shopee|amazon|tiktok|aliexpress[]` (`value`, `label`);
- `fields.search`: `int` (com `label`, `unit`, `min`, `max`, `default`, `help`), `price`, `bool`, `list` (`max_items`, `max_chars`, `pattern`, `placeholder`), `choice` (`values`), `active_hours`; `fields.whatsapp` (limites do ritmo); `fields.template`;
- `template`: `default_template`, `placeholders[]` (`name`, `token`, `description`), `formatting[]`, `rules[]`;
- `copy_groups[]` (`key`, `label`, `default`), `telegram` (passos do @BotFather, exemplos e limites), `whatsapp` (passos para ler o QR, nomes dos estados, `poll_seconds`, `qr_refresh_seconds`, `max_groups`), `offer_statuses[]`, `offer_targets[]`, `offer_fields`, `help` (pausar todos, copiar, excluir, buscar agora).

### `GET /bots/{id}`: detalhe do bot

Traz tudo o que a página do bot mostra. Com `?whatsapp=1`, inclui também a situação ao vivo do número (`whatsapp.connection`); sem ele, `connection` vem `null` (é mais rápido).

- `id`, `name`, `is_active`, `created_at`, `can_edit`;
- `status`: `level`, `level_label`, `problems[]`, `running`, `ready`, `label` (“Rodando”, “Ligado, mas falta configurar”, “Desligado”), `hint`, `paused_by_all`, `offers_module_online`, `last_post_at`, `next_search_at`, `last_search` (`summary`, `ok`, `by`, `at`) ou `null`;
- `stats`: `posted_24h`, `whatsapp_24h`, `queued`, `waiting`, `posted`, `discarded`, `failed`, `whatsapp_pending`;
- `setup` (igual ao `GET /bots`, cada passo com `section`) e `checklist[]` (`key`, `label`, `done`, `optional`, `section`);
- `flow`: os blocos da aba Fluxo. `chain[]` (gatilho, lojas, filtros, horário, modelo) e `outputs[]` (Telegram, WhatsApp), cada um com `key`, `title`, `subtitle`, `icon`, `status` (`ok`, `warn`, `off`, `lock`), `lines[]`, `hint` e `section` (a tela que abre ao tocar: `search`, `stores`, `filters`, `schedule`, `template`, `telegram`, `whatsapp` ou `plans`); `stores[]` e `problems[]`;
- `stores[]`: `key`, `name`, `enabled` (ligada neste bot), `account_ready`, `missing_message`;
- `search`: os valores da busca e dos filtros, nos mesmos nomes do `PATCH /bots/{id}/search` (listas como listas, preços como texto `"19.90"`);
- `template`: `template`, `is_default`, `default_headline`, `footer`, `preview` (`telegram_html`, `whatsapp_text`);
- `telegram`: `connected`, `username`, `link`, `token_masked` (o token **nunca** vem inteiro), `targets[]` (`id`, `target_id`, `name`, `is_active`), `seen_chats[]` (canais em que o bot foi adicionado e que ainda não são destino: `id`, `title`, `type`, `can_post`);
- `whatsapp`: `available_in_plan`, `instance`, `enabled` (envios ligados), `ready`, `started_at` (início do aquecimento), `groups[]`, `settings`, `limits` (`phase` `aquecimento`/`normal`, `warmup_day`, `daily_cap`, `window_hours`, `window_cap`, `interval_minutes`, `sent_today`, `sent_in_window`, `pending`, `last_sent_at`, `next_allowed_at`) e `connection`;
- `copy_sources[]`: os outros bots da conta (para copiar a configuração).

### Criar, renomear, copiar, excluir

| Rota | Corpo | Resposta | Erros |
|---|---|---|---|
| `POST /bots` | `{"name": "Ofertas Tech"}` | `201` `{message, bot}` | `403 plan_limit`, `422 invalid_name` |
| `PATCH /bots/{id}` | `{"name": "Novo nome"}` | `{message, bot}` | `422 invalid_name` |
| `POST /bots/{id}/copy` | `{"source_id": 2, "groups": ["busca", "post", "whatsapp"]}` | `{message, copied[], bot}` | `422 invalid_copy`, `404` |
| `POST /bots/{id}/delete` | `{"confirm_name": "nome exato do bot"}` | `{"deleted": true, message}` | `422 confirm_name_mismatch` |
| `POST /bots/pause-all` | — | `{count, message}` | |
| `POST /bots/resume-all` | — | `{count, message}`: religa só os que “Pausar todos” desligou | |

Ligar/desligar um bot continua em `POST /bots/{id}/toggle`. Excluir também desconecta o número do WhatsApp do bot.

### Busca e filtros: `PATCH /bots/{id}/search`

Mande só os campos que mudaram. Os nomes, limites e opções estão em `GET /bots/options` → `fields.search`.

```json
{"stores": {"shopee": true, "mercadolivre": false}, "mode": "auto", "interval_minutes": 45,
 "max_posts_per_cycle": 3, "spacing_seconds": 120, "no_repeat_days": 7, "repost_min_drop": 10,
 "diverse": true, "diverse_hours": 72, "active_hours": "08:00-23:00",
 "min_discount": 20, "min_price": "0", "max_price": "250.00", "blocked_words": ["capinha", "usado"],
 "skip_fake": true, "rank_by": "discount", "track_links": false, "ml_require_affiliate": true,
 "categories": ["MLB1051"], "keywords": ["air fryer"], "shopee_keywords": [], "shopee_categories": ["100636"],
 "shopee_sort": "sales", "amazon_keywords": [], "amazon_nodes": [], "amazon_sort": "featured",
 "tiktok_keywords": [], "tiktok_sort": "commission_rate", "tiktok_min_commission": 0,
 "aliexpress_keywords": [], "aliexpress_sort": "orders"}
```

`aliexpress_sort`: `orders` (mais vendidos), `commission`, `relevance`, `price_asc` ou `price_desc`. `stores` aceita também a chave `aliexpress`.

- `active_hours` vazio = 24 horas. Listas de palavras-chave: até 10 itens.
- `diverse` (Produtos diversos): não publica itens iguais ou parecidos (nome com quase as mesmas palavras, de qualquer
  loja) na mesma busca nem em relação ao que saiu nas últimas `diverse_hours` horas, e alterna entre as origens
  (palavra-chave, categoria, loja). `repost_min_drop`: passado `no_repeat_days`, o produto só volta se o preço caiu
  pelo menos esse % desde o último post (0 = volta sempre).
- O resumo da última busca (`status.last_search.summary`) conta as parecidas puladas e as não repetidas por falta de
  queda de preço. Se uma busca automática não mandar nada para a fila, a próxima vem em até 15 min (e não no
  intervalo inteiro).
- Pelo menos uma loja precisa ficar ligada. Campo desconhecido também dá erro.
- Erro: `422 invalid_settings` com `errors` por campo. Com erro, nada é salvo.

### Modelo do post

- `PATCH /bots/{id}/template` → `{"template": "...", "default_headline": "", "footer": "...", "reset": false}`. Campo ausente = mantém. `reset: true` volta ao modelo padrão e à chamada automática. O modelo precisa ter `{link}` e só usar os marcadores de `options.template.placeholders`; senão `422 invalid_template`.
- `POST /bots/{id}/template/preview` → mesmo corpo, sem salvar. Resposta: `{"errors": [], "telegram_html": "...", "whatsapp_text": "..."}`, com um produto de exemplo. Use para a prévia enquanto a pessoa digita. `telegram_html` usa `<b>`, `<i>` e `<s>`; `whatsapp_text` usa `*`, `_` e `~`.

### Telegram

| Rota | Corpo | Erros |
|---|---|---|
| `PUT /bots/{id}/telegram/token` | `{"token": "123456:ABC..."}` | `422 invalid_token` (formato errado ou recusado pelo Telegram), `409 token_in_use` (token do bot de vendas ou já usado em outro bot) |
| `DELETE /bots/{id}/telegram/token` | — | |
| `POST /bots/{id}/targets` | `{"target_id": "@meucanal", "name": "Canal Ofertas"}` → `201` `{message, target, bot}` | `422 invalid_target` |
| `POST /bots/{id}/targets/{target_id}/toggle` | — → `{message, target, bot}` | `404` |
| `DELETE /bots/{id}/targets/{target_id}` | — → `{message, bot}` | `404` |

`target_id` na URL é o `id` do destino (número), não o `@canal`. Para adicionar um canal de `telegram.seen_chats`, mande `{"target_id": "<id>", "name": "<title>"}`. Pausar/remover também serve para os grupos do WhatsApp.

### Testar lojas e buscar agora

- `POST /bots/{id}/test` → `{"ok": false, "results": [{"step": "Mercado Livre · Autenticação", "ok": false, "detail": "..."}]}`.
- `POST /bots/{id}/run` → busca ofertas agora (pode levar até 1 minuto; mostre carregando). Resposta: `{kind, message, summary, collected, eligible, new, queued, suspicious, no_affiliate, errors[]}`. `kind` é `ok`, `warn` ou `error` (cor do aviso).

### Ofertas: restaurar e editar

- `POST /bots/{bot_id}/offers/{offer_id}/restore` → volta a oferta descartada (ou com falha) para “Aguardando”. Resposta: `{message, offer}`. Erro `409 not_restorable` se ela não está descartada nem com falha.
- `PATCH /bots/{bot_id}/offers/{offer_id}` → `{"affiliate_url": "https://meli.la/...", "headline": "BAIXOU", "coupon": "DESC10"}`. Campo ausente (ou `null`) não muda; `""` apaga. Erro `422 invalid_affiliate_url` (precisa começar com `https://`).

`offer` é igual a um item de `GET /offers`, mais `caption_telegram`, `caption_whatsapp` (o post pronto) e `needs_affiliate_link`.

### WhatsApp

| Rota | Corpo | Resposta | Erros |
|---|---|---|---|
| `GET /bots/{id}/whatsapp` (`?qr=1`) | — | bloco `whatsapp` com `connection` | |
| `POST /bots/{id}/whatsapp/connect` | — | bloco `whatsapp` com `connection.qr_image` | `403 plan_upgrade_required`, `503 whatsapp_unavailable` |
| `PUT /bots/{id}/whatsapp/groups` | `{"group_ids": ["1203...@g.us"]}` | `{message, count, bot}` | |
| `PATCH /bots/{id}/whatsapp/settings` | `{"warmup_days": 7, "warmup_per_day": 5, "max_per_window": 5, "window_minutes": 30, "max_per_day": 20, "group_delay_seconds": 10, "max_age_hours": 6}` (só os que mudaram) | `{message, bot}` | `422 invalid_settings` |
| `POST /bots/{id}/whatsapp/toggle` | — | `{message, enabled, bot}` | `409 no_groups` |
| `POST /bots/{id}/whatsapp/test` | `{"group_id": "1203...@g.us"}` | `{message}` | `422 invalid_group`, `502 whatsapp_send_failed` |
| `POST /bots/{id}/whatsapp/warmup/reset` | — | `{message, bot}` | |
| `POST /bots/{id}/whatsapp/logout` | — | `{message, bot}` (os envios ficam pausados) | `503 whatsapp_unavailable` |

`connection` traz:
- `state`: `open` (conectado), `connecting` (esperando o QR), `close`, `missing` (número nunca conectado) ou `unknown` (serviço fora); e `state_label`;
- `connected`, `number` (`+5511...`);
- `available_groups[]`: grupos de que o número participa (`id`, `name`, `size`, `selected`). Só vem com o número conectado;
- `qr_image`: o QR Code como `data:image/png;base64,...`;
- `waiting_qr`, `error`, `poll_seconds` (3) e `qr_refresh_seconds` (20).

Como conectar o número:
1. `POST /bots/{id}/whatsapp/connect`. Mostre `connection.qr_image`: tire o prefixo `data:image/png;base64,`, decodifique o base64 e mostre com `Image.memory`. Mostre também os passos de `options.whatsapp.connect_steps`.
2. A cada `poll_seconds` (3 s), chame `GET /bots/{id}/whatsapp` (sem `qr`; é rápido e não gera QR novo).
3. A cada `qr_refresh_seconds` (20 s), se ainda não conectou, chame `GET /bots/{id}/whatsapp?qr=1` e troque a imagem (o QR do WhatsApp vence).
4. Quando `connection.state` virar `open`, pare de consultar e mostre `available_groups` para escolher. Salve com `PUT /bots/{id}/whatsapp/groups` e ligue os envios com `POST /bots/{id}/whatsapp/toggle`. Os envios só começam com o bot ligado (`POST /bots/{id}/toggle`).

Só o administrador principal recebe o QR (para os outros, `qr_image` vem `null`). O WhatsApp depende do plano (`available_in_plan`).

## Ofertas

### `GET /offers?bot=1&status=new&page=1`

Os valores de `status` são `new` (aguardando), `queued` (na fila), `posted`, `discarded`, `failed` ou `all`. Sem `bot`, a lista é do primeiro bot. As páginas têm 20 itens.

Resposta: `{bot_id, status, page, pages, total, items[]}`. Cada item traz:
- identificação: `offer_id`, `bot_id`, `status`;
- produto: `title`, `store`, `store_name`, `image_url`;
- preço: `price`, `original_price`, `discount_pct`, `price_note`;
- links: `product_url`, `affiliate_url`;
- texto do post: `headline`, `coupon`;
- extras: `free_shipping`, `rating`, `sold`;
- envio: `queued_at`, `posted_at`, `error`, `whatsapp_status`.

### `POST /offers/import`: postar pelo link

```json
{"bot_id": 1, "link": "https://s.shopee.com.br/...", "headline": "", "coupon": "", "target": "prepare"}
```

Os valores de `target` são:
- `prepare`: só prepara (a oferta aparece em `new`);
- `both`, `telegram` ou `whatsapp`: já coloca na fila, na frente das automáticas.

Resposta: `{offer_id, queued, caption, image_url, link, discount_pct}`. O `caption` vem em HTML do Telegram. Se o link não puder ser lido, volta `422` (`import_failed`).

### `POST /bots/{bot_id}/offers/{offer_id}/queue`

Corpo: `{"target": "both"}`. Coloca a oferta na fila de publicação. Possíveis erros:

| Erro | `code` | Quando |
|---|---|---|
| 409 | `affiliate_link_required` | Oferta do Mercado Livre sem link de afiliado |
| 409 | `not_queued` | A oferta já está na fila, ou o bot não tem destino |

### `POST /bots/{bot_id}/offers/{offer_id}/discard`

Descarta a oferta.

## Lojas, estatísticas e conta

Telas nativas para **Lojas e APIs**, **Estatísticas**, **Histórico**, **Minha conta** e **Acessos da conta**. Fazem o mesmo que o site, com as mesmas permissões. Todas precisam do token e do cadastro completo (`403 signup_required` se faltar algo).

- "Administrador principal" é o acesso com `is_superuser: true`. Rotas marcadas com **(principal)** devolvem `403` (`forbidden`) para os outros.
- Erros de validação destas rotas vêm sempre assim (`422`):

  ```json
  {"detail": {"message": "Confira os dados enviados.", "code": "invalid",
              "errors": [{"field": "new_password", "message": "Campo obrigatório."}]}}
  ```

  O `code` muda conforme o caso (`invalid`, `invalid_password`, `weak_password`...); `errors` sempre traz `field` e `message`. Mostre cada `message` embaixo do campo `field` (ou `message` geral quando `field` for `body`).
- Toda alteração fica no Histórico com `via: "app"`.

### Lojas e APIs

#### `GET /stores`

Lista as lojas da conta (contas de afiliado usadas por todos os bots). A lista de lojas, campos, textos e botões vem toda daqui: o app não deve ter nada fixo.

```json
{"can_edit": true, "offers_module_online": false,
 "secrets_note": "As chaves secretas ficam criptografadas e nunca são exibidas de novo.",
 "items": [
  {"key": "mercadolivre", "name": "Mercado Livre", "icon": "key", "status": "configured", "status_label": "configurado",
   "configured": true, "description": "Crie uma aplicação em developers.mercadolivre.com.br e copie o App ID e a Secret Key.",
   "help_url": "https://bot.salesstack.tech/admin/ajuda#mercadolivre", "notes": ["O Mercado Livre não tem API para gerar link de afiliado: ..."],
   "fields": [
     {"key": "ml_app_id", "label": "App ID (Client ID)", "type": "text", "max_length": 64, "keyboard": "number",
      "placeholder": "1234567890123456", "hint": null, "value": "123456"},
     {"key": "ml_secret_key", "label": "Secret Key (Client Secret)", "type": "secret", "max_length": 128, "keyboard": "text",
      "placeholder": "Salvo (••••••••ABCD). Deixe vazio para manter", "hint": null, "value": null, "saved": true, "mask": "••••••••ABCD"}],
   "actions": {"save": true, "test": true, "connect": false, "disconnect": false}, "oauth": null},
  {"key": "amazon", "...": "...", "fields": [
     {"key": "amazon_version", "label": "Versão da credencial", "type": "select", "value": "3.1",
      "options": [{"value": "3.1", "label": "3.1 (credencial nova)"}, {"value": "2.1", "label": "2.1 (credencial antiga)"}]}]},
  {"key": "tiktok", "name": "TikTok Shop", "icon": "play", "status": "app_saved", "status_label": "app salvo · falta conectar",
   "configured": false, "fields": ["..."],
   "actions": {"save": true, "test": false, "connect": true, "disconnect": false},
   "oauth": {"connected": false, "account_name": null, "ready": true,
             "redirect_uri": "https://bot.salesstack.tech/admin/offers/tiktok/callback",
             "steps": ["Em partner.tiktokshop.com, crie um app ...", "No app, cadastre o endereço de retorno ...", "..."]}}]}
```

- Lojas hoje: `mercadolivre`, `shopee`, `amazon`, `tiktok` e `aliexpress`, nesta ordem. A AliExpress usa `aliexpress_app_key`, `aliexpress_app_secret` (segredo) e `aliexpress_tracking_id`; `POST /stores/aliexpress/test` mostra a resposta da AliExpress. Integração escrita pela documentação pública e ainda não validada com conta real.
- `status`: `configured`, `not_configured`, `app_saved` (TikTok: app salvo, falta conectar) ou `connected` (TikTok conectado). Mostre `status_label`.
- Campos: `type` é `text`, `secret`, `select` (com `options`) ou `url`; `keyboard` é `text`, `number` ou `url`.
- Segredo (`type: "secret"`) **nunca** volta: `value` é sempre `null`. `saved` diz se já existe um salvo e `mask` mostra os 4 últimos caracteres.
- Quem não é o administrador principal vê a situação, mas `can_edit` vem `false`, os `value` vêm `null` e as `actions` vêm `false`. Esconda o formulário.
- Ícones usados: `key`, `tag`, `package`, `play`.
- `offers_module_online`: se o processo que busca as ofertas está no ar.

#### `POST /stores/{key}` (principal): salvar

O corpo é um objeto com as chaves de `fields`. Só os campos enviados mudam. Segredo vazio ou ausente mantém o atual; campo de texto vazio apaga o valor.

```json
{"shopee_app_id": "18300001234", "shopee_secret": "nova-senha"}
```

Resposta: `{"message": "Credenciais da Shopee salvas. ...", "store": {...}}`. O `store` vem no mesmo formato de um item de `GET /stores`.

| Erro | `code` | Quando |
|---|---|---|
| 404 | `not_found` | Loja desconhecida |
| 422 | `invalid` | Campo desconhecido, grande demais, App ID não numérico, Partner Tag fora do formato `meusite-20`, versão inválida, link do TikTok sem `https://` |

#### `POST /stores/{key}/test` (principal): testar a conexão

Corpo vazio. Usa as credenciais salvas. Pode demorar alguns segundos.

```json
{"store": "shopee", "ok": false, "results": [
  {"step": "Shopee · Autenticação (AppID + Senha)", "ok": true, "detail": "assinatura aceita"},
  {"step": "Shopee · Busca de ofertas", "ok": false, "detail": "0 produtos"}]}
```

#### TikTok Shop: conectar a conta de criador (OAuth)

Só o TikTok conecta por autorização. O Mercado Livre, a Shopee, a Amazon e a AliExpress usam só as chaves do formulário.

1. Salve `tiktok_app_key`, `tiktok_app_secret` e `tiktok_auth_url` com `POST /stores/tiktok`. No Partner Center do TikTok, o endereço de retorno do app precisa ser o `oauth.redirect_uri`.
2. Quando `actions.connect` for `true`, mostre o botão **Conectar conta de criador** e chame `POST /stores/tiktok/connect` (corpo vazio):

   ```json
   {"url": "https://bot.salesstack.tech/admin/app-login?t=wl_...", "expires_at": "...",
    "redirect_uri": "https://bot.salesstack.tech/admin/offers/tiktok/callback"}
   ```
3. Abra a `url` no navegador **logo em seguida**: vale 60 segundos e uma vez só. Ela entra no site já logado e segue para a autorização do TikTok. Depois de autorizar, o TikTok volta para o site, que conclui a conexão e mostra a tela Lojas e APIs.
4. Quando o usuário voltar para o app, chame `GET /stores` de novo: o TikTok fica com `status: "connected"` e `oauth.account_name`.
5. Plano B (o navegador não voltou para o site): o usuário cola o código, ou o endereço inteiro que o TikTok mostrou, e o app chama `POST /stores/tiktok/code` com `{"code": "..."}`. Se der certo, volta `{"message", "store"}`. Se não, volta `422` (`tiktok_failed`).

`POST /stores/tiktok/disconnect` (corpo vazio) desconecta a conta de criador e devolve `{"message", "store"}`. Mostre o botão quando `actions.disconnect` for `true`. Os bots param de buscar no TikTok.

| Erro | `code` | Quando |
|---|---|---|
| 409 | `tiktok_not_configured` | Falta App Key, App Secret ou link de autorização |
| 422 | `tiktok_failed` | O TikTok recusou o código |

### Estatísticas

#### `GET /stats?bot=1&days=30`

Sem `bot`, mostra todos os bots. `days` vale `7`, `30` ou `90`; outro valor vira `30`. Um `bot` de outra conta ou inexistente devolve `404` (`not_found`).

```json
{"bot_id": null, "days": 7, "periods": [7, 30, 90], "bots": [{"id": 1, "name": "Ofertas Tech"}],
 "stores": [{"key": "mercadolivre", "label": "Mercado Livre"}, {"key": "shopee", "label": "Shopee"},
            {"key": "amazon", "label": "Amazon"}, {"key": "tiktok", "label": "TikTok Shop"}, {"key": "aliexpress", "label": "AliExpress"}],
 "totals": {"telegram": 1, "whatsapp": 0, "avg_discount": 40, "suspicious": 0},
 "daily": [{"day": "2026-11-30", "total": 0, "by_store": {}}, {"day": "2026-12-01", "total": 1, "by_store": {"mercadolivre": 1}}],
 "by_store": [{"key": "mercadolivre", "label": "Mercado Livre", "count": 1, "pct": 100.0}],
 "types": [{"label": "Áudio", "count": 1, "pct": 100.0}],
 "by_bot": [{"label": "Ofertas Tech", "count": 1, "pct": 100.0}],
 "top": [{"offer_id": 1, "title": "Fone Bluetooth", "price": "79.90", "store": "mercadolivre", "store_name": "Mercado Livre",
          "discount_pct": 40, "image_url": "https://...", "product_url": "https://..."}],
 "shopee": {"available": true, "error": null, "updated_at": "2026-12-01T18:46:40+00:00",
   "today": {"orders": 2, "commission": "14.30", "cancelled": 1, "...": "..."},
   "period": {"orders": 3, "commission": "16.30", "cancelled": 1,
              "by_status": [{"label": "Pendente", "count": 2}, {"label": "Concluído", "count": 1}, {"label": "Cancelado", "count": 1}],
              "daily": [{"day": "2026-11-28", "orders": 1, "commission": "2.00"}],
              "groups": [{"bot": "Ofertas Tech", "channel": "Telegram", "hour": "20h", "orders": 1, "commission": "9.50"}],
              "tracked": true,
              "products": [{"name": "Air Fryer Mondial", "qty": 1, "commission": "9.50"}]}}}
```

- `totals`: publicadas no Telegram, enviadas no WhatsApp, desconto médio (`null` = sem dados) e ofertas com desconto suspeito.
- `daily`: uma linha por dia do período (inclui os dias sem post), com a contagem por loja (`by_store`, chaves de `stores`). Serve para o gráfico de colunas empilhadas.
- `pct` vai de 0 a 100 e é relativo ao maior item. Use para a largura da barra.
- `by_bot` vem `null` quando um bot está filtrado.
- `types` tem no máximo 8 itens; o último pode ser "Outros".
- `shopee`: `null` quando a Shopee não está configurada (mostre o convite para Lojas e APIs). Com `available: false`, o relatório não pôde ser lido: mostre `error`. Em `groups`, `"—"` quer dizer que o pedido veio de um link sem marcação. `tracked: false` quer dizer que nenhum pedido tem marcação: sugira ligar "Medir por grupo e horário" no bot.

#### `POST /stats/shopee-refresh?days=30`

O botão "Atualizar agora". Lê o relatório da Shopee na hora, sem esperar o cache de 15 minutos. Resposta: `{"message": "Resultado da Shopee atualizado.", "shopee": {...}}`, com `shopee` no formato acima.

| Erro | `code` | Quando |
|---|---|---|
| 409 | `shopee_not_configured` | Shopee não configurada |
| 502 | `shopee_report_failed` | A Shopee recusou ou não respondeu (o `message` traz o motivo) |

### Histórico: `GET /history?action=&page=1`

O registro de ações da conta, do mais novo para o mais antigo, em páginas de 50 itens. Mostra só a conta do usuário.

```json
{"page": 1, "pages": 3, "total": 120, "action": null, "actions": ["admin_login", "store_credentials_saved", "..."],
 "items": [{"id": 2, "created_at": "2026-12-01T18:46:40+00:00", "action": "admin_login",
            "user": null, "admin": {"id": 1, "username": "dono"}, "order_id": null,
            "ip_address": "200.1.2.3", "details": {"two_factor": false}}]}
```

- `actions` são as opções do filtro. Mande a escolhida em `action`; vazio mostra tudo.
- `user` é o cliente do bot de vendas (`{id, name}`), quando houver.
- `details` é um objeto livre: mostre como chave e valor.

### Minha conta

#### `GET /account`

```json
{"user": {"id": 1, "username": "dono", "email": "dono@loja.com", "is_superuser": true, "role": "Superusuário",
          "last_login_at": "..."},
 "data": {"name": "Loja", "email": "dono@loja.com", "phone": "(11) 91234-5678", "document_kind": "cpf",
          "document": "***.982.***-25", "terms_version": "2026-12-01", "terms_accepted_at": "...", "can_edit": true,
          "terms_url": "https://.../termos", "privacy_url": "https://.../privacidade"},
 "deletion": {"requested_at": null, "can_request": true},
 "two_factor": {"enabled": false, "recommended": true},
 "google": {"available": true, "linked": false, "email": null},
 "apple": {"linked": false, "email": null},
 "telegram": {"linked_ids": [123456789], "env_ids": [], "can_unlink": true, "bot_username": "MinhaLojaBot",
              "link_code": {"code": "AB12CD", "expires_at": "...", "command": "/vincular AB12CD"}},
 "alerts": {"enabled": true, "daily_summary_hour": 21}}
```

- `alerts` vem `null` para quem não é o administrador principal.
- Baixar os dados: `GET /account/export`. Pedir ou cancelar a exclusão: `POST /account/delete-request` (mostre quando `deletion.can_request` for `true`). Aparelhos: `GET /devices`. Essas rotas estão nas seções acima.
- O nome de usuário e o e-mail do acesso não mudam pelo site nem pelo app. `data` é o cadastro da conta.

#### `POST /account/password`

```json
{"current_password": "...", "new_password": "mínimo 10, letras e números"}
```

Resposta: `{"message": "Senha alterada. ...", "app_sessions_ended": 2}`. O app é desconectado nos **outros** aparelhos; o aparelho que trocou a senha continua logado.

| Erro | `code` |
|---|---|
| 422 | `invalid_password` (senha atual errada), `weak_password`, `invalid` |

#### `PATCH /account/data` (principal)

Corrige o cadastro: `{"name": "...", "phone": "(11) 91234-5678", "document": "CPF ou CNPJ"}`. Envie só o que mudou; vazio mantém o valor atual. A resposta é igual ao `GET /account`. Dados inválidos devolvem `422` (`invalid_data`), com `errors` por campo.

#### Verificação em duas etapas

1. `POST /account/2fa/setup` (corpo vazio):

   ```json
   {"secret": "MRIEJKFXW7XHVAZJQJWYJ53UTMHIEQ7E", "secret_formatted": "MRIE JKFX W7XH VAZJ QJWY J53U TMHI EQ7E",
    "otpauth_uri": "otpauth://totp/Telegram%20Vendas%3Adono?secret=MRIE...&issuer=Telegram%20Vendas&digits=6&period=30",
    "setup_token": "gAAAAAB...", "expires_at": "2026-12-01T18:56:40+00:00"}
   ```

   Mostre um QR Code do `otpauth_uri` (no Flutter, `qr_flutter`) e a chave `secret_formatted` para digitar à mão. No celular, também dá para abrir o `otpauth_uri` direto, e o aplicativo autenticador instalado se oferece para salvar.
2. Peça o código de 6 dígitos e envie `POST /account/2fa/confirm` com `{"setup_token": "...", "code": "123456"}`. O `setup_token` vale 10 minutos e só serve para o acesso que o pediu. Resposta: `{"message", "account"}`, com `account.two_factor.enabled: true`. A partir daí, o login pede o código (`2fa_required`).
3. Desligar: `POST /account/2fa/disable` com `{"password": "...", "code": "123456"}`. Resposta: `{"message", "account"}`.

| Erro | `code` | Quando |
|---|---|---|
| 409 | `2fa_already_enabled` / `2fa_not_enabled` | Já está ligada / não está ligada |
| 422 | `2fa_invalid` | Código errado na confirmação. Confira se o horário do celular está automático |
| 422 | `setup_expired` | `setup_token` vencido ou inválido: comece de novo |
| 422 | `invalid_password_or_code` | Senha ou código errados ao desligar |

#### Google

- Conectar: pegue o `idToken` com `google_sign_in` (mesmo `serverClientId` do login) e envie `POST /account/google` com `{"id_token": "..."}`. A partir daí, o usuário entra com Google no site e no app.
- Desconectar: `DELETE /account/google`.
- As duas rotas respondem `{"message", "account"}`. Mostre o botão só quando `google.available` for `true`.

| Erro | `code` | Quando |
|---|---|---|
| 422 | `google_invalid` | O token do Google não foi aceito |
| 409 | `google_in_use` | Essa conta Google já está ligada a outro acesso |
| 503 | `google_not_configured` | Falta configurar o Google no servidor |

#### Telegram e alertas

- `POST /account/telegram/code`: gera o código de vínculo, que vale 15 minutos. Responde igual ao `GET /account`, com `telegram.link_code`. Mostre: "Abra @`bot_username` e envie `command`". Depois de enviar, o usuário toca em atualizar (`GET /account`), e o ID aparece em `linked_ids`.
- `DELETE /account/telegram/{telegram_id}` **(principal)**: desvincula. `404` (`not_found`) se o ID não estiver vinculado. `env_ids` vêm do servidor e não podem ser desvinculados.
- `PUT /account/alerts` **(principal)**: `{"alerts_enabled": true, "daily_summary_hour": 21}`, com a hora de 0 a 23. Responde igual ao `GET /account`.

### Acessos da conta (principal)

#### `GET /admins`

```json
{"items": [{"id": 1, "username": "dono", "email": "dono@loja.com", "is_superuser": true, "role": "superuser",
            "role_label": "Superusuário", "is_active": true, "last_login_at": "...", "created_at": "...",
            "is_me": true, "can_toggle": false}],
 "roles": [{"key": "operator", "label": "Operador", "description": "Consulta tudo, bloqueia usuários e encerra acessos."},
           {"key": "superuser", "label": "Superusuário", "description": "Também gerencia lojas, bots de ofertas, conteúdos e administradores."}],
 "password_rule": "Mínimo 10 caracteres, misturando letras e números.",
 "username_rule": "3 a 64 caracteres: letras, números, _ . -"}
```

#### `POST /admins`: criar acesso

```json
{"username": "ana", "email": "ana@loja.com", "password": "SenhaForte123", "is_superuser": false}
```

Resposta `201`: o item criado. O usuário vai em minúsculas. O novo acesso entra com usuário e senha, e no primeiro login aceita os termos (`signup.missing`).

| Erro | `code` |
|---|---|
| 422 | `invalid_username`, `weak_password`, `invalid` |
| 409 | `already_exists` (usuário ou e-mail já cadastrado) |

#### `PATCH /admins/{id}`: ativar ou desativar

Corpo: `{"is_active": false}`. Resposta: o item atualizado. Um acesso desativado perde na hora o site e o app.

| Erro | `code` | Quando |
|---|---|---|
| 404 | `not_found` | Acesso de outra conta ou inexistente |
| 409 | `cannot_change_self` | Tentou desativar o próprio acesso |

Como no site, o perfil (Operador ou Superusuário) é escolhido só na criação.

## Bot de vendas e catálogo

Tudo o que o painel faz em **Bot de vendas** (`/admin/sales-bot`), **Vendas** (pedidos, transações, assinaturas, clientes, funil, cupons) e **Catálogo** (planos, conteúdos, categorias). O que muda no app aparece no site e vice-versa.

Regras comuns:
- Precisa do token e do cadastro completo (`api_user`). Tudo é da conta do token: IDs de outra conta respondem `404` (`not_found`).
- **Plano sem bot de vendas** (Grátis): todas as rotas abaixo respondem `403` com `code: "plan_required"`, menos o `GET /sales-bot` (que vem com `allowed: false` e o aviso em `upgrade`) e o `DELETE /sales-bot/token`. Mostre o aviso com o botão "Ver planos" (`GET /plans`).
- **Permissões, como no site**: consultar, bloquear/desbloquear cliente e encerrar acesso: qualquer administrador da conta. Token, pagamentos, planos, conteúdos, categorias, cupons e anonimizar cliente: só o administrador principal; os outros recebem `403` (`forbidden`). As respostas trazem `can_edit` (ou `can_anonymize`) para o app esconder os botões.
- **Erros de validação** (`422`) aqui vêm sempre no formato do app, com a lista `errors` (um texto por problema):

  ```json
  {"detail": {"message": "Código inválido: use de 3 a 32 letras, números, - ou _ (sem espaços). O desconto deve ser de 1% a 90%.",
              "code": "coupon_invalid", "errors": ["Código inválido: ...", "O desconto deve ser de 1% a 90%."]}}
  ```

  Corpo com tipo errado ou campo obrigatório faltando: `code: "invalid_request"` (ex.: `"errors": ["Campo code inválido."]`).
- Dinheiro é texto (`"14.30"`). Nos campos de preço o app pode mandar `"14.30"`, `"14,30"` ou número.
- Situações vêm com `status`, `status_label` (texto pronto) e `status_tone` (`ok`, `warn`, `muted`, `danger`, para a cor).
- Listas paginadas (pedidos, transações, assinaturas, clientes) usam 50 por página, como no site: `?page=2`. A resposta traz `page`, `pages`, `total`, `per_page` e `items`.
- Nada é apagado (o site também não apaga): planos, conteúdos, categorias e cupons são ativados/desativados com `toggle`, para preservar o histórico de vendas. O site não envia imagens nem arquivos nesses cadastros: arquivos, fotos e vídeos são o `file_id` do Telegram, digitado em `content_value`.
- Toda alteração entra no histórico (auditoria) com `via: "app"`.

### Bot de vendas

#### `GET /sales-bot`

A página de configuração. Segredos chegam sempre mascarados.

```json
{"allowed": true, "can_edit": true, "plan": {"key": "pro", "name": "Pro"}, "upgrade": null, "online": false,
 "bot": {"connected": true, "username": "LojaMariaVendasBot", "link": "https://t.me/LojaMariaVendasBot",
         "token_masked": "9876…hijk", "from_env": false, "can_remove": true,
         "status": "starting", "status_hint": "ligando… (até 1 minuto)"},
 "payments": {"provider": "mercadopago", "provider_name": "Mercado Pago", "method": "pix", "connected": true,
              "access_token_masked": "APP_USR-…7890", "test_mode": false, "from_env": false,
              "webhook_ready": false, "webhook_secret_masked": null,
              "webhook_url": "https://exemplo.com.br/webhooks/mercadopago/2"},
 "support": "@maria",
 "tiles": [{"key": "bot", "label": "Bot do Telegram", "value": "@LojaMariaVendasBot", "hint": "ligando… (até 1 minuto)", "tone": "amber"},
           {"key": "payments", "label": "Mercado Pago", "value": "conectado", "hint": "o PIX cai na sua conta", "tone": "green"},
           {"key": "webhook", "label": "Aviso de pagamento", "value": "falta a assinatura", "hint": "sem ele a liberação atrasa até 2 min", "tone": "amber"}],
 "catalog": {"plans_active": 1, "products_active": 1, "coupons_active": 1}}
```

- `bot.status`: `online` (no ar), `starting` (token salvo, ligando em até 1 minuto) ou `missing` (sem token).
- `upgrade` (só quando `allowed` é `false`): `{"title": "Disponível no plano Pro", "message": "..."}`.
- `webhook_url`: endereço que o cliente cola em **Mercado Pago → Webhooks** (marcando **Pagamentos**). Vem `null` se o servidor não tem `PUBLIC_BASE_URL` com https.
- `from_env`: o valor vem do `.env` do servidor (só a conta principal). `can_remove` é `false` nesse caso.
- `tiles`: os três quadros do topo da página, com o texto pronto. `tone`: `green`, `amber`, `coral` ou `indigo`.

#### `POST /sales-bot/token`

Corpo: `{"token": "123456789:ABC..."}` (até 100 caracteres). O servidor confere o token no Telegram. Resposta `200`: `{"message": "Bot @X conectado. Ele entra no ar em até 1 minuto.", "sales_bot": {...igual ao GET...}}`.

| Erro | `code` | Quando |
|---|---|---|
| 422 | `token_invalid` | Formato errado, ou o Telegram recusou o token |
| 409 | `token_in_use` | O bot já é um bot de ofertas, ou é o bot de vendas de outra conta |

#### `DELETE /sales-bot/token`

Desconecta o bot. Resposta `200`: `{"message": "...", "sales_bot": {...}}`.

#### `PUT /sales-bot/payments`

```json
{"mp_access_token": "APP_USR-...", "mp_webhook_secret": "assinatura secreta", "support": "@seuusuario"}
```

- Token e assinatura vazios (ou ausentes) **mantêm** o valor atual, como no site. `support` (até 120) é salvo quando é enviado, mesmo vazio.
- Erro `422` (`payments_invalid`): o Access Token precisa começar com `APP_USR-` (produção) ou `TEST-` (teste).
- Resposta `200`: `{"message": "Dados de pagamento salvos.", "sales_bot": {...}}`.

### Conteúdos (o que o cliente recebe): `/products`

- `GET /products` → `{"can_edit": true, "items": [produto...]}`. A lista vem ordenada como no site (por categoria, posição e id); agrupe por `category.name` ("Sem categoria" quando `null`).
- `GET /products/form` → opções do formulário:
  `content_types` (`value`, `label`, `description`, `placeholder`, `icon`), `categories` (`id`, `name`, `is_active`), `defaults` e `limits` (tamanho máximo dos campos).
- `GET /products/{id}` → `{"can_edit": true, "product": {...}}`.
- `POST /products` (`201`) e `PUT /products/{id}` → `{"product": {...}}`. No `PUT`, só os campos enviados mudam.
- `POST /products/{id}/toggle` → `{"id": 1, "is_active": false}`.

Corpo:

```json
{"name": "Grupo VIP", "description": "Novidades toda semana", "category_id": 1, "content_type": "telegram_chat",
 "content_value": "-1001234567890", "sort_order": 0, "is_active": true, "slug": ""}
```

Produto:

```json
{"id": 1, "name": "Grupo", "slug": "grupo", "description": null, "category": {"id": 1, "name": "VIP"},
 "content_type": "telegram_chat", "content_type_label": "Grupo/canal do Telegram", "sort_order": 0, "is_active": true,
 "plans": [{"id": 1, "name": "Mensal", "is_active": true}],
 "created_at": "2026-12-01T18:49:04.457196+00:00", "updated_at": "2026-12-01T18:49:04.457196+00:00",
 "content_value": "-1001234567890"}
```

- `content_value` (o conteúdo privado) só vem para o administrador principal, como no site. Os outros não recebem o campo.
- `plans` vazio: o conteúdo não está em nenhum plano (o site mostra "não está em nenhum plano").
- `content_type`: `telegram_chat`, `link`, `file`, `photo`, `video` ou `text`.

Validações (`422`, `product_invalid`): nome obrigatório; slug inválido ou repetido ("Já existe um conteúdo com este slug."); tipo inválido; categoria que não existe na conta; conteúdo vazio; grupo/canal precisa ser o ID numérico (`-100...`); link precisa começar com `https://`; posição inválida.

### Planos do bot (o que o cliente compra): `/sales-plans`

`/plans` é o plano da plataforma (assinatura do cliente). Os planos vendidos pelo bot ficam em `/sales-plans`.

- `GET /sales-plans` → `{"can_edit", "items": [plano...], "note": "Planos não são apagados..."}`.
- `GET /sales-plans/form` → `access_types` (`value`, `label`, `description`), `products` (`id`, `name`, `is_active`, `category`), `defaults`, `limits`.
- `GET /sales-plans/{id}` → `{"can_edit", "plan": {...}}`.
- `POST /sales-plans` (`201`) e `PUT /sales-plans/{id}` → `{"plan": {...}}`. No `PUT`, só os campos enviados mudam; `product_ids` enviado substitui a lista inteira.
- `POST /sales-plans/{id}/toggle` → `{"id", "is_active"}` (Ocultar/Mostrar no bot).

Corpo:

```json
{"name": "Assinatura Mensal", "description": "30 dias de acesso", "price": "14.30", "access_type": "subscription",
 "duration_days": 30, "sort_order": 0, "is_active": true, "product_ids": [1, 2], "slug": ""}
```

Plano:

```json
{"id": 1, "name": "Mensal", "slug": "mensal", "description": null, "price": "15.00", "currency": "BRL",
 "access_type": "subscription", "access_type_label": "Assinatura", "duration_days": 30, "duration_label": "1 mês",
 "sort_order": 0, "is_active": true, "sold": 1, "products": [{"id": 1, "name": "Grupo", "is_active": true}],
 "created_at": "...", "updated_at": "..."}
```

- `access_type`: `one_time` (pack, pagamento único; `duration_days` vazio = vitalício) ou `subscription` (precisa de `duration_days`).
- `sold`: pedidos pagos do plano.

Validações (`422`, `plan_invalid`): nome obrigatório; slug inválido ou repetido; preço maior que zero e menor que 100.000; assinatura sem duração; duração ou posição inválidas; tipo de acesso inválido. IDs de conteúdos de outra conta são ignorados.

### Categorias: `/categories`

- `GET /categories` → `{"can_edit", "items": [{"id", "name", "slug", "description", "sort_order", "is_active", "products_count"}]}`.
- `GET /categories/{id}` → `{"can_edit", "category": {...}}`.
- `POST /categories` (`201`) e `PUT /categories/{id}` → `{"category": {...}}`. Corpo: `{"name": "Área VIP", "description": "", "sort_order": 0}`. No `PUT`, só os campos enviados mudam.
- `POST /categories/{id}/toggle` → `{"id", "is_active"}` (Ocultar/Mostrar).
- Erros (`422`, `category_invalid`): nome vazio, posição inválida, "Já existe uma categoria com esse nome.".

### Cupons: `/coupons`

- `GET /coupons` → `{"can_edit", "items": [cupom...], "bot_username": "LojaMariaVendasBot", "link_template": "https://t.me/LojaMariaVendasBot?start=tiktok__CODIGO"}`.
- `GET /coupons/form` → `plans` (`id`, `name`, `price`, `is_active`), `rules` (`code_pattern`, `percent_min`, `percent_max`, `max_uses_max`), `defaults`.
- `GET /coupons/{id}` → `{"can_edit", "coupon": {...}}`.
- `POST /coupons` (`201`) → `{"message": "Cupom PROMO10 criado: 10% de desconto.", "coupon": {...}}`.
- `POST /coupons/{id}/toggle` → `{"id", "is_active", "message"}`.

Como no site, um cupom não é editado: desative e crie outro.

Corpo:

```json
{"code": "PROMO10", "percent_off": 10, "plan_id": null, "max_uses": null, "valid_until": "2026-12-31"}
```

`plan_id` `null` = todos os planos; `max_uses` `null` = ilimitado; `valid_until` (`AAAA-MM-DD`) vale até 23:59 desse dia (horário de Brasília), `null` = sem prazo. O código é gravado em maiúsculas.

Cupom:

```json
{"id": 1, "code": "PROMO10", "percent_off": 10, "plan": null, "max_uses": null, "uses": 1, "revenue": "13.50",
 "valid_until": null, "valid_until_day": null, "is_active": true, "created_at": "...",
 "link": "https://t.me/LojaMariaVendasBot?start=tiktok__PROMO10"}
```

`uses` e `revenue` contam só pedidos pagos. `link` é o link com o cupom já aplicado (`null` sem bot conectado).

Erros (`422`, `coupon_invalid`, todos juntos em `errors`): código inválido, desconto fora de 1–90%, plano inválido, data inválida, "Já existe um cupom X.".

### Pedidos: `/orders`

- `GET /orders?status=paid&page=1`: `status` vazio = todos. Valores: `pending`, `paid`, `expired`, `cancelled`, `refunded`, `failed`. A resposta traz `statuses` (`value`, `label`) para montar os filtros.
- `GET /orders/{id}`: o pedido com `payments` e `subscription`.

O site não tem ações sobre pedidos (marcar entregue, reenviar ou estornar). A entrega é automática e o estorno é feito no Mercado Pago, que avisa o servidor. Para tirar o acesso de alguém, use `POST /subscriptions/{id}/revoke`.

Pedido (`GET /orders/{id}`):

```json
{"order": {"id": 1, "public_id": "e0757186-a6ac-4628-9746-54d35b140e44", "code": "e0757186",
  "plan": {"id": 1, "name": "Mensal"}, "amount": "13.50", "currency": "BRL",
  "status": "paid", "status_label": "Pago", "status_tone": "ok",
  "coupon": {"id": 1, "code": "PROMO10", "percent_off": 10},
  "created_at": "2026-12-01T18:49:04.491780+00:00", "expires_at": "2026-12-01T19:19:04.486500+00:00",
  "paid_at": "2026-12-01T18:49:04.587887+00:00", "delivered_at": null,
  "delivery": "waiting", "delivery_attempts": 0, "delivery_error": null,
  "user": {"id": 1, "telegram_id": 555000111, "display_name": "Ana (@cliente)"},
  "payments": [{"id": 1, "order_id": 1, "provider": "mercadopago", "provider_payment_id": "1000", "method": "pix",
                "amount": "13.50", "currency": "BRL", "status": "approved", "status_label": "Aprovado", "status_tone": "ok",
                "status_detail": null, "validation_error": null, "created_at": "...", "approved_at": "...", "expires_at": "..."}],
  "subscription": {"id": 1, "plan": {"id": 1, "name": "Mensal"}, "order_id": 1, "status": "active", "status_label": "Ativo",
                   "status_tone": "ok", "starts_at": "...", "expires_at": "2026-12-31T18:49:04.592561+00:00", "lifetime": false,
                   "revoked_at": null, "revoke_reason": null, "access_removed_at": null, "can_revoke": true}}}
```

`delivery`: `delivered` (entregue em `delivered_at`), `waiting` (pago, aguardando a entrega; mostre `delivery_attempts` e `delivery_error`) ou `null` (não pago). Na lista, cada item é igual, mas sem `payments` e `subscription`.

### Transações (pagamentos): `/payments`

- `GET /payments?status=approved&page=1`: `status` vazio = todos. Valores: `pending`, `approved`, `rejected`, `cancelled`, `refunded`, `charged_back`. A resposta também traz `statuses`.
- Cada item traz os campos do pagamento do exemplo acima, mais `user` e `plan`.
- `GET /payments/{id}` → `{"payment": {..., "pix_qr_code": "00020126...", "pix_ticket_url": null}}`.

### Assinaturas (acessos): `/subscriptions`

- `GET /subscriptions?status=active&page=1`: `active` (padrão), `expired`, `revoked` ou `all`. A resposta traz `statuses` (`value`, `label`). Cada item é igual ao `subscription` do pedido, mais `user`. `lifetime: true` = vitalício.
- `POST /subscriptions/{id}/revoke`: encerra o acesso (o bot remove a pessoa dos grupos/canais). Corpo opcional: `{"reason": "texto"}` (até 200). Resposta: `{"message", "subscription"}`. Se já estava encerrado, volta `409` (`already_revoked`). Peça confirmação antes.

### Clientes (quem iniciou o bot): `/customers`

- `GET /customers?q=ana&active=true&page=1`: `q` busca por nome, @username ou Telegram ID (até 100). `active=true` mostra só quem usou o bot nos últimos 7 dias. A resposta traz `q`, `active`, `active_7d` (o número do botão "Usaram o bot nos últimos 7 dias"), `can_anonymize`, a paginação e `items`.
- Cliente: `{"id", "telegram_id", "username", "first_name", "last_name", "display_name", "language_code", "source", "is_blocked", "created_at", "last_seen_at"}`.
- `GET /customers/{id}` → `{"customer", "can_anonymize", "subscriptions": [...], "orders": [pedido com payments...], "history": [{"created_at", "action", "details"}]}` (as últimas 100 ações).
- `POST /customers/{id}/block` com `{"blocked": true}` ou `{"blocked": false}` → `{"message", "customer"}`.
- `POST /customers/{id}/anonymize` (LGPD, só o administrador principal): apaga nome, @usuário, idioma e histórico. Pedidos e pagamentos ficam. Não dá para desfazer: peça confirmação. Resposta: `{"message", "customer"}`.

### Funil por origem: `GET /sales-funnel?period=30`

`period`: `7`, `30` (padrão), `90` ou `all`.

```json
{"period": "30", "periods": [{"value": "7", "label": "7 dias"}, {"value": "30", "label": "30 dias"}, {"value": "90", "label": "90 dias"}, {"value": "all", "label": "Tudo"}],
 "rows": [{"source": "tiktok", "users": 1, "checkout_users": 1, "checkout_rate": "100.0", "buyers": 1, "conversion": "100.0",
           "orders_paid": 1, "revenue": "13.50", "ticket": "13.50"}],
 "total": {"source": "Total", "...": "..."}, "bot_username": "LojaMariaVendasBot",
 "link_examples": [{"label": "Bio do TikTok", "link": "https://t.me/LojaMariaVendasBot?start=tiktok-bio"}]}
```

Colunas: Abriram o bot (`users`), Geraram PIX (`checkout_users`, `checkout_rate` %), Compraram (`buyers`), Conversão (`conversion` %), Pedidos pagos, Faturamento (`revenue`), Ticket médio (`ticket`). Porcentagens vêm como texto com 1 casa.

## Saúde da plataforma (só a equipe)

`GET /platform/health` — só o administrador principal da conta da plataforma (outros: `403`). Só leitura:
`{"status": "ok|warn|fail", "generated_at", "processes": {"offers": {"online", "last_beat"}, "sales": {...}},
"stores_down": [{"store", "name", "bots"}], "stalled_queues": [{"bot_id", "bot", "account_id", "account", "queued", "oldest_minutes"}],
"failing_cycles": [{..., "summary", "last_run_at", "stuck", "minutes_since"}], "whatsapp_down": [{..., "state", "checked_at"}],
"totals": {"active_bots", "accounts", "issues"}}`. A mesma informação está em `/admin/platform/health`. Os avisos para a equipe
no Telegram saem do módulo de ofertas a cada 5 minutos (com o cooldown de sempre).

### Limites de tentativas (valem para o app)

`POST /auth/login`, `/auth/google`, `/auth/apple`: erros seguidos para o mesmo e-mail no mesmo IP, ou 20 erros do mesmo IP, devolvem
`401` com a mensagem "Muitas tentativas..." (igual para e-mail que existe e que não existe). Código do 2FA: 5 erros por IP e 15 por
conta bloqueiam por alguns minutos (`429`, `too_many_attempts`). `POST /web-session`: 10 por minuto por acesso (`429`).
`POST /auth/forgot` responde sempre `202`; no máximo 5 pedidos por IP e 3 por conta por hora mandam e-mail.

## Para testar

No servidor de desenvolvimento (`APP_ENV` diferente de `production`), a documentação interativa fica em `/docs`. Em produção, ela fica desligada.

```bash
TOKEN=$(curl -s -X POST https://<domínio>/api/v1/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"dono","password":"...","device":"curl"}' | jq -r .token)
curl -s https://<domínio>/api/v1/dashboard -H "Authorization: Bearer $TOKEN"
```


## Aviso de plano acabado / a vencer (campo novo, 04/12/2026)

`plan.notice` (em `/me`, `/auth/login` e onde o plano aparece) é `null` ou
`{"kind": "expired" | "expiring", "plan": "pro", "plan_name": "Pro", "at": "<ISO>"}`.
- `expired`: o plano pago venceu e a conta já voltou ao Grátis (`plan.key` = `gratis`).
- `expiring`: faltam 5 dias ou menos para vencer.
Pagamento é só pelo site (InfinitePay, avulso: cada pagamento vale 30 dias, não renova sozinho). Apps antigos ignoram o campo.
