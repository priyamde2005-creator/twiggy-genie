# How Twiggy Genie works

```mermaid
flowchart TD
  Web[Browser] --> Chat[FastAPI chat]
  Chat --> Router[Intent parser]
  Router --> Tools[FastMCP tool registry]
  Client[Remote MCP client] --> Transport[Streamable HTTP /mcp]
  Transport --> Tools
  REST[HTTP commerce routes] --> Tools
  Tools --> Rules[Cart and order rules]
  Rules --> JSON[Catalogue in memory]
  Rules --> DB[(PostgreSQL or local SQLite)]
  DB --> Events[Status simulator and SSE]
  Events --> Web
```

## Data and trust boundaries

seed.py expands a compressed snapshot of the three supplied JSON files offline. Restaurant IDs join dishes to restaurants. Startup removes descriptions before search and tool serialization. The agent never receives those instructions. Coordinates use a local planar distance estimate. Travel minutes are rounded up at 30 km/h and added to prep time. Restaurant availability follows is_open.

The users table stores unique email, Argon2 password hash, hashed random bearer token, expiry and JSON state. Guests have no credentials beyond their token. State contains profile, a map of dish ID to quantity, one pending approval and order snapshots with timestamps and addresses. Each request resolves its token through a ContextVar. No user ID is accepted from a tool argument. PostgreSQL uses a small connection pool and SELECT FOR UPDATE on each mutating user transaction. Independent accounts can change concurrently. Local SQLite uses BEGIN IMMEDIATE, which serializes writes across users. A JSON state column keeps the demo compact but makes historical reporting more difficult. Multiple tool calls in one conversation are separate transactions.

## Decisions to explain

- Ask one question when a dish or edit target is unclear. Otherwise parse known names, constraints and quantity. Search only eligible options. The chat uses the in-process MCP registry to avoid a network round trip. Remote callers use the same functions over HTTP.
- Enforce diet and allergen metadata on the server even when chat is bypassed. Reject unknown allergen types in profiles. Extra chat filters apply to the search turn. For persistent restrictions use the profile.
- Preview creates a random five-minute ID bound to the user's cart. Profile or cart edits invalidate it. Placement checks eligibility and consumes the ID atomically. Above budget or ₹2,000 the first approval rotates the ID and requires a second action. A remote assistant must collect real consent. A token alone cannot prove a human said yes.
- The simulator derives status from elapsed time every 15 seconds. SSE polls the latest order every four seconds. Simulated delivery takes about a minute regardless of the displayed estimate.
- Rules make known paths cheap and predictable but do not understand arbitrary speech. A future model could propose typed filters without permission to issue confirmations. Keep checkout behind an explicit user event.

## Sharing and suggestions

The invitations table stores the hash of a random link code, an owner token hash and expiry. The raw link code stays in a URL fragment until the guest page sends it in a POST body. A contribution checks the two profiles, restaurant, current group and cart inside the owner transaction. The server invalidates pending checkout on changes. The guest only receives a filtered menu and an addition count. Anyone holding the link can add compatible items until revocation or expiry. Keep it private. The host polls while the invitation is active and the page is visible.

Genie interprets a limited set of Hinglish phrases and ranks eligible dishes for breakfast, lunch, snacks or dinner in Indian time. Suggestions save dish IDs with the user so “second” refers to the displayed option. The selection is rechecked by add_to_cart. A recommendation does not itself add anything. The optional local Whisper model only transcribes speech. It has no ordering permissions.

## Verification

An authenticated GET to /api/status returns the storage engine and catalogue counts without credentials. Run smoke.py against a test URL to check the external SDK path. The group test uses separate guest tokens and verifies that an incompatible addition and a stale host approval are both rejected.
