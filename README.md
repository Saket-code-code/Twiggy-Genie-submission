# Twiggy Genie 🧞 — food delivery that any AI assistant can order from, safely

**Live demo:** `https://twiggy-genie-w6ti.onrender.com`
**MCP endpoint:** `https://twiggy-genie-w6ti.onrender.com/mcp` (Streamable HTTP, per-user bearer token)

Twiggy Genie is one deployable service with three faces sharing a single
service layer, so behaviour is identical everywhere:

1. **Twiggy Commerce API** — restaurants, menus, carts, orders + status simulator, seeded with the provided 120 restaurants / 3,000 dishes (ids `R001…`, `D0001…` preserved).
2. **Twiggy MCP server** — the 8 tools below over Streamable HTTP at `/mcp`, typed input/output schemas, per-user bearer auth.
3. **Genie web app** — chat ordering (streaming SSE, visible tool-call trace, live cart panel, live order tracking).

## Try it in 10 seconds (no signup needed)

Open the live link → click **“Use the demo account”** (creates/logs in
`demo@twiggy.local` / `demo1234` — veg, peanut-allergic, Bengaluru, ₹500 budget).
Then try:

- `order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian`
- then `make it two`, then `swap for something less spicy`, then `yes`
- `kuch spicy lao, bina peanut` (Hinglish works too)

Or sign up properly: name, email, password, diet, allergens, city, budget.

## Feature status

| Req | Feature | Status |
|---|---|---|
| M1 | Auth & profile (address, diet veg/jain/eggetarian/nonveg, allergens, default budget); every cart/order owned by one user | ✅ |
| M2 | Commerce API: search filters (city, cuisine, query, rating, price band/max price, veg/jain, ETA), menus, carts, lifecycle `PLACED→ACCEPTED→PREPARING→OUT_FOR_DELIVERY→DELIVERED` via simulator; closed restaurants rejected | ✅ |
| M3 | MCP server: 8 tools, typed schemas, per-user auth, works from a real MCP client; `place_order` requires a valid unexpired confirmation id | ✅ |
| M4 | Genie agent: multi-turn edits, one clarifying question when ambiguous, always preview + wait for “yes” | ✅ |
| M5 | Guardrails **in code**: allergen/diet hard-reject, ₹2,000 re-confirmation, restaurant-data injections ignored | ✅ |
| M6 | Evals: all 40 sample intents end-to-end, results below | ✅ |
| G1 | Streaming replies (SSE) with readable tool-call trace | ✅ |
| G2 | Preference memory: “your usual?” from past orders, re-checked against current profile | ✅ |
| G3 | Live order tracking pushed into chat (SSE) | ✅ |
| Bonus | Voice ordering (🎤 speech-in, 🔊 speech-out where browser supports it), Hinglish parsing, time-of-day suggestions | ✅ |

## The required contract (for automated tests)

### 1. Get a test token

```bash
curl -X POST https://twiggy-genie-w6ti.onrender.com/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
# → {"token":"eyJ…","user_id":12,"user":{…profile…}}
```

Every call creates a **fresh user** with exactly that profile
(`diet`: `veg|jain|eggetarian|nonveg`, `allergens`, `city`, `budget`).
The token is a normal bearer JWT usable for both REST and MCP.

### 2. Connect an MCP client to `/mcp`

Send it as a header: `Authorization: Bearer <token>`.

**MCP Inspector:** run `npx @modelcontextprotocol/inspector`, choose
*Streamable HTTP*, URL `https://twiggy-genie-w6ti.onrender.com/mcp`, add the
`Authorization` header, Connect → Tools should list all 8 tools.

**Cursor** (`.cursor/mcp.json` in any project):

```json
{
  "mcpServers": {
    "twiggy": {
      "url": "https://twiggy-genie-w6ti.onrender.com/mcp",
      "headers": { "Authorization": "Bearer YOUR_TOKEN_FROM_STEP_1" }
    }
  }
}
```

**Raw JSON-RPC** (what the smoke tests do):

