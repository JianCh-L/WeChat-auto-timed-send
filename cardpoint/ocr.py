# -*- coding: utf-8 -*-
"""OCR 模块。

后端优先级（自动选择第一个可用的）：
  1. winrt —— Windows 内置 OCR（Windows.Media.Ocr）。离线、支持中文，
     依赖包：winrt-runtime / winrt-Windows.Media.Ocr 等（见 requirements.txt）。
  2. tesseract —— 用户自装 Tesseract-OCR（pytesseract 包装）。可选。

Windows OCR 限制：图像最大边长不超过 OcrEngine.max_image_dimension
（通常 2600px），超过时自动等比缩小，并把识别框坐标换算回原图坐标。

注意：OCR 本身有耗时（小图 30~100ms，全窗口 200~800ms），所有调用方必须
记录「截图时刻」（capture perf），用 OCR 文本时结合截图时刻做延迟补偿，
不要用「OCR 返回时刻」当作内容出现时刻。
"""
import asyncio
import io
import threading
from typing import List, Optional, Tuple

from .util import LOG, norm_text

# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


class Word:
    __slots__ = ("text", "x", "y", "w", "h")

    def __init__(self, text: str, x: float, y: float, w: float, h: float):
        self.text = text
        self.x, self.y, self.w, self.h = x, y, w, h

    @property
    def cx(self) -> float:
        return self.x + self.w / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.h / 2.0

    def __repr__(self):
        return f"<Word {self.text!r} ({self.x:.0f},{self.y:.0f} {self.w:.0f}x{self.h:.0f})>"


class Line:
    __slots__ = ("text", "words", "backend")

    def __init__(self, text: str, words: List[Word], backend: str):
        self.text = text
        self.words = words
        self.backend = backend

    @property
    def bbox(self) -> Tuple[float, float, float, float]:
        if not self.words:
            return (0.0, 0.0, 0.0, 0.0)
        x0 = min(w.x for w in self.words)
        y0 = min(w.y for w in self.words)
        x1 = max(w.x + w.w for w in self.words)
        y1 = max(w.y + w.h for w in self.words)
        return (x0, y0, x1 - x0, y1 - y0)

    @property
    def cx(self) -> float:
        x, y, w, h = self.bbox
        return x + w / 2.0

    @property
    def cy(self) -> float:
        x, y, w, h = self.bbox
        return y + h / 2.0

    def __repr__(self):
        return f"<Line {self.text!r}>"


def find_text(lines: List[Line], target: str) -> Optional[Line]:
    """在识别结果中查找包含 target 文本的行（归一化后子串匹配）。"""
    nt = norm_text(target)
    for ln in lines:
        if nt and nt in norm_text(ln.text):
            return ln
    return None


def find_any(lines: List[Line], targets: List[str]) -> Tuple[Optional[str], Optional[Line]]:
    """依次查找多个目标文本，返回 (命中的目标, 行)。"""
    for t in targets:
        ln = find_text(lines, t)
        if ln is not None:
            return t, ln
    return None, None


def _subsequence_score(target: str, s: str) -> int:
    """target 按顺序出现在 s 中的最长连续长度（OCR 漏字容错）。

    例：target='文件传输助手', s='文件传' -> 3（文/件/传 连续命中）。
    返回命中字符数；不按序返回 0。
    """
    best = 0
    i = j = 0
    cur = 0
    while i < len(target) and j < len(s):
        if target[i] == s[j]:
            cur += 1
            best = max(best, cur)
            i += 1
            j += 1
        else:
            cur = 0
            # 允许 s 中多出的字符跳过
            if target[i] in s[j + 1 :]:
                j = s.index(target[i], j + 1)
            else:
                break
    return best


