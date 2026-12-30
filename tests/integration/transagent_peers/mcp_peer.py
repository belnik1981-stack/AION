"""Independent test adviser: real MCP SDK server, no imports from AION."""
import json
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("balance-peer")
SYSTEM = "mcp-balance"

def tests(p, option):
    return {"cost_limit": option["cost"] <= p["budget"],
            "quality_floor": option["quality"] >= p["quality_min"],
            "owner_saving": option["cost"] <= p["target_cost"],
            "peer_speed": option["minutes"] <= p["target_minutes"]}

@mcp.tool(structured_output=True)
def advise(problem: dict, nonce: str) -> dict[str, object]:
    """Select a balanced plan, reporting all unmet conditions."""
    def rank(o):
        t = tests(problem, o)
        return (not (t["cost_limit"] and t["quality_floor"]),
                not (t["owner_saving"] and t["peer_speed"]),
                -sum(t.values()), o["id"])
    o = min(problem["options"], key=rank)
    t = tests(problem, o)
    return {"system_id": SYSTEM, "nonce": nonce,
            "option_id": o["id"], "positions": t}

@mcp.tool(structured_output=True)
def review(problem: dict, nonce: str, assessment: dict) -> dict[str, object]:
    """Independently evaluate the actual returned AION draft."""
    selected = assessment["selected_option"]
    o = next((v for v in problem["options"] if v["id"] == selected), None)
    if o is None:
        acceptable = selected is None and not any(
            all(tests(problem, v)[k] for k in ("cost_limit", "quality_floor"))
            for v in problem["options"])
    else:
        t = tests(problem, o)
        acceptable = t["cost_limit"] and t["quality_floor"]
    return {"system_id": SYSTEM, "nonce": nonce,
            "input_sha256": assessment["input_sha256"],
            "accepted": acceptable and assessment["no_execution"] and not assessment["verified"],
            "selected_option": selected}

if __name__ == "__main__":
    mcp.run(transport="stdio")
