from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP
from fastapi.middleware.cors import CORSMiddleware
import mcp
app = FastAPI()
mcp = FastMCP("Your MCP Server")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Or specific origins
    allow_methods=["*"],
    allow_headers=["*"],
)
# Your tools, resources, etc.
@mcp.tool()
def hello(name: str) -> str:
    return f"Hello {name}!"

# Mount the MCP apps
# app.mount("/mcp", mcp.streamable_http_app())
# app.mount("/mcp/sse", mcp.sse_app())

if __name__ == "__main__":
    # import uvicorn
    # uvicorn.run(app, host="0.0.0.0", port=8000)
    mcp.run(transport="sse")