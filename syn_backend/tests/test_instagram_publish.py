import json
import importlib
from pathlib import Path

import pytest

from app_new.platforms.instagram import INSTAGRAM_HOME_URL
from config.conf import LOCAL_CHROME_PATH
from platforms.instagram.upload import _publish_from_page
from utils.playwright_provider import async_playwright


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_type", "asset_count", "notification", "show_notice", "post_path", "confirmation", "receipt_case"),
    [
        ("image", 1, "", False, "/p/fixture/", "你的帖子已分享。", ""),
        ("image", 1, "", False, "/p/fixture/", "处理中", ""),
        ("image", 3, "early", False, "/p/fixture/", "你的帖子已分享。", ""),
        ("image", 3, "late", False, "/p/fixture/", "你的帖子已分享。", ""),
        ("image", 3, "", False, "/p/fixture/", "处理中", "ok"),
        ("image", 3, "", False, "/p/fixture/", "处理中", "business_error"),
        ("image", 3, "", False, "/p/fixture/", "处理中", "missing_media_id"),
        ("image", 3, "", False, "/p/fixture/", "处理中", "wrong_owner"),
        ("image", 3, "", False, "/p/fixture/", "处理中", "http_error"),
        ("video", 1, "", True, "/reel/fixture/", "你的 Reels 已分享。", ""),
        ("video", 1, "", False, "/reel/fixture/", "Your reel has been shared.", ""),
    ],
)
async def test_instagram_composer_shares_once(
    tmp_path, monkeypatch, content_type, asset_count, notification, show_notice, post_path, confirmation, receipt_case,
):
    if not LOCAL_CHROME_PATH or not Path(LOCAL_CHROME_PATH).is_file():
        pytest.skip("Local Chromium required for the Instagram composer fixture")

    extension = "mp4" if content_type == "video" else "jpg"
    assets = [tmp_path / f"test-{index}.{extension}" for index in range(asset_count)]
    for asset in assets:
        asset.write_bytes(b"fixture")
    if confirmation == "处理中" and receipt_case != "ok":
        upload = importlib.import_module("platforms.instagram.upload")
        monkeypatch.setattr(upload, "PHOTO_CONFIRM_TIMEOUT_MS", 250)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=LOCAL_CHROME_PATH, headless=True)
        try:
            context = await browser.new_context()
            await context.add_cookies([
                {"url": INSTAGRAM_HOME_URL, "name": "ds_user_id", "value": "1234567"},
                {"url": INSTAGRAM_HOME_URL, "name": "sessionid", "value": "fixture"},
            ])
            await context.route("**/*", lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body="""
                    <button id="create"><svg aria-label="帖子" width="24" height="24"></svg></button>
                    <section role="dialog"></section>
                    <script>
                        const create = document.querySelector('#create');
                        const showNotification = () => {
                            const popup = document.createElement('aside');
                            popup.setAttribute('role', 'dialog');
                            popup.style.cssText = 'position:fixed;inset:0;z-index:1;background:white';
                            popup.innerHTML = '<h2>打开通知</h2><button>打开</button><button>以后再说</button>';
                            const [enable, later] = popup.querySelectorAll('button');
                            enable.onclick = () => document.body.dataset.notificationsEnabled = 'true';
                            later.onclick = () => {
                                document.body.dataset.notificationDismissed = 'true';
                                popup.remove();
                            };
                            document.body.append(popup);
                        };
                        const notificationTiming = TEST_NOTIFICATION;
                        if (notificationTiming === 'early') {
                            showNotification();
                        } else if (notificationTiming === 'late') {
                            create.style.pointerEvents = 'none';
                            setTimeout(() => {
                                showNotification();
                                create.style.pointerEvents = '';
                            }, 1000);
                        }
                        const dialog = document.querySelector('section');
                        const button = (text, onClick) => {
                            const b = document.createElement('button');
                            b.textContent = text;
                            b.onclick = onClick;
                            dialog.append(b);
                        };
                        const shared = [];
                        let picked;
                        const heading = (text) => {
                            const title = document.createElement('h2');
                            title.textContent = text;
                            dialog.append(title);
                        };
                        const edit = () => {
                            dialog.replaceChildren();
                            heading('编辑');
                            button('继续', () => {
                                dialog.replaceChildren();
                                const caption = document.createElement('div');
                                caption.contentEditable = 'true';
                                caption.setAttribute('role', 'textbox');
                                caption.setAttribute('aria-label', '添加配文...');
                                dialog.append(caption);
                                button('分享', () => {
                                    shared.push([picked, caption.textContent]);
                                    document.body.dataset.shared = JSON.stringify(shared);
                                    dialog.innerHTML =
                                        '<p>TEST_CONFIRMATION</p><a href="TEST_POST_PATH">View</a>';
                                    if (TEST_RECEIPT) {
                                        fetch('/api/v1/media/configure_sidecar/', {method: 'POST'});
                                    }
                                });
                            });
                        };
                        create.onclick = () => {
                            const input = document.createElement('input');
                            input.type = 'file';
                            input.multiple = true;
                            input.hidden = true;
                            dialog.append(input);
                            button('从电脑中选择', () => input.click());
                            input.onchange = () => {
                                picked = Array.from(input.files, file => file.name);
                                dialog.replaceChildren();
                                const crop = () => {
                                    dialog.replaceChildren();
                                    heading('裁剪');
                                    let switching = false;
                                    button('继续', () => {
                                        if (switching) {
                                            document.body.dataset.staleNext = 'true';
                                            return;
                                        }
                                        switching = true;
                                        if (picked.length > 1) {
                                            setTimeout(edit, 900);
                                        } else {
                                            edit();
                                        }
                                    });
                                };
                                if (TEST_SHOW_NOTICE) {
                                    heading('视频帖现在会以 Reels 的形式分享');
                                    button('确定', crop);
                                } else {
                                    crop();
                                }
                            };
                        };
                    </script>
                """.replace("TEST_CONFIRMATION", confirmation)
                .replace("TEST_POST_PATH", post_path)
                .replace("TEST_RECEIPT", json.dumps(receipt_case))
                .replace("TEST_NOTIFICATION", json.dumps(notification))
                .replace("TEST_SHOW_NOTICE", str(show_notice).lower()),
            ))
            if receipt_case:
                await context.route("**/api/v1/media/configure_sidecar/", lambda route: route.fulfill(
                    status=500 if receipt_case == "http_error" else 200,
                    json={
                        "status": "fail" if receipt_case == "business_error" else "ok",
                        "media": {
                            "pk": None if receipt_case == "missing_media_id" else "999999999999999999",
                            "code": "receipt_fixture",
                            "user": {"pk": "9876543" if receipt_case == "wrong_owner" else "1234567"},
                        },
                    },
                ))
            page = await context.new_page()
            result = await _publish_from_page(
                page, context, "1234567", [str(asset) for asset in assets], "测试配文", content_type=content_type,
            )
            if receipt_case == "ok":
                assert result["success"] is True
                assert result["evidence"] == {"source": "instagram_carousel_receipt", "media_id": "999999999999999999"}
                assert result["video_id"] == "receipt_fixture"
                assert result["video_url"] == "https://www.instagram.com/p/receipt_fixture/"
            elif confirmation == "处理中":
                assert result["status"] == "pending_confirmation"
                assert result["diagnostic"]["stage"] == "等待 Instagram 分享确认"
            else:
                assert result["success"] is True
                assert result["video_url"] == "https://www.instagram.com" + post_path
            assert json.loads(await page.locator("body").get_attribute("data-shared")) == [
                [[asset.name for asset in assets], "测试配文"],
            ]
            assert await page.locator("body").get_attribute("data-stale-next") is None
            assert await page.locator("body").get_attribute("data-notifications-enabled") is None
            if notification:
                assert await page.locator("body").get_attribute("data-notification-dismissed") == "true"
        finally:
            await browser.close()
