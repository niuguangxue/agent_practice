"""F7 服务启动入口。

在 agent_practice/ 根目录运行：

    .venv/bin/python agent_flow/f7_service/run_server.py
    # 手机局域网访问：
    HOST=0.0.0.0 PORT=8780 .venv/bin/python agent_flow/f7_service/run_server.py

环境变量：
- HOST（默认 127.0.0.1；局域网/手机访问设 0.0.0.0）
- PORT（默认 8780，避开 M7 的 8770）
- F7_DB（默认 agent_flow/data/f7_jobs.db）
- FINANCE_DATA_DIR（透传给 M2 只读数据目录，默认走 M6 数据集）
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import uvicorn  # noqa: E402

from app import DEFAULT_DB, create_app  # noqa: E402


def main() -> None:
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8780"))
    db_path = os.environ.get("F7_DB", str(DEFAULT_DB))
    data_dir = os.environ.get("FINANCE_DATA_DIR") or None

    app = create_app(db_path, data_dir=data_dir)
    print(f"F7 研究任务服务：http://{host}:{port} （数据库 {db_path}）")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
