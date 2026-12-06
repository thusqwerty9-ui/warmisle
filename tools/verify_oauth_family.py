"""知乎账号能不能当家属用：绑定 + 产妇端看到的显示名。

为什么要单独测：
    家属端「已绑定的家人」那一栏原来写死读 phoneMasked，没有手机号就显示
    「（已注销）」。知乎账号天生没有手机号，这条路径必须走一遍。

用法：BASE=http://127.0.0.1:3100 python3 tools/verify_oauth_family.py
"""

from __future__ import annotations

import os
import sys
from urllib.parse import parse_qs, urlparse

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import auth  # noqa: E402

BASE = os.environ.get("BASE") or "http://127.0.0.1:3100"
MOTHER_PHONE = "13700137000"

OK, BAD = [], []


def check(name, cond, detail=""):
    (OK if cond else BAD).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   [{detail}]" if detail else ""))


def zhihu_session() -> requests.Session:
    s = requests.Session()
    r = s.get(f"{BASE}/api/auth/zhihu/start", allow_redirects=False)
    r2 = s.get(r.headers["Location"], allow_redirects=False)
    s.get(r2.headers["Location"], allow_redirects=False)
    return s


def main() -> int:
    d = auth.load_users()
    uid = d["phones"].get(MOTHER_PHONE)
    check("产妇测试号存在", bool(uid), str(uid))
    if not uid:
        return 1

    mom = requests.Session()
    mom.cookies.set("wy_auth", auth.sign_token(uid))

    # 清掉这个号以前的测试绑定，保证从干净状态开始
    inv = mom.get(f"{BASE}/api/family/invites").json()
    for b in inv.get("bonds", []):
        mom.post(f"{BASE}/api/family/unbind", json={"bondId": b["id"]})

    r = mom.post(f"{BASE}/api/family/invite", json={"role": "husband"}).json()
    code = r.get("code")
    check("产妇生成邀请码", bool(code), str(code))

    fam = zhihu_session()
    me = fam.get(f"{BASE}/api/auth/me").json()
    check("家属是知乎账号", (me.get("user") or {}).get("provider") == "zhihu",
          str((me.get("user") or {}).get("display_name")))

    b = fam.post(f"{BASE}/api/family/bind", json={"code": code}).json()
    check("知乎账号能绑定", b.get("bound") is True, str(b))

    st = fam.get(f"{BASE}/api/family/status").json()
    check("家属端看到的是妻子的手机掩码", st.get("motherMasked") == "137****7000", str(st.get("motherMasked")))
    check("家属端称谓=妻子", st.get("roleLabel") == "妻子", str(st.get("roleLabel")))

    lst = mom.get(f"{BASE}/api/family/invites").json()
    bond = (lst.get("bonds") or [{}])[0]
    check("产妇端不再显示「已注销」", bond.get("who") != "（已注销）", str(bond.get("who")))
    check("产妇端显示知乎昵称", bond.get("who") == "测试知乎用户", str(bond.get("who")))
    check("phoneMasked 为空而不是假号码", bond.get("phoneMasked") == "", str(bond.get("phoneMasked")))

    # 收尾：解绑，别把测试关系留在库里
    mom.post(f"{BASE}/api/family/unbind", json={"bondId": bond.get("id")})
    left = fam.get(f"{BASE}/api/family/status").json()
    check("解绑后回到未绑定", left.get("bound") is False, str(left))

    print(f"\n{len(OK)} passed / {len(BAD)} failed")
    return 0 if not BAD else 1


if __name__ == "__main__":
    raise SystemExit(main())
