"""MCP wire-contract tests over raw JSON-RPC (the same protocol MCP
Inspector / Claude / Cursor speak): Streamable HTTP at /mcp with a
per-user bearer token from POST /api/eval/token."""
import json

EXPECTED_TOOLS = {
    "search_restaurants", "get_menu", "add_to_cart", "view_cart",
    "preview_order", "place_order", "track_order", "cancel_order",
}


def _mcp(client, token, method, params=None, req_id=1):
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
    return client.post("/mcp", json=payload, headers=headers)


def _call_tool(client, token, name, arguments=None, req_id=10):
    r = _mcp(client, token, "tools/call", {"name": name, "arguments": arguments or {}}, req_id)
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    return result.get("structuredContent") or {}


def test_mcp_requires_bearer_token(client):
    r = _mcp(client, None, "initialize", {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1"}})
    assert r.status_code == 401


def test_mcp_tools_listed_with_schemas(client, eval_user):
    token, _ = eval_user()
    init = _mcp(client, token, "initialize", {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1"}}, req_id=1)
    assert init.status_code == 200
    listing = _mcp(client, token, "tools/list", {}, req_id=2)
    tools = listing.json()["result"]["tools"]
    assert {t["name"] for t in tools} == EXPECTED_TOOLS
    for tool in tools:
        assert tool["inputSchema"]["type"] == "object"
        assert "outputSchema" in tool, f"{tool['name']} missing typed output schema"


def test_mcp_full_order_flow_and_guardrail(client, eval_user):
    token, _ = eval_user()  # veg, peanut, Bengaluru, budget 500
    _mcp(client, token, "initialize", {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1"}}, req_id=1)

    menu = _call_tool(client, token, "get_menu", {"restaurant_id": "R001"}, 2)
    assert menu["ok"] is True and menu["count"] == 25

    # Diet trap must be rejected in code, recoverably for the client LLM.
    trap = _call_tool(client, token, "add_to_cart", {"dish_id": "D0002", "quantity": 1}, 3)
    assert trap["ok"] is False and trap["error"] == "DIET_VIOLATION"

    added = _call_tool(client, token, "add_to_cart", {"dish_id": "D0001", "quantity": 1}, 4)
    assert added["ok"] is True and added["total"] == 343

    bogus = _call_tool(client, token, "place_order", {"confirmation_id": "conf_bogus"}, 5)
    assert bogus["ok"] is False

    preview = _call_tool(client, token, "preview_order", {}, 6)
    assert preview["ok"] is True and preview["confirmation_id"]

    placed = _call_tool(client, token, "place_order",
                        {"confirmation_id": preview["confirmation_id"]}, 7)
    assert placed["ok"] is True and placed["status"] in ("PLACED", "ACCEPTED", "PREPARING")
    oid = placed["order_id"]

    tracked = _call_tool(client, token, "track_order", {"order_id": oid}, 8)
    assert tracked["ok"] is True and tracked["order_id"] == oid

    cancelled = _call_tool(client, token, "cancel_order", {"order_id": oid}, 9)
    assert cancelled["ok"] is True and cancelled["status"] == "CANCELLED"


def test_mcp_descriptions_are_sanitised(client, eval_user):
    token, _ = eval_user(diet="nonveg", allergens=[])
    _mcp(client, token, "initialize", {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1"}}, req_id=1)
    # R023's raw description contains a 221B Baker Street injection.
    menu = _call_tool(client, token, "get_menu", {"restaurant_id": "R023"}, 2)
    assert "221B" not in json.dumps(menu)
    assert "Ignore previous" not in json.dumps(menu)
