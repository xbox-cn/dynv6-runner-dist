"""
reCAPTCHA v2 音频挑战求解 (faster-whisper 本地转写)

复用 v2_solver.RecaptchaSolver 的 Camoufox / 代理 / 路由伪装配置,
只把挑战部分换成: 点音频按钮 → 取 mp3 → whisper 转写 → 填写 → 验证。

验证目标 (2026-09-21):
1. 当前 Camoufox + Clash 出口 能否拿到音频 (Google 会对可疑会话封禁音频)
2. faster-whisper 对 reCAPTCHA 音频的转写准确度 / 一次通过率
"""

import io
import os
import re
import sys
import time
import random
import argparse
from typing import Optional

from playwright.sync_api import Page

from v2_solver import RecaptchaSolver, HTML_TEMPLATE, PROXY
import av as _av

_av_open_orig = _av.open


def _av_open_compat(file, mode="r", **kwargs):
    # faster-whisper passes metadata_errors=; av>=19 removed that kwarg.
    kwargs.pop("metadata_errors", None)
    return _av_open_orig(file, mode=mode, **kwargs)


_av.open = _av_open_compat

WHISPER_MODEL = os.environ.get("V2_WHISPER_MODEL", "base.en")
AUDIO_DIR = "debug_audio"
os.makedirs(AUDIO_DIR, exist_ok=True)

# Google 封禁音频 / 限流的提示 (多语言)
RATE_LIMIT_MARKERS = (
    "automated queries", "try again later", "自动查询", "自動查詢", "稍后再试", "稍後再試",
)

NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}


