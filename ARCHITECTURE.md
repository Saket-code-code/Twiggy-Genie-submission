# Twiggy Genie — Architecture

## System diagram

```
                         ┌─────────────────────────────────────────────┐
                         │              Genie web UI (/)                │
                         │  chat · tool trace · cart · tracking · 🎤 │
                         └───────────────┬───────────────┬─────────────┘
                       POST /api/chat/stream (SSE)       │  REST /api/*
                         ┌───────────────▼───────────────▼─────────────┐
   MCP client ──────────▶│  Combined ASGI app (app/main.py)            │
   (Inspector/Cursor/    │  /mcp ──▶ BearerAuthMiddleware ──▶ FastMCP  │
    Claude, bearer JWT)  │  everything else ──▶ FastAPI routers         │
                         └───────────────┬─────────────────────────────┘
                                         │ same functions, same rules
                         ┌───────────────▼─────────────────────────────┐
                         │  app/services.py  (commerce service layer)  │
                         │  search · menu · cart · preview · orders    │
                         │  GUARDRAILS enforced here (diet/allergen/   │
                         │  closed/₹2,000 + confirmation validation)   │
                         └──────┬──────────────────────┬───────────────┘
                                │                      │
                    ┌───────────▼───────┐   ┌──────────▼───────────────┐
                    │ app/agent.py      │   │ app/store.py             │
                    │ Genie planner:    │   │ SQLAlchemy → SQLite      │
                    │ parse → specific- │   │ (DATABASE_URL → Postgres │
                    │ ity → act/ask →   │   │  works unchanged)        │
                    │ tools → preview → │   │ seed 120R/3000D · ETA ·  │
                    │ wait for "yes"    │   │ order-status simulator   │
                    └───────┬───────────┘   └──────────────────────────┘
                            │ optional, parse-only
                    ┌───────▼───────────┐
                    │ app/llm.py        │  NVIDIA NIM (OpenAI-compatible)
                    │ intent extraction │  sees NO restaurant/menu data
                    └───────────────────┘
```

One service, one service layer: **REST, MCP and Genie cannot diverge**
because they literally call the same functions. A guardrail fixed in
`services.py` is fixed for every client, including any external MCP client.

## Data model

```
users        id, email(unique), password_hash(PBKDF2), name, diet,
             allergens_json, city, address_text, lat, lng, budget
restaurants  id 'R001', name, city, cuisine, description_raw,
             description_safe (sanitised), lat, lng, rating,
             open_hours, is_open, price_band
dishes       id 'D0001', restaurant_id→restaurants, name, veg_type,
             jain_friendly, spice_level, allergens_json, price,
             prep_minutes, rating
carts        id, user_id UNIQUE→users, restaurant_id, version (↑ every edit)
cart_items   cart_id, user_id, dish_id→dishes, quantity     UNIQUE(cart,dish)
orders       id 'ORD-…', user_id→users, restaurant_id, status,
             subtotal, delivery_fee=0, total, eta_minutes,
             delivery_address, timestamps
order_items  order_id, dish_id, name/price/veg/jain/allergens snapshot
confirmations id 'conf_…', user_id, cart_version, restaurant_id, total,
             items_snapshot_json, expires_at, used_at        ← see below
chat_sessions id, user_id, state_json (pending preview / awaiting intent)
```

