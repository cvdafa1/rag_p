"""MCP 端点：把检索/文档列表/文档详情/健康检测暴露为 MCP 工具。

传输：Streamable HTTP，挂载路径 /mcp（stateless）。
工具不调用本服务 REST API，而是复用共享函数（见 app.api.query / app.api.documents）。
"""

from mcp.server.mcpserver import MCPServer

from app.api.query import retrieve_knowledge
from app.api.documents import (
    DocumentLookupError,
    list_documents_data,
    get_document_data,
)
from app.core.db import AsyncSessionLocal

mcp = MCPServer("enterprise-rag")


@mcp.tool()
async def retrieve(
    question: str,
    top_k: int = 5,
    distance_threshold: float = 0.55,
) -> dict:
    """在企业知识库中检索与问题相关的文档片段（不生成回答）。

    question: 检索问题，1~500 字
    top_k: 返回条数，1~20
    distance_threshold: 距离阈值，越小越严格
    """
    return await retrieve_knowledge(question, top_k, distance_threshold)


@mcp.tool()
async def list_documents(
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
) -> dict:
    """分页列出文档，可按状态过滤（processing / active / failed）。"""
    async with AsyncSessionLocal() as db:
        return await list_documents_data(db, page, page_size, status)


@mcp.tool()
async def get_document(doc_id: str) -> dict:
    """按 doc_id（UUID）查询单个文档的详情。"""
    async with AsyncSessionLocal() as db:
        try:
            return await get_document_data(db, doc_id)
        except DocumentLookupError as e:
            raise ValueError(str(e))


@mcp.tool()
async def health() -> dict:
    """服务健康检测，返回 {"status": "ok"}。"""
    return {"status": "ok"}


mcp_app = mcp.streamable_http_app(stateless_http=True, streamable_http_path="/")
