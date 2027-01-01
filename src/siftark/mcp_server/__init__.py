"""MCP stdio server（任务卡 P1-T9）：把 ClipService 暴露为 §6 五工具。

只暴露五个工具（capture_url / get_capture_status / approve_deep_read /
search_library / read_source_span），契约逐字按执行计划 §6 表；明确不暴露
删除文件、改政策、管理证书/凭据、部署外部服务、批量导出。

D7 纪律：默认只返回状态 / 资源 ID / 指定 span；search 片段 ≤200 字符；
read 单 span；status 错误类别脱敏。壳层零业务逻辑（只调 ClipService）。
"""

from siftark.mcp_server.server import build_server, main

__all__ = ["build_server", "main"]
