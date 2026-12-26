import asyncio, hashlib, json, math, os, re, secrets, sqlite3, time
from contextlib import contextmanager, asynccontextmanager
from contextvars import ContextVar
from typing import Literal
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field, field_validator


if not os.path.exists("data/dishes.json"):
    from seed import extract

    extract()


def load(name):
    return {x["id"]: x for x in json.load(open("data/" + name + ".json"))}


restaurants = load("restaurants")
for r in restaurants.values():
    del r["description"]
dishes = load("dishes")
cities = {r["city"] for r in restaurants.values()}
centers = {}
for city in cities:
    group = [r for r in restaurants.values() if r["city"] == city]
    centers[city] = [sum(r[k] for r in group) / len(group) for k in ["lat", "lng"]]


def normalize(a):
    return {
        "peanuts": "peanut",
        "milk": "dairy",
        "eggs": "egg",
        "tree_nuts": "tree_nut",
        "nuts": "nut",
        "prawn": "shellfish",
        "wheat": "gluten",
    }.get(a, a)


def allergens(values):
    result = set()
    for value in values:
        a = normalize(value.strip().lower().replace(" ", "_"))
        if a == "nut":
            result.update(["peanut", "tree_nut"])
        elif a in ["peanut", "tree_nut", "egg", "gluten", "dairy", "shellfish", "soy"]:
            result.add(a)
        else:
            raise ValueError("Unsupported allergen")
    return sorted(result)


class Profile(BaseModel):
    city: str = "Bengaluru"
    diet: Literal["veg", "jain", "nonveg", "eggetarian"] = "veg"
    budget: int = Field(500, gt=0)
    address: str = Field("City centre", max_length=200)
    lat: float | None = Field(None, ge=-90, le=90)
    lng: float | None = Field(None, ge=-180, le=180)
    allergens: list[str] = []

    @field_validator("city")
    @classmethod
    def valid(cls, v):
        if v.title() not in cities:
            raise ValueError("Unsupported city")
        return v.title()

    @field_validator("allergens")
    @classmethod
    def safe(cls, v):
        return allergens(v)


class Login(BaseModel):
    email: str = Field(pattern=r"^\S+@\S+\.\S+$", max_length=200)
    password: str = Field(min_length=8, max_length=128)


class Signup(Login):
    profile: Profile = Profile()


db = os.getenv("DB_PATH", "genie.db")
dsn = os.getenv("DATABASE_URL")
pool = None
conflicts = (sqlite3.IntegrityError,)
if dsn:
    import psycopg
    from psycopg_pool import ConnectionPool

    pool = ConnectionPool(
        dsn,
        min_size=0,
        max_size=5,
        timeout=20,
        kwargs={"prepare_threshold": None},
        check=ConnectionPool.check_connection,
    )
    conflicts += (psycopg.errors.UniqueViolation,)


class Database:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, args=()):
        return self.conn.execute(sql.replace("?", "%s") if pool else sql, args)


@contextmanager
def connect():
    with pool.connection() if pool else sqlite3.connect(db, timeout=10) as raw:
        yield Database(raw)
    if not pool:
        raw.close()


with connect() as conn:
    conn.execute(
        "create table if not exists users(email text unique,password text,token text primary key,expires double precision,state text)"
    )
    conn.execute(
        "create table if not exists invitations(code text primary key,owner text unique,expires double precision)"
    )
uid = ContextVar("user")


def digest(t):
    return hashlib.sha256(t.encode()).hexdigest()


ph = PasswordHasher()


def create(p, email=None, password=None):
    t = secrets.token_urlsafe(32)
    state = dict(profile=p.model_dump(), cart={}, orders=[], pending=None)
    try:
        with connect() as c:
            c.execute(
                "insert into users values(?,?,?,?,?)",
                (email, password, digest(t), time.time() + 86400, json.dumps(state)),
            )
    except conflicts:
        raise HTTPException(409, "Account already exists")
    return {"token": t}


@contextmanager
def state(owner=None, read=False):
    who = owner or uid.get()
    with connect() as c:
        if not pool and not read:
            c.execute("begin immediate")
        lock = " for update" if pool and not read else ""
        row = c.execute(
            "select state from users where token=? and expires>?" + lock,
            (who, time.time()),
        ).fetchone()
        if not row:
            raise HTTPException(401, "Session expired")
        s = json.loads(row[0])
        yield s
        if not read:
            if not s["cart"]:
                s.pop("restrictions", None)
            g = s.get("group")
            if g and (
                not s["cart"]
                or any(dishes[k]["restaurant_id"] != g["rid"] for k in s["cart"])
            ):
                s.pop("group", None)
            if s != json.loads(row[0]):
                c.execute(
                    "update users set state=? where token=?", (json.dumps(s), who)
                )