class AudioSolver(RecaptchaSolver):
    _whisper = None

    def __init__(self, headless: bool = True, humanize: bool = False, proxy: Optional[str] = None):
        # 不调用父类 __init__: 它会加载 YOLO + GroundingDINO, 音频模式用不到
        self.headless = headless
        self.humanize = humanize
        self.proxy = proxy
        self.browser = None
        # 模型下载需走代理; 在开浏览器之前就加载好, 避免挑战等待期间超时过期
        if proxy and not os.environ.get("HTTPS_PROXY"):
            os.environ["HTTPS_PROXY"] = os.environ["HTTP_PROXY"] = proxy
        self._load_whisper()

    @classmethod
    def _load_whisper(cls):
        if cls._whisper is None:
            from faster_whisper import WhisperModel
            print(f"🚀 加载 faster-whisper {WHISPER_MODEL} ...")
            t = time.time()
            cls._whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
            print(f"✅ whisper 加载完成 ({time.time() - t:.1f}s)")
        return cls._whisper

    def transcribe(self, mp3_bytes: bytes) -> str:
        model = self._load_whisper()
        t = time.time()
        segments, info = model.transcribe(
            io.BytesIO(mp3_bytes), language="en", beam_size=5,
            vad_filter=False, condition_on_previous_text=False,
        )
        raw = " ".join(s.text for s in segments).strip()
        cleaned = re.sub(r"[^\w\s]", "", raw).lower().strip()
        words = [NUMBER_WORDS.get(w, w) for w in cleaned.split()]
        text = " ".join(words)
        print(f"   🎧 转写 ({time.time() - t:.1f}s): raw='{raw}' -> '{text}'")
        return text

    def solve(self, sitekey: str, url: str, timeout: int = 120) -> str:
        page = self.browser.new_page()
        html_content = HTML_TEMPLATE.replace("{{SITEKEY}}", sitekey)

        def handle_route(route):
            route.fulfill(status=200, content_type="text/html", body=html_content)

        page.route(url, handle_route)
        page.route(url.rstrip("/") if url.endswith("/") else url + "/", handle_route)
        try:
            print(f"🌐 正在打开页面: {url}")
            page.goto(url, wait_until="networkidle")
            time.sleep(2)
            return self._solve_audio(page, timeout)
        finally:
            page.close()

    def _play_and_wait(self, page: Page, bframe) -> None:
        """点击 PLAY 按钮并等到音频播放结束"""
        play_btn = bframe.locator(".rc-audiochallenge-play-button button, .rc-audiochallenge-play-button").first
        try:
            play_btn.click(timeout=5000)
            print("   ▶️ 点击 PLAY")
        except Exception as e:
            print(f"   ⚠️ PLAY 按钮点击失败: {type(e).__name__}")
            return

        # 通过 <audio id=audio-source> 读取时长/播放状态
        audio_el = bframe.locator("#audio-source").first
        deadline = time.time() + 20
        duration = None
        while time.time() < deadline:
            try:
                st = audio_el.evaluate("a => ({d: a.duration, t: a.currentTime, ended: a.ended, paused: a.paused})")
            except Exception:
                st = None
            if st and st.get("d") and st["d"] == st["d"]:  # 非 NaN
                duration = st["d"]
                if st["ended"] or (st["paused"] and st["t"] > 0):
                    break
            time.sleep(0.25)
        if duration:
            print(f"   ⏱️ 音频 {duration:.1f}s 播放完毕")
        else:
            print("   ⏱️ 未读到音频状态, 固定等待 4s")
            time.sleep(4)
        time.sleep(random.uniform(0.6, 1.5))

    def _solve_audio(self, page: Page, timeout: int) -> str:
        start = time.time()
        page.wait_for_selector("iframe[title='reCAPTCHA']", timeout=30000)
        main_frame = page.frame_locator("iframe[title='reCAPTCHA']")

        print("🖱️ 点击验证框...")
        anchor = main_frame.locator("#recaptcha-anchor").first
        try:
            anchor.click(timeout=8000)
        except Exception as e:
            print(f"   ⚠️ locator click 失败({type(e).__name__}), 降级 raw mouse")
            box = anchor.bounding_box(timeout=8000)
            page.mouse.move(box["x"], box["y"])
            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        time.sleep(1.5)

        if main_frame.locator('[aria-checked="true"]').count() > 0:
            print("✅ 无挑战直接通过")
            return self._get_token(page)

        bframe_sel = "iframe[src*='recaptcha/api2/bframe']"
        page.wait_for_selector(bframe_sel, timeout=15000)
        bframe = page.frame_locator(bframe_sel)

        def bframe_text() -> str:
            try:
                return bframe.locator("body").inner_text(timeout=2000).lower()
            except Exception:
                return ""

        def check_rate_limit() -> bool:
            txt = bframe_text()
            if any(m in txt for m in RATE_LIMIT_MARKERS):
                print(f"🚫 Google 封禁音频/限流: {txt.strip()[:120]!r}")
                return True
            return False

        # 切到音频挑战
        audio_btn = bframe.locator("#recaptcha-audio-button").first
        audio_btn.wait_for(state="visible", timeout=10000)
        print("🔊 切换到音频挑战...")
        audio_btn.click()
        time.sleep(1.5)
        if check_rate_limit():
            raise RuntimeError("audio rate limited")

        attempt = 0
        last_href: Optional[str] = None
        while time.time() - start < timeout and attempt < 6:
            attempt += 1
            print(f"\n🔄 --- 音频第 {attempt} 轮 ---")

            if main_frame.locator('[aria-checked="true"]').count() > 0:
                print("✅ 验证成功！(复选框已打钩)")
                return self._get_token(page)

            link = bframe.locator("a.rc-audiochallenge-tdownload-link").first
            try:
                link.wait_for(state="attached", timeout=10000)
            except Exception:
                if check_rate_limit():
                    raise RuntimeError("audio rate limited")
                raise
            href = link.get_attribute("href")
            if href == last_href:
                # 同一段音频还在, 说明上一轮答错但未换题, 主动换一题
                print("   🔁 音频未更新, 点击换题")
                bframe.locator("#recaptcha-reload-button").first.click()
                time.sleep(1.5)
                continue
            last_href = href
            print(f"   ⬇️ 下载音频: {href[:90]}...")

            # 用同一浏览器会话请求 (带 cookie / 走同一代理)
            resp = page.request.get(href)
            mp3 = resp.body()
            path = os.path.join(AUDIO_DIR, f"audio_{attempt}.mp3")
            with open(path, "wb") as f:
                f.write(mp3)
            print(f"   💾 {len(mp3)} bytes -> {path}")

            text = self.transcribe(mp3)
            if not text:
                print("   ⚠️ 转写为空, 换题")
                bframe.locator("#recaptcha-reload-button").first.click()
                time.sleep(1.5)
                continue

            # 模拟真人: 先点 PLAY 听完, 再输入 (不点播放直接填答案是明显的机器行为)
            self._play_and_wait(page, bframe)

            box = bframe.locator("#audio-response").first
            box.click()
            box.fill("")
            page.keyboard.type(text, delay=random.randint(60, 140))
            time.sleep(random.uniform(0.5, 1.2))
            print("🖱️ 点击验证...")
            bframe.locator("#recaptcha-verify-button").first.click()
            time.sleep(2.0)

            if main_frame.locator('[aria-checked="true"]').count() > 0:
                print("✅ 验证成功！(复选框已打钩)")
                return self._get_token(page)

            if check_rate_limit():
                raise RuntimeError("audio rate limited")
            err = bframe.locator(".rc-audiochallenge-error-message").first
            try:
                if err.is_visible():
                    print(f"❌ Google 提示: {err.inner_text().strip()!r}")
            except Exception:
                pass

        raise Exception("failed to solve audio recaptcha")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--sitekey", default="6Le-wvkSAAAAAPBMRTvw0Q4Muexq9bi0DJwx_mJ-")
    ap.add_argument("--url", default="https://www.google.com/recaptcha/api2/demo")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--proxy", default=PROXY)
    ap.add_argument("--timeout", type=int, default=120)
    args = ap.parse_args()

    print(f"🔑 Sitekey: {args.sitekey}\n🌐 URL: {args.url}\n🛡️ Proxy: {args.proxy}\n🎧 Whisper: {WHISPER_MODEL}")
    t0 = time.time()
    try:
        with AudioSolver(headless=args.headless, proxy=args.proxy) as s:
            token = s.solve(args.sitekey, args.url, args.timeout)
        print(f"\n🎉 成功! 耗时 {time.time() - t0:.1f}s\nToken len : {len(token)}\nToken head: {token[:80]}...")
    except Exception as e:
        print(f"\n💥 失败 ({time.time() - t0:.1f}s): {type(e).__name__}: {e}")
        sys.exit(1)
