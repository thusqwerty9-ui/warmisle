"""v1.32 称谓视角验收：五种角色，两端看到的称谓必须是各自视角。

产妇端看家属 → ROLES              丈夫 / 婆婆 / 自己的父母 / 其他长辈 / 朋友
家属端看产妇 → COUNTERPART+MOTHER  妻子 / 儿媳 / 女儿 / 晚辈 / 她

不走 /api/auth/send-code（有 10 分钟 IP 限流，属真实防护），
直接用 auth.find_or_create + sign_token 造会话，测完即删。
"""
from __future__ import annotations

import http.cookiejar
import json
import sys
import urllib.error
import urllib.request

sys.path.insert(0, "/workspace/warmisle-fixed")
import auth  # noqa: E402

BASE = "http://127.0.0.1:3000"
CASES = [
    ("husband", "丈夫", "妻子", "她"),
    ("mother_in_law", "婆婆", "儿媳", "儿媳"),
    ("parent", "自己的父母", "女儿", "女儿"),
    ("elder", "其他长辈", "晚辈", "晚辈"),
    ("friend", "朋友", "朋友", "她"),
]


class Session:
    def __init__(self, uid: str):
        self.cj = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cj))
        self.uid = uid
        tok = auth.sign_token(uid)
        self.op.addheaders = [("Cookie", f"{auth.COOKIE}={tok}")]

    def _call(self, path, data=None):
        req = urllib.request.Request(
            BASE + path, data=data,
            headers={"Content-Type": "application/json"} if data else {})
        if data:
            req.method = "POST"
        try:
            return json.loads(self.op.open(req).read())
        except urllib.error.HTTPError as e:
            return json.loads(e.read())

    def get(self, path):
        return self._call(path)

    def post(self, path, body):
        return self._call(path, json.dumps(body).encode())


def main() -> int:
    bad = 0
    made = []
    for i, (role, want_m, want_f, want_her) in enumerate(CASES):
        m, _ = auth.find_or_create(f"1391000{i:04d}")
        f, _ = auth.find_or_create(f"1392000{i:04d}")
        made += [m["uid"], f["uid"]]
        ms, fs = Session(m["uid"]), Session(f["uid"])

        inv = ms.post("/api/family/invite", {"role": role})
        code = inv.get("code")
        fs.post("/api/family/bind", {"code": code})

        ov = ms.get("/api/family/overview")
        m_label = ((ov.get("bonds") or [{}])[0]).get("roleLabel")

        st = fs.get("/api/family/status")
        f_label, her = st.get("roleLabel"), st.get("motherLabel")

        home = fs.get("/api/family/home")
        h_label, h_her = home.get("roleLabel"), home.get("motherLabel")

        ck = (inv.get("roleLabel") == want_m and m_label == want_m
              and f_label == want_f and her == want_her
              and h_label == want_f and h_her == want_her)
        if not ck:
            bad += 1
        print(f"{'OK ' if ck else 'BAD'} {role:14s} "
              f"邀请={inv.get('roleLabel')} 产妇看={m_label} | "
              f"status={f_label}/{her} home={h_label}/{h_her}  "
              f"期望 {want_m} | {want_f}/{want_her}")

    for uid in made:
        auth.delete_user(uid)

    print("=" * 66)
    print("全部通过" if not bad else f"{bad} 项不符")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
