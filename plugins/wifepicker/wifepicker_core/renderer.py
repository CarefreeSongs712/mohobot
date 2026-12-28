"""HTML→PNG 渲染 — 基于 Playwright(生产需安装 playwright + chromium)。

未安装 playwright/chromium 或渲染失败时返回 False, 调用方降级为文本输出。
浏览器实例进程内复用(单例), 渲染互不干扰用异步锁串行。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urlsplit

from loguru import logger

_browser = None
_playwright_instance = None
_launch_lock: asyncio.Lock | None = None

# 头像等外网图片加载等待时间(ms)
IMAGE_WAIT_MS = 4000
# 渲染必须有总时限，避免页面脚本/网络请求永久阻塞命令处理。
RENDER_TIMEOUT_S = 30.0
NAVIGATION_TIMEOUT_MS = 10_000
SCREENSHOT_TIMEOUT_MS = 10_000
PAGE_CLOSE_TIMEOUT_S = 2.0
# The page itself starts at about:blank; embedded assets may use data/blob URLs.
# file: is deliberately excluded because this renderer has no local-file need and
# allowing it would let future template changes turn Chromium into a local reader.
_ALLOWED_LOCAL_SCHEMES = {"about", "blob", "data"}
_AVATAR_HOST = "q4.qlogo.cn"


def _is_allowed_resource_url(url: str) -> bool:
    """判断浏览器资源请求是否属于渲染所需的最小白名单。

    HTML 是在本地生成的，只有本地文档 scheme 和固定头像源需要访问网络。
    对头像源也只允许 HTTPS、精确主机名和默认 HTTPS 端口，避免凭据、重定向
    或相似域名绕过白名单。
    """
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme in _ALLOWED_LOCAL_SCHEMES:
            return True
        if scheme != "https" or "@" in parsed.netloc:
            return False
        return parsed.hostname is not None and parsed.hostname.lower() == _AVATAR_HOST and (
            parsed.port in (None, 443)
        )
    except (TypeError, ValueError):
        return False


async def _route_request(route) -> None:
    """只放行本地资源与必要头像，并拒绝头像请求的跨目标重定向。"""
    url = route.request.url
    try:
        parsed = urlsplit(url)
        if parsed.scheme.lower() in _ALLOWED_LOCAL_SCHEMES:
            await route.continue_()
            return
        if not _is_allowed_resource_url(url):
            await route.abort()
            return

        # route.continue_() 放行后，Chromium 会直接跟随 3xx 且不会再次触发路由。
        # 远端资源因此只获取一跳；任何重定向都失败关闭，避免跳往其他主机、
        # 非 443 端口或明文 HTTP。非重定向响应再原样交回页面。
        response = await route.fetch(max_redirects=0)
        response_url = getattr(response, "url", "")
        if 300 <= response.status < 400 or not _is_allowed_resource_url(response_url):
            await route.abort()
            return
        await route.fulfill(response=response)
    except Exception as e:
        logger.warning(f"渲染资源请求被中止({url}): {e}")
        await route.abort()


def available() -> bool:
    """playwright + chromium 是否可用。"""
    try:
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


async def _get_browser():
    """惰性启动 chromium(带锁, 避免并发重复启动)。"""
    global _browser, _playwright_instance, _launch_lock
    if _browser is not None:
        return _browser
    if _launch_lock is None:
        _launch_lock = asyncio.Lock()
    async with _launch_lock:
        if _browser is not None:
            return _browser
        try:
            from playwright.async_api import async_playwright
        except ImportError as e:
            logger.warning(f"Playwright 未安装, 关系图/排行降级为文本: {e}")
            return None
        try:
            _playwright_instance = await async_playwright().start()
            _browser = await _playwright_instance.chromium.launch(
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
            )
            logger.info("Playwright chromium 已启动(关系图渲染)")
        except Exception as e:
            logger.error(f"chromium 启动失败, 关系图/排行降级为文本: {e}")
            _browser = None
    return _browser


async def render_png(
    html_content: str,
    output_path: str | Path,
    *,
    width: int,
    height: int,
    wait_ms: int = IMAGE_WAIT_MS,
    wait_js: str | None = None,
    wait_js_timeout_ms: int = 20000,
) -> bool:
    """渲染 HTML 到 PNG 文件。失败返回 False。

    wait_js: 可选 JS 表达式, 等到其返回 true 再截图
    (如关系图布局稳定并冻结后的标记, 避免截到布局漂移中的画面)。
    """
    page = None
    try:
        async with asyncio.timeout(RENDER_TIMEOUT_S):
            browser = await _get_browser()
            if browser is None:
                return False
            page = await browser.new_page(viewport={"width": width, "height": height})
            await page.route("**/*", _route_request)
            await page.set_content(
                html_content,
                wait_until="load",
                timeout=NAVIGATION_TIMEOUT_MS,
            )
            if wait_js:
                await page.wait_for_function(wait_js, timeout=wait_js_timeout_ms)
            else:
                # 等待头像等外网图片加载 + 布局稳定
                await page.wait_for_timeout(wait_ms)
            await page.screenshot(
                path=str(Path(output_path)),
                full_page=False,
                clip={"x": 0, "y": 0, "width": width, "height": height},
                timeout=SCREENSHOT_TIMEOUT_MS,
            )
            return True
    except TimeoutError:
        logger.error(f"HTML 渲染超时({RENDER_TIMEOUT_S:.0f}s)")
        return False
    except Exception as e:
        logger.error(f"HTML 渲染失败: {e}")
        return False
    finally:
        if page is not None:
            try:
                await asyncio.wait_for(page.close(), timeout=PAGE_CLOSE_TIMEOUT_S)
            except Exception:
                pass


async def shutdown() -> None:
    """关闭浏览器(进程退出时)。"""
    global _browser, _playwright_instance
    if _browser is not None:
        try:
            await _browser.close()
        except Exception:
            pass
        _browser = None
    if _playwright_instance is not None:
        try:
            await _playwright_instance.stop()
        except Exception:
            pass
        _playwright_instance = None
