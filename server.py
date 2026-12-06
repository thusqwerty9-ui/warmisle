"""部署入口：在 web.py 外面套两层路由，不动原文件一行。

为什么要这一层：
    web.py 里的 `main()` 用的是模块级 `Handler`，所以只要把 `web.Handler`
    换成一个多继承的子类，新路由就走新逻辑，其余所有路由
    （/、/api/turn、/api/status、/api/reset、/api/daily、/api/seed、静态文件）
    仍然走 web.py 原来的代码 —— 端口解析、会话 cookie、内核调用都没变。

MRO 顺序：auth → family → web
    auth    /api/auth/*、/api/history、/api/stats
    family  /api/family/*（家属端与产妇端的邀请/分享，见 family.py）
    web     其余

v1.47：协作改字（collab.py、/api/copy/*、copy-edit.html）已整体移除。
    它把一个「点着改全站文案」的编辑器连同四个无鉴权接口一起挂在公网根目录下，
    任何人都能打开、能写、能清空协作记录。文案定稿后这功能不再需要，
    与其上锁不如删掉 —— 攻击面归零，代码也少了一千多行。
    历史实现与文案资产在 .backup/v147_remove_collab_* 里，需要时可取回。

为什么 family 并进来、不再单开 8620：
    家属端要和产妇端共用一套登录（wy_auth cookie）。单独起进程的话，家属得在
    另一个域名下再登录一次，还要处理跨域 cookie —— 换来的隔离收益抵不上这堆麻烦。
    并进来之后，身份一律从 cookie 取，前端不用也不许传 mother_id / family_id。

启动：
    PORT=8080 python server.py        # 平台会自动注入 PORT
    python server.py --port 8616      # 本机
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import auth  # noqa: E402
import family  # noqa: E402
import gate  # noqa: E402
import quota  # noqa: E402
import web  # noqa: E402


class Handler(auth.AuthMixin, family.FamilyMixin,
              gate.GateMixin, web.Handler):
    """账号/历史 → 家属端 → 说话闸口 → 其余交回 web.Handler。"""


web.Handler = Handler  # main() 里引用的就是这个模块级名字


def _boot() -> None:
    """启动时做两件必做的事：补账号字段、起清理线程。

    迁移必须在起线程之前：线程一上来就会按 expires_at 判断该不该删，
    字段还没补的话，老账号会被当成「没有到期时间」而永远不清理。
    """
    auth.ensure_account_fields()
    quota.start_sweeper()
    # 字数上限在两个文件里各写了一份（gate 看信封、web 数正文），
    # 启动时对一下，免得改了这边忘了那边，表现成「有时拦有时不拦」。
    if int(getattr(gate, "TURN_MAX_CHARS", 0)) != int(getattr(web, "MAX_TURN_CHARS", 0)):
        print(f"[server] 字数上限不一致：gate={getattr(gate, 'TURN_MAX_CHARS', None)} "
              f"web={getattr(web, 'MAX_TURN_CHARS', None)}", file=sys.stderr)


_boot()


if __name__ == "__main__":
    raise SystemExit(web.main())