def allowed(d, p):
    return not set(d["allergens"]).intersection(p["allergens"]) and (
        p["diet"] == "nonveg"
        or (d["veg_type"] == "veg" and (p["diet"] != "jain" or d["jain_friendly"]))
        or (p["diet"] == "eggetarian" and d["veg_type"] == "egg")
    )


def item(d, p):
    r = restaurants[d["restaurant_id"]]
    a, b = centers[p["city"]] if None in (p["lat"], p["lng"]) else (p["lat"], p["lng"])
    km = 111 * math.hypot(a - r["lat"], (b - r["lng"]) * math.cos(math.radians(a)))
    return dict(**d, restaurant=r["name"], eta=d["prep_minutes"] + math.ceil(2 * km))


class Dish(BaseModel):
    id: str
    name: str
    restaurant_id: str
    restaurant: str
    veg_type: str
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: int
    rating: float
    eta: int
    prep_minutes: int
    quantity: int = 1


class Restaurant(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    rating: float
    is_open: bool


class Result(BaseModel):
    items: list[Dish] = []
    restaurants: list[Restaurant] = []
    total: int = 0
    confirmation_id: str | None = None
    requires_second_confirmation: bool = False
    order_id: str | None = None
    status: str | None = None
    error: str | None = None


mcp = FastMCP(
    "Twiggy",
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "localhost:*",
            "127.0.0.1:*",
            "testserver",
            os.getenv("RENDER_EXTERNAL_HOSTNAME", "localhost"),
            os.getenv("PUBLIC_HOST", "localhost"),
        ],
        allowed_origins=[
            "http://localhost:*",
            "http://127.0.0.1:*",
            "https://"
            + os.getenv(
                "RENDER_EXTERNAL_HOSTNAME", os.getenv("PUBLIC_HOST", "localhost")
            ),
        ],
    ),
)


@mcp.tool()
def search_restaurants(
    query: str = "",
    cuisine: str = "",
    veg: bool = False,
    max_price: int = 100000,
    min_rating: float = 0,
    max_eta: int = 10000,
    min_spice: int = 1,
    max_spice: int = 5,
    exclude: list[str] = [],
    jain: bool = False,
    restaurant_id: str = "",
    sort_by: Literal["rating", "price", "eta"] = "rating",
) -> Result:
    """Open local restaurants and matching dishes. ETA in minutes. Rating filters restaurants."""
    with state(read=True) as s:
        p = s["profile"]
    p["allergens"] += allergens(exclude)
    found = []
    for d in dishes.values():
        r = restaurants[d["restaurant_id"]]
        if (
            r["city"] != p["city"]
            or not r["is_open"]
            or r["rating"] < min_rating
            or cuisine.lower() not in r["cuisine"].lower()
        ):
            continue
        if restaurant_id and restaurant_id != r["id"]:
            continue
        if (
            query.lower()
            not in (d["name"] + " " + r["name"] + " " + r["cuisine"]).lower()
        ):
            continue
        if (
            not allowed(d, p)
            or d["price"] > max_price
            or not min_spice <= d["spice_level"] <= max_spice
        ):
            continue
        if (veg or jain) and d["veg_type"] != "veg" or jain and not d["jain_friendly"]:
            continue
        x = item(d, p)
        if x["eta"] <= max_eta:
            found.append(x)
    found.sort(key=lambda x: x[sort_by], reverse=sort_by == "rating")
    return Result(
        items=found,
        restaurants=[
            restaurants[k] for k in dict.fromkeys(x["restaurant_id"] for x in found)
        ],
    )


@mcp.tool()
def get_menu(restaurant_id: str) -> Result:
    """Profile-compatible dishes at one local restaurant, including open flag."""
    with state(read=True) as s:
        p = s["profile"]
    r = restaurants.get(restaurant_id)
    if not r or r["city"] != p["city"]:
        return Result(error="Restaurant unavailable")
    return Result(
        restaurants=[r],
        items=[
            item(d, p)
            for d in dishes.values()
            if d["restaurant_id"] == restaurant_id and allowed(d, p)
        ],
    )


