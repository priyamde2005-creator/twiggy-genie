import asyncio, httpx
from evals import client, fresh, tool, chat
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def run():
    assert client.post("/mcp").status_code == 401
    fresh(dict(city="Bengaluru", diet="veg", allergens=["peanut"]))
    async with httpx.AsyncClient(
        headers=client.headers, trust_env=client.base_url.scheme == "https", timeout=75
    ) as h:
        async with streamable_http_client(
            str(client.base_url).rstrip("/") + "/mcp", http_client=h
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert len(tools) == 8 and all(x.outputSchema for x in tools)

                async def invoke(name, **args):
                    r = await session.call_tool(name, args)
                    assert not r.isError, r
                    return r.structuredContent

                assert (await invoke("get_menu", restaurant_id="R001"))["items"]
                assert (await invoke("search_restaurants", query="dosa"))["items"]
                assert (await invoke("add_to_cart", dish_id="D0001", quantity=7))[
                    "total"
                ] == 2401
                assert (await invoke("place_order", confirmation_id="fake"))["error"]
                key = (await invoke("preview_order"))["confirmation_id"]
                await invoke("add_to_cart", dish_id="D0001", quantity=1)
                assert (await invoke("place_order", confirmation_id=key))["error"]
                key = (await invoke("preview_order"))["confirmation_id"]
                again = await invoke("place_order", confirmation_id=key)
                assert not again["order_id"] and again["confirmation_id"] != key
                key = again["confirmation_id"]
                res = await invoke("place_order", confirmation_id=key)
                assert res["status"] == "PLACED"
                assert (await invoke("place_order", confirmation_id=key))["error"]
                fresh({})
                assert tool("track_order", order_id=res["order_id"])["error"]
                assert (await invoke("track_order"))["status"] in ["PLACED", "ACCEPTED"]
                assert (await invoke("cancel_order", order_id=res["order_id"]))[
                    "status"
                ] == "CANCELLED"
                assert not (await invoke("view_cart"))["items"]
    print("All eight MCP tools, auth, confirmation and isolation passed")
    fresh({"budget": 2000})
    chat("dosa")
    _, events = chat("make it two")
    assert tool("view_cart")["items"][0]["quantity"] == 2
    assert "PLACED" in chat("yes", events[-1]["confirmation_id"])[0]
    print("Chat edit and approval passed")


asyncio.run(run())


def group_and_safety():
    import json
    from pathlib import Path

    if not Path("data/dishes.json").exists():
        from seed import extract

        extract()
    restaurants = {
        r["id"]: r for r in json.loads(Path("data/restaurants.json").read_text())
    }
    dishes = json.loads(Path("data/dishes.json").read_text())
    for allergen in [
        "peanut",
        "egg",
        "tree_nut",
        "shellfish",
        "dairy",
        "gluten",
        "soy",
    ]:
        d = next(
            x
            for x in dishes
            if allergen in x["allergens"] and restaurants[x["restaurant_id"]]["is_open"]
        )
        fresh(
            dict(
                city=restaurants[d["restaurant_id"]]["city"],
                diet="nonveg",
                allergens=[allergen],
            )
        )
        assert (
            tool("add_to_cart", dish_id=d["id"])["error"]
            == "Blocked by diet or allergy"
        )
    closed = next(x for x in dishes if not restaurants[x["restaurant_id"]]["is_open"])
    fresh(dict(city=restaurants[closed["restaurant_id"]]["city"], diet="nonveg"))
    assert tool("add_to_cart", dish_id=closed["id"])["error"]
    fresh({})
    a = client.headers["Authorization"]

    def post(route, **data):
        return client.post("/api/group" + route, json=data)

    assert post("").status_code == 409
    tool("add_to_cart", dish_id="D0001")
    code = post("").json()["code"]
    key = tool("preview_order")["confirmation_id"]
    fresh({"diet": "jain"})
    assert post("/menu", code=code, dish_id="D0001").status_code == 403
    fresh({})
    assert post("/menu", code=code, dish_id="D0001").status_code == 200
    assert not tool("view_cart")["items"]
    client.headers["Authorization"] = a
    assert tool("view_cart")["total"] == 686
    assert tool("place_order", confirmation_id=key)["error"]
    assert client.delete("/api/group").is_success
    assert post("/menu", code=code).status_code == 410
    fresh({})
    assert "Reply with a number" in chat("kya khau")[0]
    assert not tool("view_cart")["items"]
    chat("first")
    chat("ek aur")
    assert tool("view_cart")["items"][0]["quantity"] == 2
    print("Allergen guards, closed shop, group permissions and Hinglish passed")


group_and_safety()
