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
 "web_base_url": "https://bot.raizdev.com.br",
 "terms_url": "https://bot.raizdev.com.br/termos", "privacy_url": "https://bot.raizdev.com.br/privacidade"}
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
 "account": {"id": 1, "name": "Loja", "plan": "pro"}, "app_name": "Achadinho Pro"}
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

## Abrir o painel do site já logado: `POST /web-session`

Para as telas que o app não tem (os itens de `web_menu`). Precisa do token e do cadastro completo.

```json
{"next": "/admin/offers/settings"}
```

Resposta `200`:

```json
{"url": "https://bot.raizdev.com.br/admin/app-login?t=wl_...", "expires_at": "2026-12-01T13:05:00+00:00"}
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
- `setup`: passos da configuração (`done`, `required`, `steps[]`).

### `POST /bots/{id}/toggle`

Liga ou desliga o bot. Só o administrador principal pode fazer isso; os outros recebem `403` (`forbidden`). Se o bot não tem destino, volta `409` (`no_targets`).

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
   "help_url": "https://bot.raizdev.com.br/admin/ajuda#mercadolivre", "notes": ["O Mercado Livre não tem API para gerar link de afiliado: ..."],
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
             "redirect_uri": "https://bot.raizdev.com.br/admin/offers/tiktok/callback",
             "steps": ["Em partner.tiktokshop.com, crie um app ...", "No app, cadastre o endereço de retorno ...", "..."]}}]}
```

- Lojas hoje: `mercadolivre`, `shopee`, `amazon` e `tiktok`, nesta ordem.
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

Só o TikTok conecta por autorização. O Mercado Livre, a Shopee e a Amazon usam só as chaves do formulário.

1. Salve `tiktok_app_key`, `tiktok_app_secret` e `tiktok_auth_url` com `POST /stores/tiktok`. No Partner Center do TikTok, o endereço de retorno do app precisa ser o `oauth.redirect_uri`.
2. Quando `actions.connect` for `true`, mostre o botão **Conectar conta de criador** e chame `POST /stores/tiktok/connect` (corpo vazio):

   ```json
   {"url": "https://bot.raizdev.com.br/admin/app-login?t=wl_...", "expires_at": "...",
    "redirect_uri": "https://bot.raizdev.com.br/admin/offers/tiktok/callback"}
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
            {"key": "amazon", "label": "Amazon"}, {"key": "tiktok", "label": "TikTok Shop"}],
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

## Para testar

No servidor de desenvolvimento (`APP_ENV` diferente de `production`), a documentação interativa fica em `/docs`. Em produção, ela fica desligada.

```bash
TOKEN=$(curl -s -X POST https://<domínio>/api/v1/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"dono","password":"...","device":"curl"}' | jq -r .token)
curl -s https://<domínio>/api/v1/dashboard -H "Authorization: Bearer $TOKEN"
```
