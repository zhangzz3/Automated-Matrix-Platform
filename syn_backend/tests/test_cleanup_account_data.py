from scripts import cleanup_account_data as cleanup


def test_stale_frontend_snapshot_does_not_delete_database_cookie(tmp_path, monkeypatch):
    cookies_dir = tmp_path / "cookiesFile"
    cookies_dir.mkdir()
    linked_cookie = cookies_dir / "xiaohongshu_18426118362.json"
    orphan_cookie = cookies_dir / "xiaohongshu_orphan.json"
    linked_cookie.write_text('{"cookies": []}', encoding="utf-8")
    orphan_cookie.write_text('{"cookies": []}', encoding="utf-8")

    accounts = [
        {
            "account_id": "account_current",
            "platform": "xiaohongshu",
            "user_id": "18426118362",
            "cookie_file": linked_cookie.name,
        }
    ]
    monkeypatch.setattr(cleanup, "COOKIES_DIR", cookies_dir)
    monkeypatch.setattr(cleanup.cookie_manager, "list_flat_accounts", lambda: accounts)
    monkeypatch.setattr(cleanup, "load_frontend_accounts", lambda: {"account_old"})

    result = cleanup.cleanup_cookies_directory(set(), dry_run=False)

    assert linked_cookie.exists()
    assert not orphan_cookie.exists()
    assert result == {"total": 2, "deleted": 1, "kept": 1}
