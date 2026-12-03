"""
ReCAPTCHA v2 打码平台
通过 sitekey + url 本地复现挑战并获取 token
使用路由拦截伪装原始 URL

本地适配（2026-09-21）:
- 官方 demo 目标: https://www.google.com/recaptcha/api2/demo
  sitekey 6Le-wvkSAAAAAPBMRTvw0Q4Muexq9bi0DJwx_mJ-
- 增加代理透传 (本机 Clash http://127.0.0.1:7890, 直连 google 必须走代理)
- headless 可通过命令行参数切换
"""

from camoufox.sync_api import Camoufox
from PIL import Image
import numpy as np
import io
import time
import os
import random
from playwright.sync_api import Page, Route
from typing import Optional, List, Tuple, Set
from urllib.parse import urlparse
import warnings
warnings.filterwarnings("ignore", category=UserWarning)

# --- 配置选项 ---
ENABLE_IMAGE_PREPROCESSING = True
GROUNDING_DINO_CONFIDENCE = 0.25
# Google 提示"请选择更多"后, 同一题降阈值重检一次 (两次实跑首轮各漏掉 0.27/0.31 的格子)
RELAXED_DINO_CONFIDENCE = 0.15
YOLO_CONFIDENCE = 0.25
RELAXED_YOLO_CONFIDENCE = 0.12
GROUNDING_DINO_DEBUG = False  # 调试模式
DEBUG = True  # 全局调试开关

# 本地代理（访问 google / 下载模型权重都需要）
PROXY = os.environ.get("V2_PROXY", "http://127.0.0.1:7890")

# 创建截图保存目录
SCREENSHOT_DIR = "debug_screenshots"
os.makedirs(SCREENSHOT_DIR, exist_ok=True)

# GroundingDINO 提示词映射
GROUNDING_PROMPTS = {
    "crosswalk": "zebra crossing. crosswalk.",
    "人行横道": "zebra crossing. pedestrian crossing. road stripes.",
    "stair": "staircase. stairs. steps.",
    "楼梯": "staircase. stairs. steps.",
    "bridge": "bridge. overpass.",
    "桥": "bridge. overpass.",
    "chimney": "chimney. smokestack.",
    "烟囱": "chimney. smokestack.",
    "intersection": "road intersection. crossroads. street corner.",
    "十字路口": "road intersection. crossroads. street corner.",
}

# 类别映射表
CATEGORY_MAPPING = {
    "摩托": ["motorcycle"], "motorcycle": ["motorcycle"],
    "公交": ["bus"], "巴士": ["bus"], "bus": ["bus"],
    "自行": ["bicycle"], "bicycle": ["bicycle"],
    "红绿灯": ["traffic light"], "traffic light": ["traffic light"],
    "消防": ["fire hydrant"], "hydrant": ["fire hydrant"],
    "汽车": ["car", "truck"], "轿车": ["car"], "car": ["car", "truck"],
    "boat": ["boat"], "船": ["boat"],
    "人行横道": ["zebra crossing", "crosswalk", "pedestrian crossing"],
    "crosswalk": ["zebra crossing", "crosswalk", "pedestrian crossing"],
    "楼梯": ["stairway", "stair", "steps"], "stair": ["stairway", "stair", "steps"],
    "桥": ["bridge", "overpass"], "bridge": ["bridge", "overpass"],
    "烟囱": ["chimney", "smokestack"], "chimney": ["chimney", "smokestack"],
    "山": ["mountain", "hill"], "mountain": ["mountain", "hill"],
    "棕榈树": ["palm tree", "palm"], "palm": ["palm tree", "palm"],
    "出租车": ["taxi", "yellow cab"], "taxi": ["taxi", "yellow cab"],
    "拖拉机": ["tractor", "farm vehicle"], "tractor": ["tractor", "farm vehicle"],
    "停车计时器": ["parking meter"], "parking meter": ["parking meter"],
    "十字路口": ["intersection", "crossroads"], "intersection": ["intersection", "crossroads"],
}

YOLO_NATIVE_CLASSES = {
    "motorcycle", "bus", "bicycle", "traffic light", "fire hydrant",
    "car", "truck", "boat", "person", "dog", "cat", "bird"
}

# HTML 模板
HTML_TEMPLATE = """<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>reCAPTCHA Solver</title>
    <script src="https://www.google.com/recaptcha/api.js" async defer></script>
    <style>
        body { font-family: Arial; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; background: #f5f5f5; }
        .container { text-align: center; padding: 20px; }
    </style>
</head>
<body>
    <div class="container">
        <div id="g-recaptcha" class="g-recaptcha" data-sitekey="{{SITEKEY}}" data-callback="onSuccess"></div>
        <input type="hidden" id="g-recaptcha-response" name="g-recaptcha-response">
    </div>
    <script>
        function onSuccess(token) {
            document.getElementById('g-recaptcha-response').value = token;
        }
    </script>
</body>
</html>"""


