"""发布平台入口。

平台按默认约定执行 `python main.py`，且不会透传端口参数；而 server/web 的端口
按 `--port` > `$PORT` > 8616 三级回退。两边对不上就会出现「服务活着、网关探 3000
却 404」。这里在进入 server 前把端口兜住：

- 已有 `--port` 参数或 `PORT` 环境变量 → 原样尊重；
- 都没有 → 用 3000（与发布平台默认探测端口一致），并把 PORT 写回环境，
  让 web.py 走同一条读取路径。

优先级只在「完全没给」时才补默认值，不影响本地 `python main.py --port 8616`。
"""

import os
import runpy
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

DEFAULT_PLATFORM_PORT = "3000"

_has_port_arg = any(
    a == "--port" or a.startswith("--port=") for a in sys.argv[1:]
)
if not _has_port_arg and not os.environ.get("PORT"):
    os.environ["PORT"] = DEFAULT_PLATFORM_PORT

runpy.run_path(str(HERE / "server.py"), run_name="__main__")
