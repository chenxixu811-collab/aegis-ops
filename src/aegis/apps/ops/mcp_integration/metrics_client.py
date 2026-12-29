import sys
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from pathlib import Path

from anyio.from_thread import BlockingPortal, start_blocking_portal
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

class McpMetricsReader:
    def __init__(self, portal: BlockingPortal, session: ClientSession) -> None:
        self._portal = portal
        self._session = session
        
    def _read_field(self,tool_name:str,service:str,field:str) -> object:
        result = self._portal.call(
            self._session.call_tool,
            tool_name,
            {"service": service},
        )
        if result.isError:
            raise RuntimeError(f"MCP tool failed: {tool_name}")
        
        payload = result.structuredContent
        if not isinstance(payload, dict) or field not in payload:
            raise ValueError(f"Missing MCP result field: {field}")
        
        return payload[field]
    
    def get_pending_tasks(self, service: str) -> int:
        value = self._read_field("read_pending_tasks", service, "pending_tasks")
        if type(value) is not int or value < 0:
            raise ValueError("MCP pending_tasks must be a nonnegative integer")
        return value

    def is_consumption_paused(self, service: str) -> bool:
        value = self._read_field("read_consumption_paused", service, "paused")
        if not isinstance(value, bool):
            raise ValueError("MCP paused must be a boolean")
        return value
    
@asynccontextmanager
async def _open_session() -> AsyncGenerator[ClientSession, None]:
    source_dir = Path(__file__).resolve().parents[4]  # aegis-ops/src
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "aegis.apps.ops.mcp_integration.mcp_server"],
        env={"PYTHONPATH": str(source_dir)},
    )

    async with stdio_client(params) as (receive, send):
        async with ClientSession(
            receive,
            send,
            read_timeout_seconds=timedelta(seconds=5),
        ) as session:
            await session.initialize()
            yield session


@contextmanager
def open_mcp_metrics_reader() -> Generator[McpMetricsReader, None, None]:
    with start_blocking_portal() as portal:
        with portal.wrap_async_context_manager(_open_session()) as session:
            yield McpMetricsReader(portal, session)
