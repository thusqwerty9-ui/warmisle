#!/usr/bin/env python3
"""核对知乎 OAuth 的回调地址。

知乎对 redirect_uri 是逐字比对（RFC 6749 exact match）：协议、域名、端口、
路径、末尾斜杠，差一个字符就在授权页直接甩一句 Invalid Redirect URI。
那一刻浏览器停在知乎，请求根本回不到我们这里，服务端日志里一点痕迹都没有
——所以最容易出现「以为部署好了、其实谁都登不进去」。

这个脚本把三处该一致的值摆到一张表上：

    1. nuanyu/.env 里配的              （我们打算用哪个）
    2. 线上 /api/auth/zhihu/status 回的 （服务进程实际发出哪个）
    3. 浏览器会真正打开的那条授权 URL

前两个不一致 = 服务进程没读到新配置（改完 .env 忘了重启，或平台覆盖了环境变量）。
两个都一致但浏览器仍报错 = 知乎后台登记的不是这个值，去应用详情里改。

用法：
    python tools/zhihu_check.py
    python tools/zhihu_check.py --base https://xxx.host --sharecode ABC123
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / "nuanyu" / ".env"
AUTHORIZE = "https://openapi.zhihu.com/authorize"


def read_env() -> dict:
    out: dict = {}
    if not ENV_FILE.exists():
        return out
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def fetch_status(base: str, sharecode: str) -> dict:
    url = base.rstrip("/") + "/api/auth/zhihu/status"
    if sharecode:
        url += "?sharecode=" + urllib.parse.quote(sharecode)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def probe_token(app_id: str, app_key: str, redirect_uri: str) -> None:
    """用一个假 code 打 token 端点，判断 app_id / app_key 本身是否有效。

    为什么需要这一步：知乎**不在 token 端点校验 redirect_uri**（实测四种
    回调地址收到的错误完全一样），只在已登录的授权页比对登记值。所以
    「登录失败」有两种完全不同的原因，修法也完全不同：

        app 凭据无效  → 换 app_id / app_key
        回调没登记    → 去知乎后台加一条 redirect_uri

    这一枪能区分前半段：拿到的是「授权码无效」这类错误，说明知乎认得这个
    app；拿到的是「应用未授权 / client 无效」这类，说明凭据本身有问题。
    """
    if not app_id or not app_key:
        print("\n探针跳过：.env 里缺 app_id 或 app_key")
        return
    body = urllib.parse.urlencode({
        "app_id": app_id,
        "app_key": app_key,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
        "code": "probe_code_never_issued",
    }).encode()
    req = urllib.request.Request(
        "https://openapi.zhihu.com/access_token", data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    print("\ntoken 端点探针（假 code）")
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001
        print(f"  × 请求失败：{exc}")
        return
    code = str(d.get("code"))
    msg = str(d.get("data") or d.get("message") or "")[:120]
    print(f"  code={code}  {msg}")
    if code in ("20001", "20000") or "not exists" in msg.lower():
        print("  → 知乎认得这个 app（错的是假 code）。凭据没问题，")
        print("    剩下只可能是授权页那一步的回调登记。")
    else:
        print("  → 这个错误不是「code 无效」。先怀疑 app_id / app_key 本身，")
        print("    或该应用已被停用 / 未通过审核。")


def main() -> int:
    env = read_env()
    local_redirect = env.get("ZHIHU_OAUTH_REDIRECT_URI", "")
    app_id = env.get("ZHIHU_OAUTH_APP_ID", "")

    if not local_redirect:
        print("× nuanyu/.env 里没有 ZHIHU_OAUTH_REDIRECT_URI")
        return 2

    parsed = urllib.parse.urlsplit(local_redirect)
    default_base = f"{parsed.scheme}://{parsed.netloc}"

    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=default_base, help=f"站点根地址，默认 {default_base}")
    ap.add_argument("--sharecode", default="", help="分享码；线上网关不带它会返回「链接不完整」")
    ap.add_argument("--probe", action="store_true",
                    help="额外用假 code 打一次 token 端点，验证 app_id / app_key 有效")
    args = ap.parse_args()

    print("本地 .env")
    print(f"  app_id       {app_id or '(空)'}")
    print(f"  redirect_uri {local_redirect}")
    tail = local_redirect.endswith("/")
    print(f"  末尾斜杠     {'有' if tail else '无'}  <- 知乎会区分这个")

    remote = ""
    print(f"\n线上 {args.base}")
    try:
        st = fetch_status(args.base, args.sharecode)
        remote = str(st.get("redirectUri") or "")
        print(f"  configured   {st.get('configured')}")
        print(f"  redirect_uri {remote or '(空)'}")
        if st.get("hint"):
            print(f"  提示         {st['hint']}")
    except Exception as exc:  # noqa: BLE001
        print(f"  × 取不到：{exc}")
        print("   （线上网关可能需要 --sharecode；也可以直接跳过这一项）")

    print("\n判定")
    if remote and remote != local_redirect:
        print("  × 不一致。服务进程读到的不是 .env 里的值：")
        print("    a) 改完 .env 没重启服务    b) 平台注入了同名环境变量覆盖了它")
        print(f"    线上实际是 {remote}")
        return 1
    if remote:
        print("  ✓ 本地与线上一致，我们这边发出去的值没问题")

    if args.probe:
        probe_token(app_id, env.get("ZHIHU_OAUTH_APP_KEY", ""), local_redirect)

    print("\n下一步：把下面这条在浏览器里打开")
    q = urllib.parse.urlencode({
        "redirect_uri": local_redirect,
        "app_id": app_id,
        "response_type": "code",
    })
    print(f"  {AUTHORIZE}?{q}&state=check")
    print("\n  能看到「授权」页 = 知乎认这个回调地址，登录可用。")
    print("  顶部红条 Invalid Redirect URI = 知乎开放平台没登记这一条，去应用详情")
    print("  的「回调地址」把它加成与上面完全相同的值（含 https、不含尾斜杠）。")
    print("\n  注意：未登录知乎时这个地址会先 302 到登录页，属正常，登录后才校验回调。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
