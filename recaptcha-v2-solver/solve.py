"""
reCAPTCHA v2 solver - 统一入口 (GA)

    python solve.py                      # auto: 音频优先, 被封禁/失败时回落图像
    python solve.py --mode audio
    python solve.py --mode image
    python solve.py --sitekey KEY --url https://target/page --json

环境变量:
    V2_PROXY           代理 (默认 http://127.0.0.1:7890, 传 --proxy "" 关闭)
    V2_WHISPER_MODEL   faster-whisper 模型 (默认 base.en)
    V2_YOLO_WEIGHTS    YOLO 权重 (默认 yolo26x.pt)
"""

import sys
import json
import time
import argparse

from v2_solver import PROXY

DEMO_SITEKEY = "6Le-wvkSAAAAAPBMRTvw0Q4Muexq9bi0DJwx_mJ-"
DEMO_URL = "https://www.google.com/recaptcha/api2/demo"


def solve_audio(sitekey, url, headless, proxy, timeout):
    from audio_solver import AudioSolver
    with AudioSolver(headless=headless, proxy=proxy) as s:
        return s.solve(sitekey, url, timeout)


def solve_image(sitekey, url, headless, proxy, timeout):
    from v2_solver import RecaptchaSolver
    with RecaptchaSolver(headless=headless, proxy=proxy) as s:
        return s.solve(sitekey, url, timeout)


def solve(sitekey, url, mode="auto", headless=False, proxy=PROXY, timeout=200):
    """返回 dict: {success, mode, token, elapsed, error}"""
    t0 = time.time()
    order = {"auto": ["audio", "image"], "audio": ["audio"], "image": ["image"]}[mode]
    errors = []
    for m in order:
        try:
            fn = solve_audio if m == "audio" else solve_image
            token = fn(sitekey, url, headless, proxy, timeout)
            return {"success": True, "mode": m, "token": token,
                    "elapsed": round(time.time() - t0, 1), "error": None}
        except Exception as e:
            msg = f"{m}: {type(e).__name__}: {e}"
            errors.append(msg)
            print(f"⚠️ {msg}", file=sys.stderr)
            if "rate limited" in str(e).lower():
                print("   ↪ 音频被封禁, 回落图像模式", file=sys.stderr)
    return {"success": False, "mode": None, "token": None,
            "elapsed": round(time.time() - t0, 1), "error": " | ".join(errors)}


def main():
    ap = argparse.ArgumentParser(description="reCAPTCHA v2 solver (audio / image / auto)")
    ap.add_argument("--mode", choices=["auto", "audio", "image"], default="auto")
    ap.add_argument("--sitekey", default=DEMO_SITEKEY)
    ap.add_argument("--url", default=DEMO_URL)
    ap.add_argument("--headless", action="store_true", help="默认有头, 加此参数切无头")
    ap.add_argument("--proxy", default=PROXY, help='代理地址, 传 "" 关闭')
    ap.add_argument("--timeout", type=int, default=200)
    ap.add_argument("--json", action="store_true", help="stdout 只输出 JSON 结果")
    args = ap.parse_args()

    proxy = args.proxy or None
    if not args.json:
        print(f"🔑 Sitekey: {args.sitekey}\n🌐 URL: {args.url}\n🛡️ Proxy: {proxy}\n🧭 Mode: {args.mode}")

    res = solve(args.sitekey, args.url, args.mode, args.headless, proxy, args.timeout)

    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    elif res["success"]:
        print(f"\n🎉 成功 [{res['mode']}] 耗时 {res['elapsed']}s\nToken len : {len(res['token'])}\nToken head: {res['token'][:80]}...")
    else:
        print(f"\n💥 失败 ({res['elapsed']}s): {res['error']}")
    sys.exit(0 if res["success"] else 1)


if __name__ == "__main__":
    main()
