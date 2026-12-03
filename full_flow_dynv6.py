"""Full dynv6 flow: temp email -> signup -> confirm (reCAPTCHA v2 audio solver)
-> create zones under dynv6.net -> apex/wildcard MX -> import to short-domain pool.
"""
from __future__ import annotations

import contextlib
import html
import json
import os
import random
import re
import string
import subprocess
import sys
import time
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

CHROME = os.environ.get(
    "CHROME_EXECUTABLE", r"C:\Program Files\Google\Chrome\Application\chrome.exe"
)
BASE = "https://dynv6.com"
API = "https://dynv6.com/api/v2"
SUFFIX = os.environ.get("DYNV6_SUFFIX", "dynv6.net")
ZONES_PER = max(1, int(os.environ.get("DYNV6_ZONES", "3")))
MX = os.environ.get("DYNV6_MX", "mx.minecraft.fashion.")
MX_PRIORITY = int(os.environ.get("DYNV6_MX_PRIORITY", "10"))

MAIL = os.environ.get("DYNV6_MAIL_BASE", "https://mail.niceidc.cn/api/v1").rstrip("/")
MAIL_DOMAIN = os.environ.get("DYNV6_MAIL_DOMAIN", "minecraft.lc")
SHORT_BASE = os.environ.get(
    "DYNV6_SHORT_BASE", "https://mail.minecraft.fashion/api/v1"
).rstrip("/")
SHORT_KEY = os.environ.get(
    "DYNV6_SHORT_KEY", "tms_rRQ_SmsInHHRdEKzRrNUbTFqmnQcdbj5GyVqZxahgL8"
)
SHORT_DOMAINS = os.environ.get("DYNV6_SHORT_DOMAINS", SHORT_BASE + "/short/domains")

PROXY = os.environ.get("DYNV6_PROXY", "").strip()
HEADLESS = os.environ.get("DYNV6_HEADLESS", "1") == "1"
SOLVER = os.environ.get(
    "DYNV6_SOLVER",
    str(Path(__file__).resolve().parent / "recaptcha-v2-solver" / "solve.py"),
)
SITEKEY_FALLBACK = "6LcsA-EUAAAAABojdmWaFuD2zGGKLeScbZ5HA5bL"

FIRST = ["oliver", "sophia", "daniel", "chloe", "liam", "grace", "noah", "mia", "lucas", "ella"]
LAST = ["brown", "miller", "turner", "wood", "hall", "young", "king", "wright", "green", "baker"]


def emit(*args, **kwargs):
    print(*args, **kwargs, flush=True)


@contextlib.contextmanager
def _mail_lock():
    path = os.environ.get("DYNV6_MAIL_LOCK")
    if not path:
        yield
        return
    fh = open(path, "a+b")
    try:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.2)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                if os.name == "nt":
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
    finally:
        fh.close()


def mail_request(method: str, url: str, *, attempts: int = 5, timeout: float = 12.0, **kwargs):
    with _mail_lock():
        last = ""
        for i in range(attempts):
            try:
                r = requests.request(method, url, timeout=timeout, **kwargs)
            except Exception as e:
                last = f"{type(e).__name__}: {e}"
                emit(f"mail retry {i + 1}/{attempts}: {last}")
                if i < attempts - 1:
                    time.sleep(1.0 + i * 0.5)
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                last = f"{r.status_code} {r.text[:120]}"
                emit(f"mail retry {i + 1}/{attempts}: {last}")
                if i < attempts - 1:
                    time.sleep(1.0 + i * 0.5)
                continue
            return r
        raise RuntimeError(last)


def new_email(hint: str | None = None) -> dict:
    candidates: list[str] = []
    if hint:
        hint = hint.strip().lower()
        candidates.append(hint)
        for _ in range(12):
            candidates.append(f"{hint}{random.randint(10, 9999)}")
    for _ in range(24):
        candidates.append(
            f"{random.choice(FIRST)}.{random.choice(LAST)}{random.randint(100000, 9999999)}"
        )
    seen: set[str] = set()
    ordered = [x for x in candidates if not (x in seen or seen.add(x))]
    last = ""
    for name in ordered:
        r = mail_request(
            "POST", f"{MAIL}/addresses",
            json={"username": name, "domain": MAIL_DOMAIN},
        )
        if r.ok:
            data = r.json()
            emit("EMAIL:", data["email"])
            return data
        if r.status_code != 409:
            emit("email retry", name, r.status_code, r.text[:120])
        last = f"{r.status_code} {r.text[:120]}"
    raise RuntimeError("could not create temp email: " + last)