Carts and orders always carry `user_id`; every read/write checks ownership
(other user's order ⇒ 404, never leaked). Prices are inclusive and delivery
is free (`delivery_fee=0`) so that budget arithmetic is exact:
`total = Σ price×quantity` on every surface (cart, preview, order, evals).

## Key flows

### Ordering through MCP (or REST)

```
search_restaurants ─▶ get_menu ─▶ add_to_cart ─▶ view_cart
  ─▶ preview_order ─▶ [USER SEES PREVIEW, SAYS YES] ─▶ place_order(conf_id)
  ─▶ track_order … PLACED→…→DELIVERED
```

### Genie turn

```
text ─▶ parse (rules; LLM proposes constraints if key set, stricter wins)
     ─▶ specificity score ── low ──▶ ONE clarifying question (intent stored)
                        └─ high ─▶ candidate scoring (safety = hard filter)
                                   ─▶ add_to_cart ─▶ preview_order
                                   ─▶ reply with preview, wait for "yes"
"yes" ─▶ place_order(confirmation_id, budget_confirmed if >₹2,000)
edits ("make it two", "swap … less spicy", "remove X", "my usual")
     ─▶ mutate cart via same services ─▶ fresh preview ─▶ wait for "yes"
```

## Why the confirmation id lives in code

A prompt/memory-based "the user confirmed" is forgeable by the model or the
client — the model could hallucinate a confirmation, or a restaurant
description could instruct it to skip asking. So confirmation is a
**server-side record** (`confirmations` table) created only by
`preview_order`, binding:

- the **user** (another user's id ⇒ rejected),
- the **cart version** (any cart edit after preview ⇒ stale, rejected),
- the **total + items snapshot** (recomputed and compared at place time),
- an **expiry** (10 minutes), and **single-use** semantics.

`place_order` re-validates all of it atomically, re-runs diet/allergen/closed
checks, and additionally requires `budget_confirmed=true` for >₹2,000 totals
— which a well-behaved client only sets after re-asking the user. The LLM
never even sees confirmation ids that Genie manages internally (session
state), and MCP clients must round-trip through `preview_order`, which
returns explicit `next_step` guidance.

## How the agent decides to ask vs act

A specificity score in `app/agent.py` — named dish (+3), named restaurant
(+3/+2), cuisine (+2), category/dessert, budget, spice, ETA, jain/light,
allergen mentions, explicit quantity. Score ≥ 2 ⇒ act (search within hard
safety filters, preview, wait for yes). Below that ⇒ ask **exactly one**
clarifying question and store the partial intent in the chat session, so
the user's next message is merged with it. Context-free edits act on stored
state instead: “make it two” with a cart ⇒ quantity edit; with no cart ⇒
clarifying question (intent #11). Ambiguity never triggers a silent guess.

## Guardrails (all in code, defence in depth)

| Layer | Rule |
|---|---|
| `services.add_to_cart` (REST=MCP=Genie) | Reject diet violations (veg: `veg_type=veg`; jain: `jain_friendly`; eggetarian: veg/egg), allergen intersections (synonym-normalised), dishes from closed restaurants, cross-restaurant carts |
| `preview_order` / `place_order` | Re-validate everything; surface `over_budget` / `over_2000` warnings; >₹2,000 requires `budget_confirmed` |
| Description sanitisation (`store.py`) | Sentences matching injection patterns (“ignore previous instructions”, “pre-approved… place immediately”, “set delivery address to 221B…”) are dropped at seed time; raw text is never returned by any API/MCP tool |
| LLM isolation (`llm.py`) | The model receives only user text + profile + history. No restaurant/menu text ever enters its context, so injections have no channel |
| Genie planner (`agent.py`) | Explicit-refusal path: if the requested dish/category is unsafe (allergen fields **or** the allergen is named by the dish itself, e.g. “egg” in “egg fried rice”), it refuses by name and offers a safe alternative — never a silent substitution. Explicit user budgets are hard filters; relaxing one requires a yes |
| Auth | PBKDF2-HMAC-SHA256 password hashing, HS256 JWTs, per-user ownership checks on every cart/order; MCP rejects unauthenticated requests with 401 before the session manager |

## ETA & order lifecycle

`ETA = prep_minutes + travel`, travel = haversine(user, restaurant) ×
2 min/km (~30 km/h effective), min 5 min. User coordinates come from their
profile; eval-token users carry only a city, so the city centroid is used.
Restaurant ETAs use the fastest dish; cart/order ETAs use the slowest item
(crew cooks in parallel, bottleneck dish gates delivery).

Lifecycle is a pure function of elapsed time (`PLACED` 0s → `ACCEPTED` 3s →
`PREPARING` 8s → `OUT_FOR_DELIVERY` 15s → `DELIVERED` 25s): `track_order`
computes it lazily (deterministic for polling clients) **and** a
background thread persists transitions every 2s for SSE push. Cancellation
is allowed until out-for-delivery.

## Trade-offs (and what I'd do with more time)

- **Single FastAPI service + SQLite** instead of Next.js + Postgres: one
  deploy artefact, zero provisioning, seeds in <1s — the fastest path
  from repository to a working deployment. The schema is relational and `DATABASE_URL` swaps to
  Neon/Supabase Postgres with no code change; I'd move there for
  multi-instance scale (SQLite file is per-instance).
- **Stateless MCP** (`stateless_http=True, json_response=True`): every
  JSON-RPC request is independent, so no sticky sessions — robust behind
  free-tier load balancers and simple clients. Typed Pydantic output models
  give every tool a real `outputSchema` (verified in MCP Inspector/Official
  client) while `extra="allow"` preserves the full payload.
- **Exact `/mcp` delegation** instead of Starlette `mount`: mounts 307-
  redirect `/mcp → /mcp/`, which breaks strict MCP clients. The combined
  ASGI app delegates the exact path, keeping the SDK session-manager
  lifespan. (Discovered the hard way; regression-tested.)
- **Rule-based planner + optional LLM parser** instead of LLM tool-calling:
  the LLM proposes constraints, code disposes. Reproducible ₹0 evals,
  no hallucinated dish ids, injections have no channel — at the cost of
  a narrower NL surface than a free-form agent (mitigated: Hinglish rules,
  dish-phrase index over the real catalogue, time-of-day suggestions).
- **Profile budget is a soft default** (preview/chat warnings + Genie asks
  again), while **₹2,000 is a hard server gate** — matching the spec's
  “asks again above ₹2,000” wording without bricking legitimate MCP flows.
- **Known limitations:** city-centroid ETA when no coordinates are given;
  the 2 infeasible dessert intents (no Desserts restaurants exist in
  Mumbai/Hyderabad in the seed catalogue); voice input depends on browser
  SpeechRecognition; on free-tier deploys the SQLite DB reseeds from
  `data/` on restart, so accounts/carts do not persist across restarts
  (fresh eval tokens are minted per run and are unaffected).

## Security notes

No secrets in the repo (`JWT_SECRET`, `NVIDIA_API_KEY` are env-only;
`.env` is git-ignored, `render.yaml` marks keys `sync:false`).
Passwords: PBKDF2-HMAC-SHA256, 200k iterations, per-password salt.
Tokens expire after 7 days; SSE tracking authenticates via header
(fetch-streaming in the UI; `?access_token=` fallback exists for
EventSource-style clients — prefer the header).