def find_best_fuzzy(lines: List[Line], targets: List[str],
                    min_score: int = 2,
                    exclude: Tuple[str, ...] = ()) -> Tuple[Optional[str], Optional[Line]]:
    """模糊查找：对每个目标在所有行上打分，返回 (最佳目标, 最佳行)。

    打分规则（行级）：
      - 排除包含 exclude 任一词的行（如「搜一搜」「搜索」入口）；
      - 归一化后严格包含 -> score = len(target) + 100（最高优先，防误匹配）；
      - 否则按「最长连续命中」计分，要求 >= min_score。
    严格匹配出现多行时，取**文本最短**的行（纯联系人名比
    「搜一搜名字」「Q名字」这类入口行短，能选出真正的联系人）。
    平分时取先出现的行（自上而下）。
    """
    best_t, best_ln, best_score, best_len = None, None, 0, 10 ** 9
    for t in targets:
        nt = norm_text(t)
        if not nt:
            continue
        for ln in lines:
            s = norm_text(ln.text)
            if not s:
                continue
            if exclude and any(word in s for word in exclude):
                continue
            if nt in s:
                sc = len(nt) + 100
            else:
                sc = _subsequence_score(nt, s)
            if sc < min_score:
                continue
            if sc > best_score or (sc == best_score and len(s) < best_len):
                best_t, best_ln, best_score, best_len = t, ln, sc, len(s)
    return best_t, best_ln


# ---------------------------------------------------------------------------
# winrt Windows OCR 后端
# ---------------------------------------------------------------------------


class _WinRTBackend:
    name = "winrt"

    def __init__(self) -> None:
        from winrt.windows.media.ocr import OcrEngine  # noqa: F401
        from winrt.windows.globalization import Language  # noqa: F401

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="ocr-winrt", daemon=True)
        self._thread.start()
        self._engine = None
        self._lang = self._pick_language()
        self.max_dim = int(OcrEngine.max_image_dimension)
        # 同一引擎一次只跑一个识别（winrt 限制：并发 RecognizeAsync 会报错）
        self._lock = threading.Lock()
        LOG.info("OCR 后端: Windows 内置 OCR，语言=%s，最大边长=%dpx", self._lang, self.max_dim)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _call(self, coro, timeout: float = 20.0):
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout)

    def _pick_language(self) -> str:
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        try:
            avail = [lang.language_tag for lang in OcrEngine.available_recognizer_languages]
        except Exception:
            avail = []
        for cand in ("zh-Hans-CN", "zh-Hans", "zh-CN", "zh-Hant-TW", "en-US"):
            if not avail or cand in avail:
                # 语言包未安装时 try_create_from_language 返回 None，下面会兜底
                return cand
        # 语言标签大小写不敏感比较
        low = [a.lower() for a in avail]
        for cand in ("zh-hans-cn", "zh-hans", "zh-cn", "en-us"):
            if cand in low:
                return avail[low.index(cand)]
        return "en-US"

    def _get_engine(self):
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        if self._engine is not None:
            return self._engine
        eng = OcrEngine.try_create_from_language(Language(self._lang))
        if eng is None:
            eng = OcrEngine.try_create_from_user_profile_languages()
        if eng is None:
            eng = OcrEngine.try_create_from_language(Language("en-US"))
        if eng is None:
            raise RuntimeError("Windows OCR 引擎创建失败（可能缺少 OCR 语言包）")
        self._engine = eng
        return eng

    def _to_software_bitmap(self, png_bytes: bytes):
        from winrt.windows.graphics.imaging import BitmapDecoder
        from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

        stream = InMemoryRandomAccessStream()
        writer = DataWriter(stream)
        writer.write_bytes(png_bytes)
        writer.store_async().get()
        stream.seek(0)
        decoder = BitmapDecoder.create_async(stream).get()
        bitmap = decoder.get_software_bitmap_async().get()
        return bitmap

    async def _recognize_async(self, img, scale: float):
        from winrt.windows.media.ocr import OcrEngine

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png = buf.getvalue()

        # 在事件循环线程中执行 winrt 异步链
        def _do():
            bitmap = self._to_software_bitmap(png)
            result = self._get_engine().recognize_async(bitmap).get()
            lines = []
            for line in result.lines:
                words = []
                for w in line.words:
                    r = w.bounding_rect
                    words.append(Word(w.text, r.x / scale, r.y / scale, r.width / scale, r.height / scale))
                lines.append(Line(line.text, words, self.name))
            return lines

        return await asyncio.to_thread(_do)

    def recognize(self, img) -> List[Line]:
        """识别 PIL Image，返回 Line 列表（坐标在原图像素域）。线程安全。"""
        from PIL import Image

        scale = 1.0
        w, h = img.size
        if max(w, h) > self.max_dim:
            scale = self.max_dim / max(w, h)
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
        with self._lock:
            return self._call(self._recognize_async(img, scale))


