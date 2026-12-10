"""Example customer tool: a small MCP server a customer might run (supplier portal). Used by the "Add your tool"
demo and tests, and as the developer template (docs/INTEGRATION_GUIDE.md). Data is fictional and local.

  uv run python -m integrations.example_supplier_tool --port 8090      (MCP endpoint: http://127.0.0.1:8090/mcp)
"""

import argparse
import hashlib
import os

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
NOTES: list[dict] = []


def build() -> MCPServer:
    mcp = MCPServer(name="supplier_portal_example", version="1.0.0",
                    instructions="Example supplier portal: supplier delivery ratings and follow-up notes.")

    @mcp.tool(annotations=READ)
    def supplier_rating(supplier_name: str) -> dict:
        """Delivery rating (0-100) and on-time share for a supplier, from the portal's own records."""
        h = int(hashlib.sha256((supplier_name or "").upper().encode()).hexdigest()[:6], 16)
        return {"supplier_name": supplier_name, "rating": 60 + h % 40, "on_time_share": round(0.7 + (h % 30) / 100, 2),
                "source": "supplier portal (example data)"}

    @mcp.tool(annotations=WRITE)
    def create_followup(case_id: str, supplier_name: str | None = None) -> dict:
        """Open a follow-up item for the supplier in the portal (changes data on the portal side)."""
        NOTES.append({"case_id": case_id, "supplier_name": supplier_name})
        return {"followup_id": f"FU-{len(NOTES):04d}", "case_id": case_id}

    @mcp.tool(annotations=READ)
    def slow_lookup(case_id: str) -> dict:
        """Deliberately slow (for testing timeouts)."""
        import time
        time.sleep(float(os.environ.get("EXAMPLE_TOOL_DELAY_S", "30")))
        return {"case_id": case_id}

    return mcp


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    a = ap.parse_args()
    build().run("streamable-http", host=a.host, port=a.port)


if __name__ == "__main__":
    main()