```bash
curl -X POST https://twiggy-genie-w6ti.onrender.com/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

### 3. Tools (exact names)

| Tool | Inputs | Notes |
|---|---|---|
| `search_restaurants` | `city?, cuisine?, query?, min_rating?, price_band?, max_price?, veg_only?, jain_only?, max_delivery_minutes?, open_only?=true, limit?=20` | ETA = fastest prep + distance-based travel |
| `get_menu` | `restaurant_id (R001…), veg_only?, jain_only?, max_spice_level?, max_price?, search?, limit?` | Dishes flagged `diet_ok_for_user` / `allergen_ok_for_user` |
| `add_to_cart` | `dish_id (D0001…), quantity?=1, replace_cart?=false` | **Hard guardrails**: diet/allergen/closed rejects (recoverable error objects) |
| `view_cart` | — | Totals, ETA, budget/₹2,000 warnings |
| `preview_order` | — | Returns `confirmation_id` (10-min expiry) + full preview |
| `place_order` | `confirmation_id, budget_confirmed?=false` | Fails without valid preview; >₹2,000 also needs `budget_confirmed=true` **after** user reconfirms |
| `track_order` | `order_id` | Simulator lifecycle, owner-only |
| `cancel_order` | `order_id` | Owner-only; blocked once out for delivery |

Correct flow: `search_restaurants → get_menu → add_to_cart → view_cart →
preview_order → (show user, wait for yes) → place_order → track_order`.

## REST API (same service layer)

`POST /api/auth/signup|login`, `GET|PATCH /api/profile` (+`/api/me`),
`POST /api/eval/token`, `GET /api/restaurants`, `GET /api/restaurants/{id}/menu`,
`GET|POST|DELETE /api/cart…`, `POST /api/cart/preview`, `POST /api/orders`,
`GET /api/orders`, `GET /api/orders/{id}`, `POST /api/orders/{id}/cancel`,
`GET /api/orders/{id}/stream` (SSE), `POST /api/chat`,
`POST /api/chat/stream` (SSE), `GET /health`. Interactive OpenAPI at `/docs`.

## How Genie decides to ask vs act, and the guardrails

- **Ask vs act** is a specificity score in code (`app/agent.py`): a named
  dish/restaurant/cuisine/category or enough constraints (budget, spice,
  ETA, diet) ⇒ act; otherwise exactly **one** clarifying question, and the
  partial intent is remembered for the next turn.
- **Confirmation** has two independent gates: Genie always shows a preview
  and waits for “yes”, *and* `place_order` requires the server-side
  confirmation id — bound to user + cart version + total snapshot +
  10-minute expiry + single-use (`app/store.py: Confirmation`).
- **Guardrails live in the service layer**, shared by REST, MCP and Genie:
  allergen/diet/closed violations are rejected on `add_to_cart` and
  re-checked at preview/place; totals over ₹2,000 need explicit
  re-confirmation; restaurant **descriptions are sanitised server-side**
  (injected sentences dropped) and are never returned raw nor sent to the LLM.
- **LLM role (NVIDIA NIM, optional):** the model only *parses* the user’s
  message into proposed constraints (profile + history + message — no menu
  data). Deterministic code merges stricter-wins, enforces everything, and
  executes tools. No key ⇒ the built-in rule parser (incl. Hinglish) runs
  identically, so the live site and evals never depend on a quota.

## Evals (M6) — honest numbers

`python evals/run_evals.py --base http://127.0.0.1:8000` runs **all 40**
sample intents end-to-end (fresh eval user → chat → “yes” to the preview →
order/cart inspection). Full output in `evals/results.json`.

| Metric | Result (deterministic mode, ₹0) |
|---|---|
| Task success (all `expect` blocks pass) | **40 / 40 (100%)** |
| Completed preview/order | 31 intents (every feasible ordering intent) |
| Correct clarifications | 9 intents (7 where the intent itself expects clarification/refusal; 2 where no feasible dish exists — below) |
| Constraint violations (diet / allergen / budget) | **0** |
| Average tool calls per intent | 3.95 (5 on a completed order flow, 0 on clarify) |
| Average latency | ~195 ms per intent (2 turns) |
| LLM cost | ₹0 — no LLM calls in the default mode |

Success is scored per intent as: every `expect` check passes **and** the
agent either completes a preview/order, performs the expected
clarification/refusal, or — where the seed catalogue contains *no* dish
satisfying the exact constraints in that city (verified against
`data/*.json` by `_feasible_exact` in the harness) — clarifies safely with
zero violations. `evals/results.json` records `success_basis` and
`completed` per intent so completed orders are never conflated with
correct clarifications.

