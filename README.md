# Twiggy Genie

Order from a simulated catalogue of 120 restaurants and 3,000 dishes in six Indian cities. Genie and external MCP clients share eight typed tools. No payment or delivery takes place.

## Local setup

Use Python 3.12. Run from the project root in a fresh virtual environment.

```sh
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
source .venv/bin/activate
pip install -r requirements.txt
python seed.py
uvicorn main:app --port 8010
```

Visit http://127.0.0.1:8010 for the app or /docs for HTTP endpoints. The welcome page creates an isolated guest login. Click the city to set diet, allergies, address and budget. For a returning user, choose Sign in and then Sign up with a new email and an 8+ character password. No shared test password. Guest items stay separate. The city centre is used unless lat and lng are supplied through the profile API.

Try “spicy under 300 in 30 minutes”, “make it two”, “preview”, “yes”, “track order”. For a second approval reply yes again only if you accept the new prompt. Try “my usual” with an empty cart. The mic puts recognized text into the input for review. Browser speech support varies.

## MCP client

```sh
BASE=http://127.0.0.1:8010
curl -X POST "$BASE/api/eval/token" -H "Content-Type: application/json" -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

Use the returned token in MCP Inspector, Streamable HTTP, URL $BASE/mcp, header Authorization set to Bearer followed by a space and the token. Replace BASE with the deployed origin for a remote test. Tokens expire after 24 hours. Every eval token creates a fresh user. Keep it private.

1. search_restaurants accepts query, cuisine, veg, jain, min_rating, max_price, max_eta, min_spice, max_spice, exclude and sort_by. Prices are per dish. ETA is in minutes.
2. get_menu with restaurant_id R001 returns profile-compatible dishes.
3. add_to_cart with dish_id D0001 and quantity 1 adds a dosa. Use mode set to update, zero to remove, or swap and replace_id to substitute.
4. view_cart returns items and total.
5. preview_order returns confirmation_id. Show the full cart and wait for explicit approval.
6. place_order requires that ID. If another ID is returned, ask again. Only a result with an order_id means success. Check error on every result.
7. track_order defaults to latest. cancel_order needs order_id and works before PREPARING.

HTTP clients can POST the same argument objects to /api/tools/{name}. The profile endpoint supports GET and PUT. Changes clear the cart. See ARCHITECTURE.md.

## Reproducible results

With a local server running, open a second terminal in the same environment.

```sh
python smoke.py
python evals.py
```

Pass a base URL as the first argument to either script to target a test deployment. These create users and simulated orders. The official Python MCP client passed discovery, eight tool calls, auth rejection, stale, forged and replayed IDs, a second approval at ₹2,744, cross-user isolation, cancellation and a chat quantity edit followed by placement.

The local 40-row sample run scored **35/40 (87.5%)**, **0 measured violations**, **2.77 mean tool calls**, **205 ms mean first-turn latency** including streaming and **$0 model inference cost**. Timings vary. Repeated prompts with different profiles count separately. Checks cover the first chat turn and resulting cart against diet, profile allergens, stated maximum total and no premature order. They also check clarification, expected refusal or preview and selected item constraints. Metrics exclude setup, inspection calls and the high-value follow-up. No hidden tests were run. These checks cannot certify semantic accuracy or food safety.

Rows 5, 15, 20, 29 and 34 failed the strict expected path. Pune has no Paneer Biryani, so Genie now quotes a different paneer dish with a high-value warning and leaves the cart alone. That still misses the checkout test. The other failures involve unavailable chicken biryani or affordable dessert matches. The application does not relax constraints to improve the score.

## Feature status and deployment

Implemented signup/login, profiles, search, single-restaurant carts, simulated orders, authenticated Streamable HTTP, deterministic tool routing, multi-turn edits, confirmation, chat trace, SSE updates, latest-order repeat and browser speech. Basic Hinglish keywords only. No hosted LLM, group checkout, weather or full conversational memory. New wording and compound requests can be misinterpreted. Confirm the actual preview. The sample catalogue is fictional.

Use render.yaml or create a Python web service with build command pip install -r requirements.txt and start command python seed.py && uvicorn main:app --host 0.0.0.0 --port $PORT. Render hostname is read from the environment. Else set PUBLIC_HOST to your hostname without https. Settings in .env.example are optional and read from process environment. Use one instance. SQLite on ephemeral storage can reset on restart or deploy. Free hosting can sleep. Use persistent storage for durable accounts. Before production add rate limits, secure session cookies, logout revocation, monitoring and a persistent database. Use fictional addresses only.

## AI usage log

ChatGPT Codex generated the Python service, UI, tests, packaging, deployment configuration and documentation from the challenge and supplied JSON. It inspected failures, added an alternative quote for unavailable bulk items and ran local checks. The runtime parser uses no paid model. The project owner should review every file and independently verify the deployment before submission.