# 繁体 → 简体 归一化 (港台出口代理会下发繁体挑战文本)
# 先做整词替换 (处理港式用词差异), 再做逐字替换
TC_PHRASE_MAP = {
    "電單車": "摩托", "機車": "摩托", "摩托車": "摩托",
    "腳踏車": "自行", "單車": "自行", "自行車": "自行",
    "交通燈": "红绿灯", "紅綠燈": "红绿灯", "交通信號燈": "红绿灯",
    "計程車": "出租车", "的士": "出租车", "出租車": "出租车",
    "消防栓": "消防", "消防水龍頭": "消防",
    "斑馬線": "人行横道", "行人穿越道": "人行横道", "人行橫道": "人行横道",
    "棕櫚樹": "棕榈树", "椰子樹": "棕榈树",
    "停車收費錶": "停车计时器", "停車計時器": "停车计时器", "咪錶": "停车计时器",
    "曳引機": "拖拉机", "拖拉機": "拖拉机",
    "煙囪": "烟囱", "樓梯": "楼梯", "階梯": "楼梯",
    "汽車": "汽车", "轎車": "轿车", "公車": "公交", "巴士": "公交",
    "橋": "桥", "船隻": "船",
}
TC_CHAR_MAP = str.maketrans("橋車電燈紅綠計樓煙囪機腳單棕櫚錶隻",
                            "桥车电灯红绿计楼烟囱机脚单棕榈表只")


def normalize_zh(text_str: str) -> str:
    """繁体/港台用词 → 简体关键词"""
    s = text_str
    for tc, sc in TC_PHRASE_MAP.items():
        s = s.replace(tc, sc)
    return s.translate(TC_CHAR_MAP)


def get_category_info(text_str):
    """根据题目文本获取类别信息"""
    text_lower = normalize_zh(text_str).lower()
    for keyword, classes in CATEGORY_MAPPING.items():
        if keyword in text_lower:
            use_yolo_world = not all(c in YOLO_NATIVE_CLASSES for c in classes)
            return classes, use_yolo_world, keyword
    return [], False, None


def assess_image_quality(img_bgr):
    """
    评估图像质量，检测噪点、马赛克和偏色问题
    返回: dict 包含各项质量指标和建议的处理策略
    """
    quality = {
        'noise_level': 0,      # 噪点程度 (0-100, 越高越差)
        'blockiness': 0,       # 马赛克/块效应程度 (0-100, 越高越差)
        'color_cast': 0,       # 偏色程度 (0-100, 越高越差)
        'strategy': 'full'     # 建议策略: 'full', 'gentle', 'denoise_only', 'none'
    }

    # 1. 噪点检测 (使用拉普拉斯算子方差)
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    laplacian_var = cv2.Laplacian(gray, cv2.CV_64F).var()

    # 同时检测高频噪声
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    noise_diff = np.abs(gray.astype(float) - blur.astype(float))
    noise_level = np.mean(noise_diff)

    # 综合评估噪点 (高方差但高频差异也大说明有噪点)
    if laplacian_var > 500 and noise_level > 10:
        quality['noise_level'] = min(100, int(noise_level * 5))
    elif noise_level > 8:  # 降低阈值，单独检测高频噪声
        quality['noise_level'] = min(100, int(noise_level * 4))

    # 2. 马赛克/块效应检测 (分析边缘的规则性)
    # 使用 Sobel 算子检测水平和垂直边缘
    sobel_x = cv2.Sobel(gray, cv2.CV_64F, 1, 0, ksize=3)
    sobel_y = cv2.Sobel(gray, cv2.CV_64F, 0, 1, ksize=3)

    # 检测规则的水平/垂直线条 (马赛克特征)
    h, w = gray.shape
    # 计算每行/列的边缘强度
    row_edges = np.sum(np.abs(sobel_y), axis=1) / w
    col_edges = np.sum(np.abs(sobel_x), axis=0) / h

    # 检测周期性峰值 (马赛克的块边界)
    def detect_periodicity(signal, min_period=4, max_period=16):
        if len(signal) < max_period * 3:
            return 0
        # 简单的自相关检测
        for period in range(min_period, max_period):
            if len(signal) < period * 3:
                continue
            correlation = 0
            count = 0
            for i in range(period, len(signal) - period):
                correlation += abs(signal[i] - signal[i - period])
                count += 1
            if count > 0:
                avg_diff = correlation / count
                # 低差异说明有周期性
                if avg_diff < np.std(signal) * 0.5:
                    return min(100, int((1 - avg_diff / (np.std(signal) + 1)) * 100))
        return 0

    row_periodicity = detect_periodicity(row_edges)
    col_periodicity = detect_periodicity(col_edges)
    quality['blockiness'] = max(row_periodicity, col_periodicity)

    # 3. 偏色检测 (分析 LAB 色彩空间的 a 和 b 通道)
    lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)

    # a 通道: 负值偏绿，正值偏红；b 通道: 负值偏蓝，正值偏黄
    a_mean = np.mean(a) - 128  # 中心化
    b_mean = np.mean(b) - 128

    # 偏色程度 = 偏离中性的距离
    color_deviation = np.sqrt(a_mean**2 + b_mean**2)
    quality['color_cast'] = min(100, int(color_deviation * 3))

    # 4. 决定处理策略
    total_issues = quality['noise_level'] + quality['blockiness'] + quality['color_cast']

    if total_issues < 30:
        quality['strategy'] = 'full'       # 图片质量好，可以完整增强
    elif quality['noise_level'] > 50 or quality['blockiness'] > 50:
        quality['strategy'] = 'denoise_only'  # 噪点/马赛克严重，只做去噪
    elif quality['color_cast'] > 40:
        quality['strategy'] = 'color_correct'  # 偏色严重，做颜色校正
    elif total_issues < 80:
        quality['strategy'] = 'gentle'     # 中等问题，轻度增强
    else:
        quality['strategy'] = 'none'       # 问题太多，不做增强

    return quality


