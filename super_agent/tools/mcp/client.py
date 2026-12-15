"""A fresh SDK session per call. Never expose host settings in model arguments."""
import asyncio
import os
import tempfile


async def _invoke(server, name, arguments, env):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    with tempfile.TemporaryDirectory(prefix="sa-mcp-") as cwd, open(os.devnull, "w") as sink:
        params = StdioServerParameters(command=server["command"], args=server.get("args", []), env=env, cwd=cwd)
        async with stdio_client(params, errlog=sink) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                return await session.call_tool(name, arguments)


def call_tool(server, name, arguments, timeout):
    env = {key: os.environ[key] for key in server.get("env_names", []) if key in os.environ}
    result = asyncio.run(asyncio.wait_for(_invoke(server, name, arguments, env), timeout))
    if result.isError:
        raise RuntimeError("Remote tool failed")
    text = "\n".join(part.text for part in result.content if part.type == "text")
    if not text:
        raise ValueError("No text result")
    for value in env.values():
        if value:
            text = text.replace(value, "[redacted]")
    return text
