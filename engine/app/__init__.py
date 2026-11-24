"""问答与本地页面：同一套引擎的对话卡片、页面接口、命令行入口（不调用大模型）。

三个命令的入口都在本包：`./ask`（`python -m engine.app`）、`./web`（`python -m engine.app.server`）、
`./update`（`python -m engine.app.update_cli`）。
"""

from engine.app.service import AskService
from engine.app.web import WebApp

__all__ = ["AskService", "WebApp"]
