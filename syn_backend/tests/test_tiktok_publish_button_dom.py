import asyncio

from uploader.tk_uploader.main_chrome import TiktokVideo


class _Mouse:
    def __init__(self):
        self.clicks = []

    async def move(self, x, y):
        return None

    async def click(self, x, y):
        self.clicks.append((x, y))


class _Page:
    viewport_size = {"width": 1920, "height": 1080}

    def __init__(self, candidate_x):
        self.candidate_x = candidate_x
        self.mouse = _Mouse()
        self.searches = []

    async def evaluate(self, script, search):
        self.searches.append(search)
        if search["min_x"] <= self.candidate_x <= search["max_x"]:
            return {"x": self.candidate_x, "y": 992, "text": "发布"}
        return False

    async def wait_for_timeout(self, _milliseconds):
        return None


def test_publish_button_bounds_match_current_tiktok_studio_columns():
    bounds = TiktokVideo.get_publish_button_horizontal_bounds(1920)

    assert bounds["min_x"] > 198
    assert bounds["min_x"] < 585 < bounds["max_x"]
    assert bounds["max_x"] < 1510


def test_immediate_publish_accepts_button_in_main_editor_column(monkeypatch):
    uploader = object.__new__(TiktokVideo)
    uploader.publish_date = 0
    page = _Page(candidate_x=585)

    async def _save_debug_screenshot(_page, _name):
        return None

    monkeypatch.setattr(uploader, "save_debug_screenshot", _save_debug_screenshot)

    assert asyncio.run(uploader.click_primary_publish_button(page)) is True
    assert page.mouse.clicks == [(585, 992)]
    assert page.searches[0]["names"] == ["发布", "Post", "Publish"]


def test_immediate_publish_rejects_sidebar_candidate(monkeypatch):
    uploader = object.__new__(TiktokVideo)
    uploader.publish_date = 0
    page = _Page(candidate_x=100)

    async def _save_debug_screenshot(_page, _name):
        return None

    monkeypatch.setattr(uploader, "save_debug_screenshot", _save_debug_screenshot)

    assert asyncio.run(uploader.click_primary_publish_button(page)) is False
    assert page.mouse.clicks == []