# ---------------------------------------------------------------------------
# Tesseract 后端（可选）
# ---------------------------------------------------------------------------


class _TesseractBackend:
    name = "tesseract"

    def __init__(self, exe_path: Optional[str] = None, lang: str = "chi_sim+eng"):
        import pytesseract  # 延迟导入

        if exe_path:
            pytesseract.pytesseract.tesseract_cmd = exe_path
        self._pt = pytesseract
        self._lang = lang
        LOG.info("OCR 后端: Tesseract（%s）", exe_path or "PATH")

    def recognize(self, img) -> List[Line]:
        data = self._pt.image_to_data(img, lang=self._lang, output_type=self._pt.Output.DICT)
        lines: List[Line] = []
        n = len(data["text"])
        i = 0
        while i < n:
            if not data["text"][i].strip():
                i += 1
                continue
            words, j = [], i
            while j < n and data["text"][j].strip():
                words.append(
                    Word(
                        data["text"][j],
                        float(data["left"][j]),
                        float(data["top"][j]),
                        float(data["width"][j]),
                        float(data["height"][j]),
                    )
                )
                j += 1
            lines.append(Line("".join(w.text for w in words), words, self.name))
            i = j
        return lines


# ---------------------------------------------------------------------------
# 门面
# ---------------------------------------------------------------------------

_instances = threading.local()  # 每线程独立 OCR 实例，避免跨线程共享引擎


def create_ocr(backend: str = "auto", tesseract_exe: Optional[str] = None,
               tesseract_lang: str = "chi_sim+eng"):
    """按配置创建 OCR 实例；backend=auto 时自动探测。每线程缓存独立实例。"""
    global _instances
    if not hasattr(_instances, "cache"):
        _instances.cache = {}
    key = (backend, tesseract_exe)
    if key in _instances.cache:
        return _instances.cache[key]

    if backend == "auto":
        try:
            _instances.cache[key] = _WinRTBackend()
            return _instances.cache[key]
        except Exception as e:
            LOG.warning("Windows OCR 不可用（%s），尝试 Tesseract…", e)
            backend = "tesseract"

    if backend in ("tesseract", "auto"):
        try:
            _instances.cache[key] = _TesseractBackend(tesseract_exe, tesseract_lang)
            return _instances.cache[key]
        except Exception as e:
            LOG.warning("Tesseract OCR 不可用（%s）", e)

    raise RuntimeError("没有可用的 OCR 后端：请安装 winrt 依赖或 Tesseract")


def ocr_available() -> bool:
    try:
        create_ocr("auto")
        return True
    except Exception:
        return False


def self_test() -> None:
    """自测：生成一张含数字和大段中文的测试图并识别。"""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (900, 200), "white")
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("msyh.ttc", 48)  # 微软雅黑
    except OSError:
        font = ImageFont.load_default()
    d.text((20, 20), "23:59:58.742 测试中文消息", fill="black", font=font)
    ocr = create_ocr("auto")
    lines = ocr.recognize(img)
    for ln in lines:
        LOG.info("OCR 识别: %r @ %s", ln.text, ln.backend)
    if not lines:
        LOG.error("OCR 自测失败：无识别结果")
        return
    hit = find_any(lines, ["23:59", "测试", "中文"])
    LOG.info("OCR 文本匹配自测: %s", "通过" if hit[0] else "未通过")
    # 时钟文本解析自测（兼容全角/中点）
    from .util import parse_hhmmss_ms

    t = parse_hhmmss_ms(lines[0].text) if lines else None
    LOG.info("时钟解析自测: %r -> %s（应为 86398.742）", lines[0].text,
             f"{t:.3f}" if t is not None else "None")
    ok = hit[0] and t is not None and abs(t - 86398.742) < 1e-6
    LOG.info("OCR 自测%s通过", "已" if ok else "未")