def preprocess_image(img):
    """智能图像预处理增强"""
    img_np = np.array(img)
    if len(img_np.shape) == 3 and img_np.shape[2] == 3:
        img_bgr = cv2.cvtColor(img_np, cv2.COLOR_RGB2BGR)
    else:
        img_bgr = img_np
    quality = assess_image_quality(img_bgr)
    if DEBUG:
        print(f"   📊 图像质量: 噪点={quality['noise_level']}, 马赛克={quality['blockiness']}, 偏色={quality['color_cast']}, 策略={quality['strategy']}")
    strategy = quality['strategy']
    if strategy == 'none':
        img_rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
        return Image.fromarray(img_rgb)
    if strategy == 'denoise_only':
        h_luminance = 10 if quality['noise_level'] > 70 else 6
        img_denoised = cv2.fastNlMeansDenoisingColored(img_bgr, None, h_luminance, h_luminance, 7, 21)
        if quality['blockiness'] > 40:
            img_denoised = cv2.bilateralFilter(img_denoised, 5, 50, 50)
        img_rgb = cv2.cvtColor(img_denoised, cv2.COLOR_BGR2RGB)
        return Image.fromarray(img_rgb)
    if strategy == 'color_correct':
        lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        a = cv2.add(a, 128 - int(np.mean(a)))
        b = cv2.add(b, 128 - int(np.mean(b)))
        lab_corrected = cv2.merge([l, a, b])
        img_corrected = cv2.cvtColor(lab_corrected, cv2.COLOR_LAB2BGR)
        img_denoised = cv2.fastNlMeansDenoisingColored(img_corrected, None, 3, 3, 7, 21)
        img_rgb = cv2.cvtColor(img_denoised, cv2.COLOR_BGR2RGB)
        return Image.fromarray(img_rgb)
    if strategy == 'gentle':
        img_denoised = cv2.fastNlMeansDenoisingColored(img_bgr, None, 4, 4, 7, 21)
        lab = cv2.cvtColor(img_denoised, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        clahe = cv2.createCLAHE(clipLimit=1.5, tileGridSize=(8, 8))
        l_clahe = clahe.apply(l)
        lab_clahe = cv2.merge([l_clahe, a, b])
        img_result = cv2.cvtColor(lab_clahe, cv2.COLOR_LAB2BGR)
        img_rgb = cv2.cvtColor(img_result, cv2.COLOR_BGR2RGB)
        return Image.fromarray(img_rgb)
    img_denoised = cv2.fastNlMeansDenoisingColored(img_bgr, None, 3, 3, 7, 21)
    lab = cv2.cvtColor(img_denoised, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    l_clahe = clahe.apply(l)
    lab_clahe = cv2.merge([l_clahe, a, b])
    img_clahe = cv2.cvtColor(lab_clahe, cv2.COLOR_LAB2BGR)
    kernel_sharpen = np.array([[0, -0.5, 0], [-0.5, 3, -0.5], [0, -0.5, 0]])
    img_sharpened = cv2.filter2D(img_clahe, -1, kernel_sharpen)
    alpha = 1.1
    beta = 5
    img_adjusted = cv2.convertScaleAbs(img_sharpened, alpha=alpha, beta=beta)
    img_rgb = cv2.cvtColor(img_adjusted, cv2.COLOR_BGR2RGB)
    return Image.fromarray(img_rgb)


def crop_image_from_bytes(image_bytes, crop_box):
    """裁剪图片"""
    try:
        image_stream = io.BytesIO(image_bytes)
        img = Image.open(image_stream)
        if img.mode in ('RGBA', 'P'):
            img = img.convert('RGB')
        cropped_img = img.crop(crop_box)
        output_stream = io.BytesIO()
        cropped_img.save(output_stream, format='JPEG')
        return output_stream.getvalue()
    except:
        return None


class RecaptchaSolver:
    """ReCAPTCHA v2 打码器"""

    _yolo_model = None
    _grounding_processor = None
    _grounding_model = None

    def __init__(self, headless: bool = True, humanize: bool = False, proxy: Optional[str] = None):
        self.headless = headless
        self.humanize = humanize
        self.proxy = proxy
        self.browser = None
        self._load_models()

    @classmethod
    def _load_models(cls):
        """加载模型（单例）"""
        global YOLO, cv2, torch, AutoProcessor, AutoModelForZeroShotObjectDetection
        from ultralytics import YOLO
        import cv2
        import torch
        from transformers import AutoProcessor, AutoModelForZeroShotObjectDetection
        if cls._yolo_model is None:
            print("🚀 正在加载 YOLO 模型...")
            cls._yolo_model = YOLO(os.environ.get("V2_YOLO_WEIGHTS", "yolo26x.pt"))
            print("✅ YOLO 加载完成")
        if cls._grounding_processor is None:
            print("🚀 正在加载 GroundingDINO 模型...")
            cls._grounding_processor = AutoProcessor.from_pretrained("IDEA-Research/grounding-dino-tiny")
            cls._grounding_model = AutoModelForZeroShotObjectDetection.from_pretrained("IDEA-Research/grounding-dino-tiny")
            cls._grounding_model.eval()
            print("✅ GroundingDINO 加载完成")

    def __enter__(self):
        camoufox_kwargs = dict(
            headless=self.headless,
            humanize=self.humanize,
            i_know_what_im_doing=True,
            config={'forceScopeAccess': True},
            disable_coop=True,
            # Windows 后台窗口遮挡节流会导致输入派发延迟 6~120s,必须关闭
            firefox_user_prefs={'widget.windows.window_occlusion_tracking.enabled': False},
        )
        if self.proxy:
            camoufox_kwargs['proxy'] = {"server": self.proxy}
            # 代理下对齐 时区/语言/地理位置 到出口 IP，消除指纹泄漏
            camoufox_kwargs['geoip'] = True
        self.browser = Camoufox(**camoufox_kwargs).__enter__()
        return self

    def __exit__(self, *args):
        if self.browser:
            self.browser.__exit__(*args)

    def solve(self, sitekey: str, url: str, timeout: int = 120) -> str:
        """
        解决 ReCAPTCHA v2 挑战

        :param sitekey: Google reCAPTCHA sitekey
        :param url: 原始页面 URL（用于伪装）
        :param timeout: 超时时间（秒）
        :return: token 字符串
        :raises Exception: 如果获取失败
        """
        page = self.browser.new_page()
        html_content = HTML_TEMPLATE.replace('{{SITEKEY}}', sitekey)

        def handle_route(route: Route):
            route.fulfill(status=200, content_type='text/html', body=html_content)

        page.route(url, handle_route)
        if url.endswith('/'):
            page.route(url.rstrip('/'), handle_route)
        else:
            page.route(url + '/', handle_route)

        try:
            print(f"🌐 正在打开页面: {url}")
            page.goto(url, wait_until="networkidle")
            time.sleep(2)
            token = self._solve_challenge(page, timeout)
            return token
        finally:
            page.close()

    def _grounding_dino_detect(self, image, text_prompt, threshold=GROUNDING_DINO_CONFIDENCE):
        """使用 GroundingDINO 进行检测"""
        try:
            inputs = self._grounding_processor(images=image, text=text_prompt, return_tensors="pt")
            with torch.no_grad():
                outputs = self._grounding_model(**inputs)
            results = self._grounding_processor.post_process_grounded_object_detection(
                outputs, inputs.input_ids, threshold=threshold, text_threshold=threshold,
                target_sizes=[image.size[::-1]]
            )[0]
            detections = []
            boxes = results["boxes"].cpu().numpy()
            scores = results["scores"].cpu().numpy()
            labels = results.get("text_labels", results.get("labels", ["object"] * len(boxes)))
            for box, score, label in zip(boxes, scores, labels):
                detections.append((box.tolist(), float(score), str(label)))
            return detections
        except Exception as e:
            if DEBUG:
                print(f"   ⚠️ GroundingDINO 检测出错: {e}")
            return []

    def _solve_challenge(self, page: Page, timeout: int) -> str:
        """内部方法：解决挑战"""
        start_time = time.time()
        max_retries = 30
        current_try = 0
        clicked_indices_history: Set[int] = set()
        last_category = None
        relaxed_retry = False  # 上一轮被提示"请选择更多", 本轮降阈值重检
        dynamic_category = None  # 通过 DOM 行为确认为动态模式的类别 (题干措辞不可靠)

        # 等待 reCAPTCHA 加载
        print("⏳ 等待 reCAPTCHA 加载...")
        page.wait_for_selector("iframe[title='reCAPTCHA']", timeout=30000)

        # 点击主验证框
        main_frame = page.frame_locator("iframe[title='reCAPTCHA']")

        def _click_anchor(page: Page) -> None:
            """locator click 在 Camoufox 上可能协议级卡死;失败时降级为坐标级原始鼠标输入(仍为 trusted 事件)"""
            anchor = main_frame.locator("#recaptcha-anchor").first
            try:
                anchor.click(timeout=8000)
                return
            except Exception as e:
                print(f"   ⚠️ locator click 失败({type(e).__name__})，降级 raw mouse: {e if DEBUG else ''}")
            box = anchor.bounding_box(timeout=8000)
            if not box:
                raise RuntimeError("anchor bounding_box unavailable")
            cx = box['x'] + box['width'] / 2
            cy = box['y'] + box['height'] / 2
            page.mouse.move(cx - 30, cy - 20)
            page.mouse.move(cx - 10, cy - 8, steps=5)
            page.mouse.click(cx, cy)

        print("🖱️ 点击验证框...")
        _click_anchor(page)

        time.sleep(1)

        while current_try < max_retries and time.time() - start_time < timeout:
            current_try += 1
            print(f"\n🔄 --- 第 {current_try} 次循环检测 ---")

            # 检查是否成功
            try:
                checked = main_frame.locator('[aria-checked="true"]').count() > 0
                if checked:
                    print("✅ 验证成功！(复选框已打钩)")
                    return self._get_token(page)
            except:
                pass

            time.sleep(0.6)

            # 获取弹出层 iframe
            recaptcha_frame = None
            try:
                bframe_selector = "iframe[src*='recaptcha/api2/bframe']"
                if page.query_selector(bframe_selector):
                    recaptcha_frame = page.frame_locator(bframe_selector)
            except:
                pass

            if not recaptcha_frame:
                try:
                    bframe_selector = "iframe[src*='recaptcha/enterprise/bframe']"
                    if page.query_selector(bframe_selector):
                        recaptcha_frame = page.frame_locator(bframe_selector)
                except:
                    pass

            if not recaptcha_frame:
                print("❓ 验证窗口未找到，等待...")
                time.sleep(1)
                continue

            # 等待图片容器
            try:
                target_ele = recaptcha_frame.locator(".rc-imageselect-challenge").first
                target_ele.wait_for(state="visible", timeout=2500)
            except:
                print("⏳ 图片元素未加载或正在刷新...")
                time.sleep(1)
                continue

            # 获取题目文本
            text_str = ""
            try:
                desc_el = recaptcha_frame.locator(".rc-imageselect-desc-no-canonical").first
                text_str = desc_el.inner_text(timeout=2000).lower()
            except:
                try:
                    desc_el = recaptcha_frame.locator(".rc-imageselect-desc").first
                    text_str = desc_el.inner_text(timeout=2000).lower()
                except:
                    pass

            print(f"📝 题目要求: {text_str}")
            text_str = normalize_zh(text_str)

            target_classes, use_yolo_world, category_name = get_category_info(text_str)

            if category_name:
                if use_yolo_world:
                    print(f"   🌐 类别 '{category_name}' 将使用 GroundingDINO 检测")
                else:
                    print(f"   🎯 类别 '{category_name}' 将使用 YOLO 检测")

            if category_name != last_category:
                clicked_indices_history.clear()
                last_category = category_name
                relaxed_retry = False
            if relaxed_retry:
                print(f"   🔍 降阈值重检 (DINO {RELAXED_DINO_CONFIDENCE} / YOLO {RELAXED_YOLO_CONFIDENCE})")

            # 检测动态模式
            tiles_elements = recaptcha_frame.locator(".rc-image-tile-target").all()
            grid_side = 4 if len(tiles_elements) == 16 else 3
            dynamic_keywords = ["没有新图片", "沒有新圖片", "新圖片", "新图片", "new images", "none left",
                                "once there are none left", "直到", "until", "click verify once", "点按"]
            is_dynamic_mode = any(kw in text_str for kw in dynamic_keywords) or (category_name == dynamic_category)

            if is_dynamic_mode:
                print(f"   🔄 检测到动态验证模式")
            else:
                print(f"   📋 检测到静态验证模式 ({grid_side}x{grid_side})")

            if not target_classes:
                print(f"⚠️ 遇到不支持的类别，执行刷新!")
                try:
                    reload_btn = recaptcha_frame.locator("#recaptcha-reload-button").first
                    reload_btn.click()
                except:
                    pass
                continue

            # 截图和识别
            time.sleep(0.6)
            dpr = page.evaluate("window.devicePixelRatio")
            ele_box = target_ele.bounding_box()
            if not ele_box:
                print("⚠️ 无法获取元素位置")
                continue

            x1 = int(ele_box['x'] * dpr)
            y1 = int(ele_box['y'] * dpr)
            x2 = int((ele_box['x'] + ele_box['width']) * dpr)
            y2 = int((ele_box['y'] + ele_box['height']) * dpr)

            print(f"📐 坐标: dpr={dpr}, box=({x1},{y1},{x2},{y2})")

            # 等待图片完全加载后截图
            time.sleep(1)  # 基础等待时间

            # 尝试检测图片是否加载完成
            try:
                bframe_selector = "iframe[src*='recaptcha/api2/bframe'], iframe[src*='recaptcha/enterprise/bframe']"
                bframe_element = page.query_selector(bframe_selector)
                bframe = bframe_element.content_frame() if bframe_element else None

                if bframe:
                    all_loaded = bframe.evaluate("""
                        () => {
                            const container = document.querySelector('.rc-imageselect-target');
                            if (!container) return true;

                            const imgs = container.querySelectorAll('img');
                            if (imgs.length === 0) return true;

                            for (const img of imgs) {
                                if (!img.complete) return false;
                            }
                            return true;
                        }
                    """)
                    if not all_loaded:
                        print("   ⏳ 等待图片加载...")
                        time.sleep(1.0)  # 额外等待
            except:
                pass  # 忽略错误

            time.sleep(1)
            full_screenshot = page.screenshot()

            # 保存截图
            if DEBUG:
                full_path = os.path.join(SCREENSHOT_DIR, f"full_{current_try}.png")
                with open(full_path, "wb") as f:
                    f.write(full_screenshot)
                print(f"📸 保存完整截图: {full_path}")

            image_cp = crop_image_from_bytes(full_screenshot, (x1, y1, x2, y2))

            if not image_cp:
                print("⚠️ 裁剪失败")
                continue

            # 保存裁剪截图
            if DEBUG:
                crop_path = os.path.join(SCREENSHOT_DIR, f"crop_{current_try}.jpg")
                with open(crop_path, "wb") as f:
                    f.write(image_cp)
                print(f"📸 保存裁剪截图: {crop_path}")

            img_obj = Image.open(io.BytesIO(image_cp))

            if ENABLE_IMAGE_PREPROCESSING:
                try:
                    img_enhanced = preprocess_image(img_obj)
                    if DEBUG:
                        enhanced_path = os.path.join(SCREENSHOT_DIR, f"enhanced_{current_try}.jpg")
                        img_enhanced.save(enhanced_path, "JPEG")
                        print(f"🔧 保存增强截图: {enhanced_path}")
                except Exception as e:
                    print(f"⚠️ 预处理失败: {e}")
                    img_enhanced = img_obj
            else:
                img_enhanced = img_obj

            img_w, img_h = img_obj.size
            tile_w = img_w / grid_side
            tile_h = img_h / grid_side

            click_indices: Set[int] = set()

            if use_yolo_world:
                # GroundingDINO 检测
                grounding_prompt = None
                for keyword in GROUNDING_PROMPTS:
                    if keyword in text_str.lower() or (category_name and keyword in category_name.lower()):
                        grounding_prompt = GROUNDING_PROMPTS[keyword]
                        break
                if not grounding_prompt:
                    grounding_prompt = ". ".join(target_classes) + "."

                print(f"   🦖 使用 GroundingDINO 检测: {grounding_prompt}")

                detections = self._grounding_dino_detect(
                    img_obj, grounding_prompt,
                    threshold=RELAXED_DINO_CONFIDENCE if relaxed_retry else GROUNDING_DINO_CONFIDENCE)

                if GROUNDING_DINO_DEBUG:
                    print(f"      [DEBUG] 总共检测到 {len(detections)} 个目标")
                    for i, (box, score, label) in enumerate(detections):
                        print(f"      [DEBUG] #{i}: {label} conf={score:.4f} box={[int(c) for c in box]}")

                for box, score, label in detections:
                    bx1, by1, bx2, by2 = box
                    # 使用检测框中心点确定所在格子
                    center_x = (bx1 + bx2) / 2
                    center_y = (by1 + by2) / 2
                    col = int(center_x / tile_w)
                    row = int(center_y / tile_h)
                    if 0 <= row < grid_side and 0 <= col < grid_side:
                        idx = row * grid_side + col
                        if idx not in click_indices:
                            click_indices.add(idx)
                            print(f"      格子 [{row},{col}] 置信度: {score:.3f} ✓")

                print(f"   🦖 GroundingDINO 识别到目标格子: {sorted(list(click_indices))}")
            else:
                # YOLO 检测
                print(f"   🎯 使用 YOLO 检测: {target_classes}")
                results = self._yolo_model(
                    img_enhanced, verbose=False,
                    conf=RELAXED_YOLO_CONFIDENCE if relaxed_retry else YOLO_CONFIDENCE)
                for r in results:
                    for box in r.boxes:
                        cls_name = self._yolo_model.names[int(box.cls[0])]
                        conf = float(box.conf[0])
                        if cls_name in target_classes:
                            bx1, by1, bx2, by2 = box.xyxy[0].tolist()
                            if DEBUG:
                                print(f"      检测到 {cls_name} conf={conf:.3f} box=({int(bx1)},{int(by1)},{int(bx2)},{int(by2)})")
                            # 使用检测框中心点确定所在格子
                            center_x = (bx1 + bx2) / 2
                            center_y = (by1 + by2) / 2
                            col_idx = int(center_x / tile_w)
                            row_idx = int(center_y / tile_h)
                            if 0 <= row_idx < grid_side and 0 <= col_idx < grid_side:
                                click_indices.add(row_idx * grid_side + col_idx)

                print(f"   🎯 YOLO 识别到目标格子: {sorted(list(click_indices))}")

            sorted_indices = sorted(list(click_indices))
            model_name = "GroundingDINO" if use_yolo_world else "YOLO"
            print(f"🎯 最终识别结果 ({model_name}): 需点击网格 {sorted_indices}")

            # 静态模式过滤已点击
            if not is_dynamic_mode and clicked_indices_history:
                filtered_indices = [idx for idx in sorted_indices if idx not in clicked_indices_history]
                if len(filtered_indices) < len(sorted_indices):
                    print(f"   🔒 静态模式：过滤已点击 {sorted_indices} -> {filtered_indices}")
                sorted_indices = filtered_indices

            # 执行点击
            if sorted_indices:
                print(f"🖱️ 点击 {len(sorted_indices)} 个图块: {sorted_indices}")
                click_order = sorted_indices.copy()
                if len(click_order) > 2 and random.random() > 0.3:
                    random.shuffle(click_order)

                for idx in click_order:
                    if idx < len(tiles_elements):
                        tiles_elements[idx].click()
                        if not is_dynamic_mode:
                            clicked_indices_history.add(idx)
                        time.sleep(0.15)

                # 行为级动态模式识别: 静态题点击后若出现 dynamic-selected (格子被替换), 说明其实是动态题
                if not is_dynamic_mode:
                    for _ in range(6):
                        time.sleep(0.2)
                        if recaptcha_frame.locator(".rc-imageselect-dynamic-selected").count() > 0:
                            print("   🔁 检测到格子被替换 → 升级为动态模式 (题干措辞未命中)")
                            is_dynamic_mode = True
                            dynamic_category = category_name
                            clicked_indices_history.difference_update(sorted_indices)
                            break
            else:
                print("🤷 本轮未发现目标")

            # 动态模式等待 - 智能等待图片刷新完成
            if is_dynamic_mode and sorted_indices:
                print("   ⏳ 动态模式：智能等待新图片加载...")

                # 智能等待：使用 JavaScript 检测图片是否真正加载完成
                max_wait_time = 20.0  # 最大等待 20 秒
                poll_interval = 0.2  # 每 200ms 检查一次
                waited = 0

                # 首先等待一小段时间让动画开始
                time.sleep(0.5)

                # 获取 iframe 的 frame 对象用于执行 JS
                bframe_selector = "iframe[src*='recaptcha/api2/bframe'], iframe[src*='recaptcha/enterprise/bframe']"
                bframe_element = page.query_selector(bframe_selector)
                bframe = bframe_element.content_frame() if bframe_element else None

                while waited < max_wait_time:
                    try:
                        if bframe:
                            # 在 iframe 内部执行 JavaScript 检测图片加载状态
                            all_loaded = bframe.evaluate("""
                                () => {
                                    const tiles = document.querySelectorAll('.rc-imageselect-tile');
                                    if (tiles.length === 0) return false;

                                    for (const tile of tiles) {
                                        // 检查是否有选中/加载中的类
                                        if (tile.classList.contains('rc-imageselect-dynamic-selected') ||
                                            tile.classList.contains('rc-imageselect-tileselected')) {
                                            return false;
                                        }

                                        // 检查图片是否加载完成
                                        const img = tile.querySelector('img');
                                        if (img && (!img.complete || img.naturalWidth === 0)) {
                                            return false;
                                        }

                                        // 检查 opacity (淡入动画)
                                        const style = getComputedStyle(tile);
                                        if (parseFloat(style.opacity) < 0.95) {
                                            return false;
                                        }
                                    }
                                    return true;
                                }
                            """)
                            time.sleep(1)
                            if all_loaded:
                                print(f"   ✅ 所有图片加载完成 (等待了 {waited:.1f}s)")
                                break
                        else:
                            # 回退：使用 Playwright locator 检测
                            loading_count = recaptcha_frame.locator(".rc-imageselect-dynamic-selected, .rc-imageselect-tileselected").count()
                            time.sleep(1)
                            if loading_count == 0:
                                print(f"   ✅ 图片加载完成 (等待了 {waited:.1f}s)")
                                break

                    except Exception as e:
                        # 如果 JS 执行失败，回退到简单等待
                        if DEBUG:
                            print(f"      等待检测出错: {e}")

                    time.sleep(poll_interval)
                    waited += poll_interval

                if waited >= max_wait_time:
                    print(f"   ⚠️ 等待超时 ({max_wait_time}s)，继续下一轮检测")

                # 额外等待确保渲染完成
                time.sleep(0.3)
                # 继续下一轮循环检测新图片
                continue

            # 提交验证
            try:
                verify_btn = recaptcha_frame.locator("#recaptcha-verify-button").first
                if verify_btn.is_enabled():
                    print("🖱️ 点击提交按钮...")
                    verify_btn.click()
                    time.sleep(0.8)

                    error_msgs = recaptcha_frame.locator("[class*='rc-imageselect-error']").all()
                    has_error = any(msg.is_visible() for msg in error_msgs)

                    if has_error:
                        err_text = " ".join(m.inner_text() for m in error_msgs if m.is_visible()).lower()
                        print(f"❌ Google 提示：{err_text.strip() or '请选择更多...'}")
                        if any(k in err_text for k in ("新的圖片", "新图片", "新的图片", "new images")):
                            # "此外，亦請勾選新的圖片" → 其实是动态题, 下一轮按动态处理
                            print("   🔁 报错提示需勾选新图片 → 标记为动态模式")
                            dynamic_category = category_name
                            relaxed_retry = False
                        elif not sorted_indices or relaxed_retry:
                            # 降阈值重检后仍不过, 或已无可点格子 → 换题
                            print("⚠️ 陷入死局，强制刷新!")
                            relaxed_retry = False
                            try:
                                reload_btn = recaptcha_frame.locator("#recaptcha-reload-button").first
                                reload_btn.click()
                                time.sleep(2.5)
                            except:
                                pass
                        else:
                            relaxed_retry = True
                    else:
                        relaxed_retry = False
                    time.sleep(1.0)
            except Exception as e:
                print(f"⚠️ 验证按钮操作异常: {e}")

        raise Exception("failed to solve recaptcha")

    def _get_token(self, page: Page) -> str:
        """获取 token"""
        try:
            textarea = page.query_selector("textarea[name='g-recaptcha-response']")
            if textarea:
                token = textarea.input_value()
                if token and len(token) > 10:
                    return token

            hidden_input = page.query_selector("input[name='g-recaptcha-response']")
            if hidden_input:
                token = hidden_input.get_attribute('value')
                if token and len(token) > 10:
                    return token
        except:
            pass
        raise Exception("failed to get token")


def solve_recaptcha(sitekey: str, url: str, headless: bool = True, timeout: int = 200,
                    proxy: Optional[str] = None) -> str:
    """
    便捷函数：解决 ReCAPTCHA v2 挑战
    """
    with RecaptchaSolver(headless=headless, proxy=proxy) as solver:
        return solver.solve(sitekey, url, timeout)


# === 主程序测试：Google 官方 demo ===
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="reCAPTCHA v2 solver - official demo test")
    parser.add_argument("--sitekey", default="6Le-wvkSAAAAAPBMRTvw0Q4Muexq9bi0DJwx_mJ-")
    parser.add_argument("--url", default="https://www.google.com/recaptcha/api2/demo")
    parser.add_argument("--headless", action="store_true", help="默认有头, 加此参数切无头")
    parser.add_argument("--timeout", type=int, default=200)
    parser.add_argument("--proxy", default=PROXY)
    args = parser.parse_args()

    print(f"🔑 Sitekey: {args.sitekey}")
    print(f"🌐 URL: {args.url}")
    print(f"🛡️ Proxy: {args.proxy}")
    print(f"🖥️ Headless: {args.headless}")
    print("⏳ 正在解决 ReCAPTCHA v2 挑战...")

    start_ts = time.time()
    try:
        token = solve_recaptcha(
            sitekey=args.sitekey,
            url=args.url,
            headless=args.headless,
            timeout=args.timeout,
            proxy=args.proxy,
        )
        dur = round(time.time() - start_ts, 1)
        print(f"\n🎉 成功! 耗时 {dur}s")
        print(f"Token len : {len(token)}")
        print(f"Token head: {token[:80]}...")
    except Exception as e:
        dur = round(time.time() - start_ts, 1)
        print(f"\n❌ 失败 ({dur}s): {e}")
        import traceback
        traceback.print_exc()