def wait_confirmation(token: str, addr: str, timeout: float = 180) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = mail_request("GET", f"{MAIL}/{token}/emails")
        if not r.ok:
            raise RuntimeError(f"mail API error {r.status_code}")
        for e in r.json().get("emails", []):
            if e.get("to_address") == addr and "confirmation" in e.get("subject", "").lower():
                d = mail_request("GET", f"{MAIL}/{token}/emails/{e['id']}").json()
                emit("MAIL:", d.get("subject"))
                return d
        time.sleep(3)
    raise RuntimeError("confirmation email timeout")


def rand_prefix() -> str:
    return random.choice(string.ascii_lowercase) + "".join(
        random.choices(string.ascii_lowercase + string.digits, k=7)
    )


def solve_v2(sitekey: str, url: str) -> str:
    cmd = [
        sys.executable, "-u", SOLVER, "--mode", "audio", "--headless",
        "--sitekey", sitekey, "--url", url, "--proxy", PROXY, "--json",
    ]
    emit("solver:", " ".join(cmd[:6]), "...")
    r = subprocess.run(
        cmd, cwd=str(Path(SOLVER).resolve().parent),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=320,
    )
    token = None
    for line in r.stdout.splitlines():
        try:
            d = json.loads(line)
            if d.get("token"):
                token = d["token"]
                break
        except Exception:
            pass
    if not token:
        tail = (r.stdout or "")[-800:] + " | " + (r.stderr or "")[-800:]
        raise RuntimeError(f"v2 solver failed rc={r.returncode}: {tail}")
    emit("solver token:", len(token))
    return token


def goto(page, url: str, timeout: int = 60000):
    page.goto(url, wait_until="networkidle", timeout=timeout)


def signup(page, addr: str, password: str):
    goto(page, BASE + "/users/sign_up")
    page.wait_for_timeout(1200)
    page.fill("#user_email", addr)
    page.fill("#user_password", password)
    page.fill("#user_password_confirmation", password)
    page.click('input[type="submit"]')
    page.wait_for_timeout(4000)
    body = page.inner_text("body")
    if "signed up successfully" not in body and "/zones/new" not in page.url:
        raise RuntimeError("signup failed: " + body[:500])
    emit("SIGNED UP:", addr)


def confirm_account(page, link: str):
    goto(page, link)
    page.wait_for_timeout(2000)
    body = page.inner_text("body")
    if "successfully confirmed" in body:
        return
    if "Activate your account" not in body and "not a robot" not in body:
        raise RuntimeError("confirmation page unexpected: " + body[:500])
    page.wait_for_selector("iframe[title='reCAPTCHA']", timeout=30000)
    src = page.locator("iframe[title='reCAPTCHA']").first.get_attribute("src") or ""
    m = re.search(r"[?&]k=([^&]+)", src)
    sitekey = html.unescape(m.group(1)) if m else SITEKEY_FALLBACK
    token = solve_v2(sitekey, page.url)
    page.evaluate(
        """(t) => { const el = document.querySelector('textarea[name="g-recaptcha-response"]');
                    if (el) { el.value = t; el.innerHTML = t; } }""",
        token,
    )
    form = page.locator('form[action^="/users/confirmation/"]')
    if not form.count():
        raise RuntimeError("confirmation form not found")
    try:
        with page.expect_navigation(wait_until="networkidle", timeout=60000):
            form.evaluate("f => f.submit()")
    except Exception:
        pass
    page.wait_for_timeout(2500)
    body = page.inner_text("body")
    if "successfully confirmed" not in body:
        raise RuntimeError("confirmation failed: " + body[:500])
    emit("CONFIRMED:", "ok")


def get_api_token(page) -> str:
    goto(page, BASE + "/keys/")
    page.wait_for_timeout(2000)
    for t in page.locator("textarea").all():
        try:
            v = t.input_value().strip()
        except Exception:
            continue
        if re.fullmatch(r"[A-Za-z0-9_-]{24,}", v):
            emit("API TOKEN:", v[:8] + "...")
            return v
    raise RuntimeError("dynv6 API token not found on /keys/")


def make_api(token: str) -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    if PROXY:
        s.proxies = {"http": PROXY, "https": PROXY}
    s.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    })
    return s


def create_zone(api: requests.Session) -> dict:
    last = ""
    for _ in range(8):
        name = f"{rand_prefix()}.{SUFFIX}"
        r = api.post(API + "/zones", json={"name": name}, timeout=30)
        if r.status_code in (200, 201):
            data = r.json()
            emit("ZONE:", data["name"], "id=", data["id"])
            return data
        last = f"{r.status_code} {r.text[:200]}"
        if r.status_code == 422:
            continue
        raise RuntimeError("zone create failed: " + last)
    raise RuntimeError("zone create exhausted: " + last)


