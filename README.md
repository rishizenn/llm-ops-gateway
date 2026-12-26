# LLM Ops Gateway

A FastAPI gateway that gives application developers one text-completion API for OpenAI and Google Gemini. The dashboard provides a playground, provider-attempt traces, per-key usage reports, and key management.

## Run on Windows

From this project directory, use Python 3.13 or newer.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open [the dashboard](http://127.0.0.1:8000) or [the API docs](http://127.0.0.1:8000/docs). The default uses synthetic responses, a local SQLite file, and in-memory rate limiting and caching. The dashboard connects automatically with its built-in mock key.

## Demo the routing

1. Run a request on `openai/default` with the simulation set to **None**.
2. Select **Primary timeout** and run again. The provider trace shows the timeout followed by a successful `gemini/default` call. Usage and estimated cost come from Gemini.
3. Clear **Allow fallback** and retry to see the timeout returned directly.
4. Try **Both providers unavailable** to see two failed attempts and an HTTP 503. Review the results under **Recent requests**.

With a private key, check **Cache response** and repeat the same prompt twice. The second response will show **Cache hit**, zero new provider tokens, and no provider attempts.

## Run with PostgreSQL and Redis

With Docker Desktop running, use the local Compose stack.

```powershell
docker compose up --build
```

The dashboard uses the same URL as the native run. Stop the native server first if it occupies port 8000. Compose keeps PostgreSQL and Redis on its internal network and binds the dashboard to loopback. `docker compose down` stops the stack and preserves its named volumes.

## Configure private keys and live providers

Copy `.env.example` to `.env`. Generate a random private admin token using `python -c "import secrets; print(secrets.token_urlsafe(32))"` and set `GATEWAY_ADMIN_TOKEN`. Restart the app, open **Manage gateway keys**, supply the admin token, and create a private gateway key. Its full value appears once. The same screen lets you list and revoke keys. Keep the admin token and provider secrets in `.env` on your machine.

For live calls, set `GATEWAY_MODE=live`, `GATEWAY_DEMO=false`, and add `OPENAI_API_KEY` and/or `GEMINI_API_KEY`. Configure both for cross-provider fallback. Set the provider model IDs to ones your accounts can access. A model route is available when its provider key is configured.

Live cost estimates use the configured input and output USD prices per million tokens. Supply both prices for a provider to enable estimates. Mock prices are illustrative. Estimates count reported input and output tokens, including Gemini thinking tokens, and can differ from invoices because of pricing tiers, caching discounts, or costs incurred by unsuccessful attempts. [OpenAI API reference](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) · [Gemini API reference](https://aistudio.google.com/api-reference/generate-content)

## API

Use `Authorization: Bearer <gateway-key>` for models, completions, and usage. Use the admin token in the same header for key management.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | Check database and configured Redis connectivity |
| GET | `/v1/models` | List available model aliases and prices |
| POST | `/v1/chat/completions` | Submit a text conversation and get a normalized completion |
| GET | `/v1/usage?hours=24&limit=25` | Read per-key totals and recent activity |
| POST | `/v1/keys` | Issue a key with a JSON `name` field |
| GET | `/v1/keys` | List key metadata |
| DELETE | `/v1/keys/{id}` | Revoke a key |

```powershell
$headers = @{ Authorization = 'Bearer llmg_local_demo_public_mock_only' }
$body = @{
    model = 'openai/default'
    messages = @(@{ role = 'user'; content = 'Explain rate limiting in one sentence.' })
    simulate = 'timeout'
} | ConvertTo-Json -Depth 5
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/chat/completions `
    -Headers $headers -ContentType 'application/json' -Body $body
```

The completion endpoint supports synchronous text, optional leading system instructions, and alternating user/assistant turns ending in a user message. Its schema includes gateway-specific fields such as `allow_fallback`, `cache`, and `simulate`.

## Request flow

```mermaid
flowchart LR
    Client["Dashboard or API client"] --> API["FastAPI gateway"]
    API --> DB["PostgreSQL or SQLite"]
    API --> Runtime["Redis or in-memory limiter and cache"]
    API --> Router["Model selection and fallback"]
    Router --> OpenAI["OpenAI"]
    Router --> Gemini["Google Gemini"]
```

- Authentication compares the supplied gateway key against stored SHA-256 digests. The local mock key uses a shared demo quota and activity feed.
- The limiter uses an atomic Redis script and a fixed one-minute window per key. Cache hits consume gateway quota. HTTP 429 includes `Retry-After`, and `X-RateLimit-Reset` reports seconds until reset.
- The router tries one fallback for a timeout, rate limit, connection failure, server error, or malformed provider response. Client errors and content blocks end routing. A timeout can leave the primary provider’s outcome unknown, and fallback can incur a second provider charge.
- Response caching is opt-in, per key and model, and expires after the configured TTL. It stores successful primary response text. Usage records contain metadata, token counts, and estimated cost. Successful cache hits add zero new provider usage.
- The in-memory runtime suits a single local process. Compose provides shared Redis counters and caching. The database schema is initialized automatically at startup for this version.

## Checks

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
node --check app/static/dashboard.js
```

The tests cover model routing, fallback, key lifecycle, cross-key usage isolation, rate limiting, cache accounting and both provider HTTP contracts using stubs. GitHub Actions also runs the suite against PostgreSQL and Redis and builds the container.