def cart(s):
    p = s["profile"]
    rows = []
    restrictions = s.get("restrictions", {})
    for k, n in s["cart"].items():
        check = dishes[k]
        if (
            set(check["allergens"]).intersection(restrictions.get("avoid", []))
            or restrictions.get("veg")
            and check["veg_type"] != "veg"
            or restrictions.get("jain")
            and (not check["jain_friendly"] or check["veg_type"] != "veg")
        ):
            return Result(error="Blocked by this cart’s dietary restrictions")
        d = dishes[k]
        r = restaurants[d["restaurant_id"]]
        if not allowed(d, p):
            return Result(error="Blocked by diet or allergy")
        if not r["is_open"] or r["city"] != p["city"]:
            return Result(error="Closed or outside your city")
        rows.append(dict(**item(d, p), quantity=n))
    total = sum(x["price"] * x["quantity"] for x in rows)
    return Result(
        items=rows,
        total=total,
        requires_second_confirmation=total
        > min(2000, p["budget"], restrictions.get("budget", p["budget"])),
    )


@mcp.tool()
def add_to_cart(
    dish_id: str,
    quantity: int = 1,
    mode: Literal["add", "set", "swap"] = "add",
    replace_id: str = "",
) -> Result:
    """Add servings, set quantity (zero removes), or atomically swap replace_id."""
    with state() as s:
        c = s["cart"].copy()
        if mode == "swap":
            if replace_id not in c:
                return Result(error="Missing original dish")
            del c[replace_id]
        n = quantity + (c.get(dish_id, 0) if mode == "add" else 0)
        if (
            dish_id not in dishes
            or quantity < 0
            or n > 99
            or (quantity == 0 and mode != "set")
        ):
            return Result(error="Invalid dish or quantity")
        if n:
            c[dish_id] = n
        else:
            c.pop(dish_id, None)
        if len({dishes[k]["restaurant_id"] for k in c}) > 1:
            return Result(error="One restaurant per cart. Clear the cart first.")
        result = cart(dict(s, cart=c))
        if not result.error:
            s.update(cart=c, pending=None)
        return result


@mcp.tool()
def view_cart() -> Result:
    """Current user cart in rupees."""
    with state(read=True) as s:
        return cart(s)


@mcp.tool()
def preview_order() -> Result:
    """Show contents and request explicit yes. ID expires in five minutes."""
    with state() as s:
        out = cart(s)
        if not out.items:
            return Result(error="Cart empty")
        out.confirmation_id = secrets.token_urlsafe(24)
        s["pending"] = dict(
            id=out.confirmation_id,
            expires=time.time() + 300,
            cart=s["cart"].copy(),
            again=False,
        )
        return out


@mcp.tool()
def place_order(confirmation_id: str) -> Result:
    """Only after explicit approval. If a new ID comes back, ask again before using it."""
    with state() as s:
        q = s["pending"]
        out = cart(s)
        if (
            not q
            or confirmation_id != q["id"]
            or q["expires"] <= time.time()
            or q["cart"] != s["cart"]
            or not out.items
        ):
            return Result(error="Invalid or expired approval. Preview again.")
        if out.requires_second_confirmation and not q["again"]:
            q.update(id=secrets.token_urlsafe(24), again=True)
            out.confirmation_id = q["id"]
            return out
        out.status = "PLACED"
        out.order_id = secrets.token_hex(6)
        out.requires_second_confirmation = False
        s["orders"].append(
            dict(
                at=time.time(), address=s["profile"]["address"], result=out.model_dump()
            )
        )
        s.update(cart={}, pending=None)
        return out