def add_mx(api: requests.Session, zone: dict):
    zid = zone["id"]
    for name in ("", "*"):
        r = api.post(
            f"{API}/zones/{zid}/records",
            json={"type": "MX", "name": name, "data": MX, "priority": MX_PRIORITY},
            timeout=30,
        )
        if r.status_code not in (200, 201):
            raise RuntimeError(f"MX add failed name={name!r}: {r.status_code} {r.text[:200]}")
    r = api.get(f"{API}/zones/{zid}/records", timeout=30)
    r.raise_for_status()
    mx = [x for x in r.json() if x.get("type") == "MX" and x.get("data") == MX]
    if len(mx) < 2:
        raise RuntimeError(f"MX verify failed: {r.text[:300]}")
    emit("MX:", zone["name"], "@ + * ->", MX, MX_PRIORITY)


def wait_mx(domain: str, timeout: float = 60) -> bool:
    """Wait until public DNS returns the MX target before importing the domain."""
    target = MX.rstrip(".").lower()
    deadline = time.time() + timeout
    sess = requests.Session()
    sess.trust_env = False
    if PROXY:
        sess.proxies = {"http": PROXY, "https": PROXY}
    while time.time() < deadline:
        for url in ("https://cloudflare-dns.com/dns-query",
                    "https://dns.google/resolve"):
            try:
                r = sess.get(url, params={"name": domain, "type": "MX"},
                             headers={"Accept": "application/dns-json"}, timeout=8)
                if not r.ok:
                    continue
                for ans in r.json().get("Answer", []):
                    if ans.get("type") == 15 and target in (ans.get("data") or "").lower():
                        emit("MX DNS:", domain, "ready")
                        return True
            except Exception:
                pass
        time.sleep(3)
    emit("MX DNS:", domain, "timeout")
    return False


def import_short(domain: str) -> tuple[bool, str]:
    r = mail_request(
        "POST", SHORT_DOMAINS,
        headers={"X-API-Key": SHORT_KEY, "Content-Type": "application/json"},
        json={"domains": [domain]},
    )
    try:
        data = r.json()
    except Exception:
        data = r.text
    ok = (
        r.ok and isinstance(data, dict)
        and int(data.get("added", 0)) + int(data.get("duplicates", 0)) > 0
        and not data.get("invalid") and not data.get("limited")
    )
    detail = json.dumps(data, ensure_ascii=False) if isinstance(data, dict) else str(data)
    emit("IMPORT", domain, r.status_code, detail)
    return ok, detail


def main() -> int:
    hint = os.environ.get("DYNV6_NAME_HINT")
    mail = new_email(hint)
    addr, mtok = mail["email"], mail["token"]
    password = "Dv6!" + "".join(random.choices(string.ascii_letters + string.digits, k=14))
    emit("PASSWORD:", password)

    proxy = {"server": PROXY} if PROXY else None
    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=CHROME, headless=HEADLESS, proxy=proxy,
            ignore_default_args=["--enable-automation", "--enable-unsafe-swiftshader"],
            args=["--disable-blink-features=AutomationControlled", "--no-first-run",
                  "--no-default-browser-check"],
        )
        page = browser.new_page()
        page.set_default_timeout(60000)
        signup(page, addr, password)
        email = wait_confirmation(mtok, addr)
        text = email.get("body_html") or email.get("body_plain") or ""
        m = re.search(r'href="([^"]*confirmation[^"]*)"', text, re.I)
        link = html.unescape(m.group(1)) if m else None
        if not link:
            m = re.search(r"https?://[^\s\"<>]*confirmation[^\s\"<>]*", text, re.I)
            link = html.unescape(m.group(0)) if m else None
        if not link:
            raise RuntimeError("confirmation link not found")
        emit("CONFIRM LINK:", link[:120])
        confirm_account(page, link)
        api_token = get_api_token(page)
        browser.close()

    api = make_api(api_token)
    zones = []
    imports = []
    for _ in range(ZONES_PER):
        z = create_zone(api)
        add_mx(api, z)
        wait_mx(z["name"])
        zones.append(z["name"])
        ok, detail = import_short(z["name"])
        if not ok:
            imports.append({"domain": z["name"], "detail": detail})
    emit("DOMAINS:", json.dumps(zones, ensure_ascii=False))
    emit("IMPORT_FAILURES:", json.dumps(imports, ensure_ascii=False))
    emit("API_TOKEN:", api_token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