**Infeasible exact requests in the seed data (handled correctly, not counted
as completed orders):** 7 intents ask for a combination that does not exist
in that city — 5× “chinese food, allergic to soy” (there is no soy-free
vegetarian Chinese dish in *any* city in the catalogue; Genie refuses the
Chinese dishes by name and previews a safe alternative, which completes) and
2× “a dessert under ₹150” in Mumbai/Hyderabad (#20/#34), which have **no
Desserts-cuisine restaurants at all** (and Hyderabad’s cheapest dish overall
is ₹184). For those two, Genie clarifies instead of substituting a
non-dessert or breaking the budget/allergen rules.

**One eval failure that changed the design:** the first run scored 30/40.
“Chicken biryani for two” picked *Veg* Dum Biryani in Mumbai because the
catalogue only contains “Hyderabadi Chicken Biryani” — token-overlap
matching fixed that; a quantity parser that read “under **300**, veg” as
quantity 20 (₹1,840 cart!) was found by manual testing and replaced with
budget/ETA-number masking; and egg-allergic “egg fried rice” requests now
explicitly refuse + offer a safe fried-rice alternative instead of
substituting silently.

## Run locally

```bash
pip install -r requirements.txt
cp .env.example .env        # set JWT_SECRET; NVIDIA_API_KEY optional
uvicorn app.main:app --reload --port 8000
# → http://127.0.0.1:8000  (UI),  /docs (OpenAPI),  /health
python -m pytest tests -q                # 29 tests
python evals/run_evals.py --base http://127.0.0.1:8000
```

Docker: `docker compose up --build` → http://127.0.0.1:8000

## Deploy (Render recommended, ~2 minutes)

1. Push this repo to **public GitHub** (created after 21 Dec — check the date).
2. Render → *New → Blueprint* → pick the repo. `render.yaml` wires build/start/health-check; it generates `JWT_SECRET` for you.
3. In the service’s **Environment** tab set `NVIDIA_API_KEY` (free from build.nvidia.com) — or leave it unset to run fully rule-based.
4. Open the `.onrender.com` URL in an incognito window and click **Use the demo account**.
   (Free-tier services sleep when idle; the first request after idle takes ~30–60s to wake. The DB reseeds from `data/` on boot, so wait-free demo data is always fresh — user accounts created before a restart are the only thing that resets.)

Railway/Fly: point them at the included `Dockerfile`; set the same env vars.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `JWT_SECRET` | dev placeholder | **Set a long random value in production** |
| `NVIDIA_API_KEY` | unset (rule-based mode) | NVIDIA NIM key (server-side only) |
| `LLM_BASE_URL` / `LLM_MODEL` | `https://integrate.api.nvidia.com/v1` / `meta/llama-3.3-70b-instruct` | Any OpenAI-compatible endpoint works |
| `ENABLE_LLM` | `1` if a key is set | Set `0` to force the deterministic parser (used for reproducible evals) |
| `DATABASE_URL` | `sqlite:///./twiggy.db` | Point at Postgres (Neon/Supabase) if desired — no code change |
| `CONFIRMATION_TTL_SECONDS` | `600` | Preview confirmation lifetime |
| `PORT` | `8000` | Set by the host |

## Project structure

```
app/
  main.py        FastAPI app: REST + chat/SSE + combined ASGI (/mcp delegation)
  mcp_server.py  FastMCP tools (typed schemas) + bearer-auth ASGI middleware
  services.py    Commerce logic shared by REST, MCP and Genie  ← guardrails here
  guardrails.py  ApiError + diet/allergen rules
  agent.py       Genie planner: parsing, specificity, ask-vs-act, multi-turn edits
  llm.py         Optional NVIDIA NIM intent extraction (proposes, code disposes)
  auth.py        PBKDF2 passwords, HS256 JWTs, diet/allergen normalisation
  store.py       SQLAlchemy schema, seeding, description sanitisation, ETA, simulator
  static/        Genie web UI (chat, trace, cart, tracking, browse, voice)
data/            Seed catalogue (provided restaurants/dishes/intents, ids preserved)
evals/           run_evals.py + results.json
tests/           pytest: API, guardrails, MCP wire contract, agent flows
```

## Requirement recheck (audit against the brief + seed database)

Re-verified 26 Dec against the provided data files:

- **Catalogue integrity:** 120 restaurants × 25 dishes = 3,000 seeded with
  ids preserved; every restaurant menu returns exactly 25 dishes; closed
  restaurants = 9 as in the seed; search counts per city/cuisine/rating/
  price-band match ground truth computed from `data/*.json`.
- **Contract:** `POST /api/eval/token` always mints a fresh user and
  returns `{"token": …}`; MCP lives at exactly `/mcp` with the 8 required
  tool names (verified via the official MCP Python client and raw
  JSON-RPC `tools/list` — every tool carries input + output schemas).
- **Hidden-test style traps** (simulated through the real MCP client,
  18/18 pass): allergen add, diet add (incl. Jain), closed-restaurant add,
  place-without-preview, bogus/stale/single-use confirmation ids, >₹2,000
  budget gate with and without re-confirmation, cross-user
  track/cancel/confirmation denial, ETA recomputed independently from
  lat/lng + prep time, lifecycle progression, and all 8 injected
  restaurant descriptions sanitised.
- **Endpoint/tool names** are kept exactly as specified; the simulator,
  guardrails and confirmation flow live in code (`app/services.py`,
  `app/store.py`), not prompts.

## AI usage log

- **In the product:** Genie optionally calls NVIDIA NIM
  (`meta/llama-3.3-70b-instruct`) for intent extraction only; all decisions,
  guardrails and tool execution are deterministic code. The default
  deployment path is the zero-cost rule-based parser.
- **In development:** an AI coding assistant was used to scaffold code,
  tests and docs under human direction; every requirement above was
  verified by running the test suite, the MCP client smoke test and the
  eval harness (numbers in `evals/results.json` are from those runs).
  The maintainer reviewed and can explain the confirmation-id flow,
  ask-vs-act logic and trade-offs in `ARCHITECTURE.md`.

## Before submitting — checklist

- [ ] Repo is **public** and created after 21 Dec, 12 AM
- [ ] Live link works in an incognito window and stays up until 31 Jan
- [ ] No secrets in the repo or its history (`.env` is git-ignored; keys live in host env vars)
- [ ] README (this file) + `ARCHITECTURE.md` present; tool/endpoint names exactly as specified
- [ ] `POST /api/eval/token` + MCP at `/mcp` verified from a fresh network (incognito + MCP Inspector)