def order(key, cancel=False):
    with state(read=not cancel) as s:
        for o in reversed(s["orders"]):
            x = o["result"]
            if key and x["order_id"] != key:
                continue
            if x["status"] != "CANCELLED":
                step = min(4, int((time.time() - o["at"]) // 15))
                x["status"] = [
                    "PLACED",
                    "ACCEPTED",
                    "PREPARING",
                    "OUT_FOR_DELIVERY",
                    "DELIVERED",
                ][step]
                if cancel:
                    if step >= 2:
                        return Result(error="Too late to cancel")
                    x["status"] = "CANCELLED"
            return Result(**x)
        return Result(error="Order not found")


@mcp.tool()
def track_order(order_id: str = "") -> Result:
    """Track an order or the latest order."""
    return order(order_id)


@mcp.tool()
def cancel_order(order_id: str) -> Result:
    """Cancel before preparation begins."""
    return order(order_id, True)


remote = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(app):
    async with mcp.session_manager.run():
        yield


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def auth(request: Request, call_next):
    if request.url.path.startswith(("/api/", "/mcp")) and request.url.path not in [
        "/api/eval/token",
        "/api/signup",
        "/api/login",
    ]:
        token = request.headers.get("authorization", "")
        if not token.startswith("Bearer "):
            return JSONResponse({"detail": "Bearer token required"}, 401)
        uid.set(digest(token[7:]))
        with connect() as c:
            if not c.execute(
                "select 1 from users where token=? and expires>?",
                (uid.get(), time.time()),
            ).fetchone():
                return JSONResponse({"detail": "Expired or invalid session"}, 401)
    return await call_next(request)


@app.get("/")
def home():
    return FileResponse("index.html")


@app.post("/api/eval/token")
def fresh(p: Profile):
    return create(p)


@app.post("/api/signup")
def signup(data: Signup):
    return create(data.profile, data.email.lower(), ph.hash(data.password))


@app.post("/api/login")
def login(data: Login):
    with connect() as c:
        row = c.execute(
            "select password from users where email=?", (data.email.lower(),)
        ).fetchone()
        try:
            if row and ph.verify(row[0], data.password):
                t = secrets.token_urlsafe(32)
                c.execute(
                    "update users set token=?,expires=? where email=?",
                    (digest(t), time.time() + 86400, data.email.lower()),
                )
                return {"token": t}
        except VerifyMismatchError:
            pass
        raise HTTPException(401, "Check email and password")


@app.get("/api/profile")
def profile():
    with state(read=True) as s:
        return s["profile"]


@app.put("/api/profile")
def change(p: Profile):
    with state() as s:
        s.update(
            profile=p.model_dump(),
            cart={},
            pending=None,
            offers=[],
            filters={},
            restrictions={},
        )
    return p


class Contribution(BaseModel):
    code: str = Field(min_length=24, max_length=80)
    dish_id: str = ""
    quantity: int = Field(default=1, ge=1, le=5)


@app.post("/api/group")
def invite():
    with state() as s:
        if not s["cart"]:
            raise HTTPException(409, "Add a dish before inviting friends.")
        rid = dishes[next(iter(s["cart"]))]["restaurant_id"]
        code = secrets.token_urlsafe(24)
        s["group"] = dict(code=digest(code), rid=rid)
        s["pending"] = None
    with connect() as c:
        c.execute(
            "delete from invitations where owner=? or expires<=?",
            (uid.get(), time.time()),
        )
        c.execute(
            "insert into invitations values(?,?,?)",
            (digest(code), uid.get(), time.time() + 1800),
        )
    return {"code": code}


@app.delete("/api/group")
def revoke():
    with state() as s:
        s.pop("group", None)
    return {"closed": True}


@app.post("/api/group/menu")
def contribution(data: Contribution):
    """A guest can see a filtered menu and add servings, never approve or inspect the owner's cart."""
    guest = profile()
    code = digest(data.code)
    with connect() as c:
        row = c.execute(
            "select owner from invitations where code=? and expires>?",
            (code, time.time()),
        ).fetchone()
    if not row:
        raise HTTPException(410, "Invitation expired")
    with state(row[0]) as s:
        g = s.get("group")
        if not g or g["code"] != code or not s["cart"]:
            raise HTTPException(410, "Group closed")
        p = s["profile"]
        menu = [
            item(d, p)
            for d in dishes.values()
            if d["restaurant_id"] == g["rid"] and allowed(d, p) and allowed(d, guest)
        ]
        if not data.dish_id:
            return {"items": menu, "city": p["city"]}
        if data.dish_id not in {d["id"] for d in menu}:
            raise HTTPException(403, "Incompatible dish")
        candidate = s["cart"].copy()
        candidate[data.dish_id] = candidate.get(data.dish_id, 0) + data.quantity
        check = cart(dict(s, cart=candidate))
        if check.error or sum(candidate.values()) > 99:
            raise HTTPException(409, "Cannot add that quantity or dish")
        s.update(cart=candidate, pending=None)
        return {"added": data.quantity}


@app.get("/api/status")
def status_info():
    return {
        "storage": "postgres" if pool else "sqlite",
        "restaurants": len(restaurants),
        "dishes": len(dishes),
    }


@app.post("/api/tools/{name}")
async def tool(name: str, args: dict):
    try:
        return (await mcp.call_tool(name, args))[1]
    except Exception:
        raise HTTPException(422, "Invalid tool or arguments")


def event(x):
    return json.dumps(x, ensure_ascii=False) + "\n"


@app.get("/api/events")
async def events():
    async def stream():
        last = None
        while True:
            x = await asyncio.to_thread(track_order)
            if x.status and (x.order_id, x.status) != last:
                yield "data: " + x.model_dump_json() + "\n\n"
                last = (x.order_id, x.status)
            else:
                yield ": active\n\n"
            if x.status in (None, "DELIVERED", "CANCELLED"):
                return
            await asyncio.sleep(4)

    return StreamingResponse(stream(), media_type="text/event-stream")


class Message(BaseModel):
    text: str = Field(max_length=400)
    confirmation_id: str = ""


async def agent(msg, call):
    t = msg.text.lower().strip().strip(".!?")
    p = profile()

    def show(x):
        if x.get("error"):
            return x["error"]
        if x.get("status"):
            return f"Order #{x['order_id']} · {x['status']}"
        if not x["items"]:
            return "Your cart is empty."
        summary = ", ".join(
            f"{d['quantity']} × {d['name']} from {d['restaurant']}" for d in x["items"]
        )
        extra = (
            " Above your budget or ₹2,000. Two approvals required."
            if x["requires_second_confirmation"]
            else ""
        )
        return f"{summary} · ₹{x['total']} · {max(d['eta'] for d in x['items'])} min.{extra} Place this order? Reply yes."

    # Deterministic Hindi/English intent normalization. No external text service.
    translations = {
        "haan ji": "yes",
        "bilkul": "yes",
        "nahi chahiye": "no",
        "cart dikhao": "show cart",
        "mera order kahan hai": "track order",
        "order cancel karo": "cancel order",
        "do kar do": "make it two",
        "isko do karo": "make it two",
        "ek aur": "one more",
        "aur dikhao": "more options",
        "kya khau": "suggest",
        "kya khaun": "suggest",
        "kuch suggest karo": "suggest",
        "kya milega": "menu",
        "kya hai": "menu",
    }
    t = translations.get(t, t)
    for phrase, word in [
        ("kam teekha", "less spicy"),
        ("kam tikha", "less spicy"),
        ("teekha", "spicy"),
        ("tikha", "spicy"),
        ("jaldi", "quick"),
        ("sasta", "cheap"),
        ("meetha", "dessert"),
        ("shakahari", "vegetarian"),
        ("bina", "without"),
        ("moongfali", "peanut"),
        ("doodh", "milk"),
        ("anda", "egg"),
        ("biriyani", "biryani"),
        ("dosai", "dosa"),
        ("briyani", "biryani"),
        ("not spicy", "mild"),
        ("less hot", "less spicy"),
        ("make that", "make it"),
    ]:
        t = re.sub(r"\b" + phrase + r"\b", word, t)
    t = re.sub(
        r"₹?(\d+)\s*(?:rupees |rupaye |rs )?(?:ke andar|se kam|tak)", r"under \1", t
    )
    t = re.sub(
        r"\b(peanut|milk|egg|soy|gluten|dairy)s? (?:mat dalna|nahi|ke bina)",
        r"without \1",
        t,
    )
    t = re.sub(
        r"^(?:mujhe |please |can i get |i want )(?=(?:do|ek|two|three|\d+)\s)", "", t
    )
    if re.search(r"\b(don't|do not|never|mat) (?:order|place|cancel|add)", t):
        return "No action taken. What would you like instead?"
    if t in ["one more", "add another", "add one more", "double it", "half it"]:
        rows = (await call("view_cart"))["items"]
        if len(rows) != 1:
            return "Which dish should I change?"
        count = rows[0]["quantity"]
        count = (
            count * 2
            if t == "double it"
            else max(1, count // 2)
            if t == "half it"
            else count + 1
        )
        t = f"make it {count}"
    selection = re.fullmatch(
        r"(?:option |pick |choose |number |the )?(1|2|3|first|second|third)(?: one)?", t
    )
    if selection:
        with state(read=True) as s:
            ids = s.get("offers", [])
            selected_filters = s.get("filters", {})
        idx = {"first": 1, "second": 2, "third": 3}.get(
            selection[1], int(selection[1]) if selection[1].isdigit() else 0
        ) - 1
        if idx >= len(ids):
            return "Which dish would you like?"
        result = await call("add_to_cart", dish_id=ids[idx])
        if result["error"]:
            return result["error"]
        with state() as s:
            r = s.setdefault("restrictions", {})
            r["avoid"] = sorted(
                set(r.get("avoid", []) + allergens(selected_filters.get("exclude", [])))
            )
            for k in ["veg", "jain"]:
                r[k] = r.get(k, False) or selected_filters.get(k, False)
            r["budget"] = min(
                selected_filters.get("max_price", p["budget"]),
                r.get("budget", p["budget"]),
            )
        return show(await call("preview_order"))
    if t in ("yes", "haan", "ha", "confirm", "yes please"):
        if not msg.confirmation_id:
            return "Please preview your cart first."
        x = await call("place_order", confirmation_id=msg.confirmation_id)
        if x.get("confirmation_id"):
            return (
                f"₹{x['total']} exceeds your budget or ₹2,000. Confirm again with yes?"
            )
        return show(x)
    if t in ("no", "nahi", "stop"):
        with state() as s:
            s["pending"] = None
        return "No order placed. Your cart is saved."
    if t in ("preview", "checkout", "cart", "show cart", "view cart"):
        return show(await call("preview_order"))
    if re.search(r"\b(track|status|cancel|where is my order)\b", t):
        x = await call("track_order")
        if "cancel" in t and x.get("order_id"):
            x = await call("cancel_order", order_id=x["order_id"])
        return show(x)
    if t in {"hi", "hi genie", "hello", "hey", "hey genie", "namaste", "help"}:
        return f"Hi! I’m Genie. I can find {p['diet']} meals in {p['city']}. Try “spicy under ₹300” or type “cuisines” to explore."
    browsing = t in {
        "menu",
        "cuisine",
        "cuisines",
        "show cuisines",
        "show menu",
        "what cuisines do you have",
        "what is available",
        "options",
        "what cuisines are available",
    }
    sweets = bool(re.search(r"\b(cakes?|mithai|sweet|sweets|dessert options)\b", t))
    if browsing or sweets:
        data = await call(
            "search_restaurants",
            cuisine="Desserts" if sweets else "",
            max_price=p["budget"],
        )
        if not data["items"]:
            return f"I couldn’t find any {'desserts' if sweets else 'meals'} matching your preferences within ₹{p['budget']} in {p['city']}. Would you like to browse another category?"
        if browsing:
            labels = sorted({r["cuisine"] for r in data["restaurants"]})
            return (
                f"Available in {p['city']} within ₹{p['budget']}: "
                + ", ".join(labels)
                + ". Which would you like to try?"
            )
        choices = {}
        for d in data["items"]:
            name = d["name"].split(" (")[0]
            if name not in choices:
                choices[name] = d["price"]
        prefix = (
            "Milk cake isn’t on our menu. "
            if "milk cake" in t
            else "Cake isn’t on our menu. "
            if "cake" in t
            else ""
        )
        return (
            prefix
            + "Desserts available now: "
            + ", ".join(f"{name} (₹{cost})" for name, cost in list(choices.items())[:4])
            + ". Which one sounds good?"
        )
    c = (await call("view_cart"))["items"]
    if t in ("clear", "clear cart", "empty cart"):
        for d in c:
            await call("add_to_cart", dish_id=d["id"], quantity=0, mode="set")
        return "Cart cleared."
    match = re.search(r"(?:make it |for |^order |^)(\d+|one|two|three|do|ek)\b", t)
    n = (
        {"one": 1, "two": 2, "three": 3, "do": 2, "ek": 1}.get(
            match[1], int(match[1]) if match and match[1].isdigit() else 1
        )
        if match
        else 1
    )
    old = None
    if re.search(r"make it|swap|replace|remove|instead", t) or (
        "less spicy" in t and c
    ):
        targets = [
            x
            for x in c
            if any(w in t.split() for w in x["name"].lower().split() if len(w) > 3)
        ]
        if len(targets or c) != 1:
            return "Which dish do you mean?"
        old = (targets or c)[0]
        if ("make it" in t and "less spicy" not in t) or "remove" in t:
            if not match and "remove" not in t:
                return "How many servings?"
            x = await call(
                "add_to_cart",
                dish_id=old["id"],
                quantity=0 if "remove" in t else n,
                mode="set",
            )
            if x["error"]:
                return x["error"]
            return show(await call("preview_order"))
        n = old["quantity"]
        t = re.split(r" for | with ", t)[-1]
    if t in (
        "usual",
        "my usual",
        "repeat order",
        "order again",
        "reorder",
        "order my usual",
    ):
        x = await call("track_order")
        if not x["items"] or x["status"] == "CANCELLED":
            return "No recent meal available. What would you like?"
        if c:
            return "Clear your cart before repeating an order."
        for d in x["items"]:
            await call("add_to_cart", dish_id=d["id"], quantity=d["quantity"])
        return show(await call("preview_order"))
    limit = re.search(
        r"(?:under|below|budget|within|less than)\s*₹?\s*(\d+)(?!\d|\s*min)", t
    )
    eta = re.search(r"(\d+)\s*min", t)
    avoid = []
    for a in [
        "peanut",
        "tree nut",
        "soy",
        "gluten",
        "dairy",
        "egg",
        "shellfish",
        "milk",
        "nut",
    ]:
        if re.search(
            r"(?:no |without |allergic to )" + a + r"s?\b|" + a + r"[ -]free", t
        ):
            avoid.append(a)
    t = t.replace("biryanis", "biryani")
    cuisine = next(
        (
            r["cuisine"]
            for r in restaurants.values()
            if r["cuisine"].lower().rstrip("s") in t
        ),
        "",
    )
    names = {d["name"].split(" (")[0].lower() for d in dishes.values()}
    q = next((v for v in sorted(names, key=len, reverse=True) if v in t), "")
    if not q:
        q = next(
            (
                v
                for v in "chicken biryani|paneer|dosa|biryani|salad|idli|prawn|noodles|chicken|fish|thali|rice|brownie|chole|paratha|chaat|vada|khichdi|gulab jamun".split(
                    "|"
                )
                if v in t
            ),
            "",
        )
    if re.search(
        r"\b(no|without) (chicken|paneer|rice|fish|prawn|meat|onion|garlic|sugar)\b", t
    ):
        return (
            "I can’t verify that ingredient exclusion. Which other dish would you like?"
        )
    if re.search(
        r"\b(?:allergic to|without|free of|no) (?:sesame|mustard|celery|coconut|fish|corn|garlic|onion|sugar|lactose)\b",
        t,
    ):
        return "That ingredient isn't tracked reliably. I can't confirm a match."
    if "light" in t and not cuisine and not q:
        cuisine = "Healthy"
    if cuisine == "Biryani" and q:
        cuisine = ""
    source = re.search(r"from ([\w ]+? \d+)\b", t)
    if source:
        q = source[1]
    browsing_options = bool(
        re.search(
            r"\b(suggest|recommend|options|suggestions|recommendations|dikhao|show me|find|what can i eat)\b",
            t,
        )
    )
    if browsing_options:
        with state(read=True) as s:
            previous = s.get("filters", {}) if t == "more options" else {}
            seen = s.get("offers", []) if previous else []
        if previous:
            filters = previous
        else:
            filters = {
                "query": q,
                "cuisine": cuisine,
                "max_price": int(limit[1]) if limit else p["budget"],
                "exclude": avoid,
                "min_spice": 4 if "spicy" in t and "less spicy" not in t else 1,
                "max_spice": 2 if "mild" in t or "less spicy" in t else 5,
                "max_eta": int(eta[1]) if eta else 10000,
                "jain": "jain" in t,
                "veg": bool(re.search(r"\bveg(etarian)?\b", t)),
                "restaurant_id": c[0]["restaurant_id"] if c else "",
            }
        candidates = (await call("search_restaurants", **filters))["items"]
        hour = time.gmtime(time.time() + 19800).tm_hour
        meal, preferred = (
            ("breakfast", "South Indian")
            if 5 <= hour < 11
            else ("lunch", "North Indian")
            if 11 <= hour < 16
            else ("snacks", "Street Food")
            if 16 <= hour < 19
            else ("dinner", "Biryani")
        )
        candidates.sort(
            key=lambda x: (
                restaurants[x["restaurant_id"]]["cuisine"] != preferred,
                -x["rating"],
                x["eta"],
            )
        )
        choices = {}
        for d in candidates:
            if d["id"] not in seen:
                choices.setdefault(d["name"].split(" (")[0], d)
            if len(choices) == 3:
                break
        with state() as s:
            s["offers"] = [d["id"] for d in choices.values()]
            s["filters"] = filters
        if not choices:
            return "No match within your preferences. Try another cuisine?"
        return (
            f"My picks for {meal} (IST):\n"
            + "\n".join(
                f"{i}. {d['name']} · ₹{d['price']} · {d['eta']} min · ★ {d['rating']}"
                for i, d in enumerate(choices.values(), 1)
            )
            + "\nReply with a number to add one, or say “more options”."
        )
    if not any(
        [
            q,
            cuisine,
            old,
            limit,
            eta,
            re.search(
                "spicy|teekha|light|lunch|dinner|breakfast|jain|vegetarian|cheap|quick|healthy|veg food",
                t,
            ),
        ]
    ):
        return "What dish or cuisine would you like?"
    if n < 1 or n > 99:
        return "How many servings, from 1 to 99?"
    cap = (
        (int(limit[1]) - sum(x["quantity"] * x["price"] for x in c if x != old)) // n
        if limit
        else 100000
    )
    mild = "less spicy" in t or "mild" in t
    with state(read=True) as s:
        restrictions = s.get("restrictions", {}) if c else {}
    avoid = sorted(set(avoid + restrictions.get("avoid", [])))
    onlyveg = restrictions.get("veg", False) or bool(
        re.search(r"(?<!non )(?<!non-)\bveg(etarian)?\b", t)
    )
    onlyjain = restrictions.get("jain", False) or "jain" in t
    result = await call(
        "search_restaurants",
        query=q,
        cuisine=cuisine,
        max_price=cap,
        max_eta=int(eta[1]) if eta else 10000,
        exclude=avoid,
        veg=onlyveg,
        jain=onlyjain,
        min_spice=4 if not mild and ("spicy" in t or "teekha" in t) else 1,
        max_spice=old["spice_level"] - 1 if old and mild else 2 if mild else 5,
        restaurant_id=c[0]["restaurant_id"] if c and not (old and len(c) == 1) else "",
        sort_by="eta"
        if "quick" in t
        else "price"
        if "cheap" in t or n > 1
        else "rating",
    )
    options = result["items"]
    if not options and n > 1 and q and not c and not source:
        alternatives = await call(
            "search_restaurants",
            query=q.split()[0],
            max_price=cap,
            max_eta=int(eta[1]) if eta else 10000,
            exclude=avoid,
            veg="veg" in t,
            jain="jain" in t,
            sort_by="rating",
        )
        if alternatives["items"]:
            d = alternatives["items"][0]
            cost = d["price"] * n
            warning = (
                " This exceeds your budget or ₹2,000 and needs two approvals."
                if cost > min(p["budget"], 2000)
                else ""
            )
            return f"No exact match. {n} × {d['name']} would cost ₹{cost}.{warning} Would you like to request that dish by name?"
    if not options:
        return "No match within your food preferences, location and filters. Try another dish?"
    d = options[0]
    if not limit and d["price"] * n > p["budget"] and n == 1:
        d = next((x for x in options if x["price"] <= p["budget"]), d)
    x = await call(
        "add_to_cart",
        dish_id=d["id"],
        quantity=n,
        mode="swap" if old else "add",
        replace_id=old["id"] if old else "",
    )
    if x["error"]:
        return x["error"]
    with state() as s:
        s["restrictions"] = dict(
            avoid=allergens(avoid),
            veg=onlyveg,
            jain=onlyjain,
            budget=min(
                int(limit[1]) if limit else p["budget"],
                restrictions.get("budget", p["budget"]),
            ),
        )
    return show(await call("preview_order"))


@app.post("/api/chat")
async def chat(msg: Message):
    async def stream():
        queue = asyncio.Queue()

        async def call(name, **args):
            x = (await mcp.call_tool(name, args))[1]
            await queue.put(
                dict(
                    tool=name,
                    count=len(x["items"]),
                    error=x["error"],
                    confirmation_id=x["confirmation_id"],
                )
            )
            return x

        async def run():
            try:
                return await agent(msg, call)
            finally:
                await queue.put(None)

        task = asyncio.create_task(run())
        while (trace := await queue.get()) is not None:
            yield event(trace)
        for word in (await task).split(" "):
            yield event(dict(text=word + " "))
            await asyncio.sleep(0.012)

    return StreamingResponse(
        stream(), media_type="application/x-ndjson", headers={"X-Accel-Buffering": "no"}
    )


app.mount("/", remote)
