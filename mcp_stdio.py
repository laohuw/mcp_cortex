from mcp.server.fastmcp import FastMCP
import os
import json

mcp = FastMCP("prometheus-rule-mcp")


RULE_DIR = "./rules"

os.makedirs(RULE_DIR, exist_ok=True)


# -------------------------
# Tools
# -------------------------

@mcp.tool()
def list_rules():
    """List all rule files"""
    return os.listdir(RULE_DIR)


@mcp.tool()
def read_rule(file_name: str):
    """Read a rule file"""
    path = os.path.join(RULE_DIR, file_name)

    if not os.path.exists(path):
        return {"error": "file not found"}

    with open(path, "r") as f:
        return {"file": file_name, "content": f.read()}


@mcp.tool()
def write_rule(file_name: str, content: str):
    """Create or update a rule file"""
    path = os.path.join(RULE_DIR, file_name)

    with open(path, "w") as f:
        f.write(content)

    return {"status": "saved", "file": file_name}


@mcp.tool()
def delete_rule(file_name: str):
    """Delete a rule file"""
    path = os.path.join(RULE_DIR, file_name)

    if not os.path.exists(path):
        return {"error": "file not found"}

    os.remove(path)
    return {"status": "deleted", "file": file_name}


@mcp.tool()
def validate_yaml_basic(content: str):
    """Basic YAML validation (no Prometheus schema validation yet)"""
    try:
        import yaml
        yaml.safe_load(content)
        return {"valid": True}
    except Exception as e:
        return {"valid": False, "error": str(e)}


# -------------------------
# Run MCP over STDIO
# -------------------------

if __name__ == "__main__":
    mcp.run()