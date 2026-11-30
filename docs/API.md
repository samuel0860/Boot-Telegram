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

### `GET /devices` e `DELETE /devices/{id}`

Lista os aparelhos com o app conectado e desconecta um deles. O item com `"current": true` é o aparelho que fez a chamada.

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

## Para testar

No servidor de desenvolvimento (`APP_ENV` diferente de `production`), a documentação interativa fica em `/docs`. Em produção, ela fica desligada.

```bash
TOKEN=$(curl -s -X POST https://<domínio>/api/v1/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"dono","password":"...","device":"curl"}' | jq -r .token)
curl -s https://<domínio>/api/v1/dashboard -H "Authorization: Bearer $TOKEN"
```
