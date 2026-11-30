# Saves ONLY David Lloyd app traffic to dl_capture.txt, with passwords,
# tokens, cookies and emails replaced by XXX. Run:  mitmdump -s dl_capture.py
import json, re
from mitmproxy import http

OUT = "dl_capture.txt"
HOST = "davidlloyd.co.uk"
SECRET_HEADERS = {"authorization", "cookie", "set-cookie", "x-api-key", "proxy-authorization"}
SECRET_WORDS = ("password", "token", "secret", "email", "username", "cookie", "auth", "pin")
JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
MAX = 4000


def scrub(v):
    if isinstance(v, dict):
        return {k: "XXX" if any(w in k.lower() for w in SECRET_WORDS) else scrub(x) for k, x in v.items()}
    if isinstance(v, list):
        return [scrub(x) for x in v]
    if isinstance(v, str):
        return EMAIL.sub("XXX@XXX", JWT.sub("XXX", v))
    return v


def body(msg):
    text = msg.get_text(strict=False) or ""
    try:
        text = json.dumps(scrub(json.loads(text)), indent=1)
    except ValueError:
        text = EMAIL.sub("XXX@XXX", JWT.sub("XXX", text))
        text = re.sub(r"(?i)(password|token|secret|email|username)=[^&\s]*", r"\1=XXX", text)
    return text if len(text) <= MAX else text[:MAX] + "\n...(cut)..."


def headers(h):
    return "\n".join(f"  {k}: {'XXX' if k.lower() in SECRET_HEADERS or 'token' in k.lower() else scrub(v)}"
                     for k, v in h.items())


def response(flow: http.HTTPFlow):
    if HOST not in flow.request.pretty_host:
        return
    req, res = flow.request, flow.response
    url = re.sub(r"(?i)(password|token|secret|email|username)=[^&]*", r"\1=XXX", req.pretty_url)
    with open(OUT, "a", encoding="utf-8") as f:
        f.write(f"\n===== {req.method} {scrub(url)}\n--- request headers\n{headers(req.headers)}\n")
        if req.content:
            f.write(f"--- request body\n{body(req)}\n")
        f.write(f"--- response {res.status_code}\n{body(res)}\n")
    print(f">>> saved: {req.method} {scrub(url)[:100]}")
