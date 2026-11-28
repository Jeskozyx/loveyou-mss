"""
Automated tests for custom .ico configuration loading, icon path resolution,
Pillow/pystray tray icon rendering, ServiceController/TrayService wiring,
and PyWebView window icon handoff in screenshot_service.py.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from pystray._util import serialized_image

from backend import screenshot_service as svc


def _write_synthetic_ico(
    target: Path,
    rgba: tuple[int, int, int, int] = (20, 108, 67, 255),
    *,
    mode: str = "RGBA",
    sizes: list[tuple[int, int]] | None = None,
) -> Path:
    """Create a small valid synthetic .ico file on disk via Pillow."""
    target.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGBA", (64, 64), rgba)
    if mode != "RGBA":
        img = img.convert(mode)
    img.save(target, format="ICO", sizes=sizes or [(16, 16), (32, 32), (48, 48), (64, 64)])
    return target


def test_load_config_reads_custom_icon_and_preserves_it_even_for_chrome_named_app(tmp_path: Path, monkeypatch) -> None:
    cfg_file = tmp_path / "config.ini"
    cfg_file.write_text(
        "[STARTUP]\n"
        "app_name = Chrome Helper Pro\n\n"
        "[TRAY]\n"
        "notifications = false\n"
        "icon = chrome-helper-custom.ico\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(svc, "get_base_dir", lambda: str(tmp_path))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    conf = svc.load_config()
    assert conf["app_name"] == "Chrome Helper Pro"
    assert conf["tray_icon"] == "chrome-helper-custom.ico"


def test_load_config_auto_defaults_chrome_only_when_icon_is_default_or_blank(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(svc, "get_base_dir", lambda: str(tmp_path))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    # Case 1: default heart.ico with Chrome app_name -> chrome.ico
    (tmp_path / "config.ini").write_text(
        "[STARTUP]\napp_name = Google Chrome\n\n[TRAY]\nicon = heart.ico\n",
        encoding="utf-8",
    )
    assert svc.load_config()["tray_icon"] == "chrome.ico"

    # Case 2: blank [TRAY] icon with Chrome app_name -> chrome.ico
    (tmp_path / "config.ini").write_text(
        "[STARTUP]\napp_name = Google Chrome\n\n[TRAY]\nicon =\n",
        encoding="utf-8",
    )
    assert svc.load_config()["tray_icon"] == "chrome.ico"

    # Case 3: blank [TRAY] icon with non-Chrome app_name -> heart.ico
    (tmp_path / "config.ini").write_text(
        "[STARTUP]\napp_name = Regular App\n\n[TRAY]\nicon =\n",
        encoding="utf-8",
    )
    assert svc.load_config()["tray_icon"] == "heart.ico"


def test_load_config_and_find_icon_path_support_dev_onedir_and_meipass(tmp_path: Path, monkeypatch) -> None:
    # 1. PyInstaller onefile (_MEIPASS)
    meipass_dir = tmp_path / "meipass"
    meipass_dir.mkdir()
    (meipass_dir / "config.ini").write_text(
        "[STARTUP]\napp_name = Onefile App\n\n[TRAY]\nicon = onefile-custom.ico\n",
        encoding="utf-8",
    )
    meipass_ico = _write_synthetic_ico(meipass_dir / "resources" / "onefile-custom.ico", (10, 120, 200, 255))

    empty_exe_dir = tmp_path / "exe_dir"
    empty_exe_dir.mkdir()
    monkeypatch.setattr(svc, "get_base_dir", lambda: str(empty_exe_dir))
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass_dir), raising=False)

    conf_onefile = svc.load_config()
    assert conf_onefile["tray_icon"] == "onefile-custom.ico"
    assert Path(svc.find_icon_path("onefile-custom.ico")) == meipass_ico

    # 2. PyInstaller onedir (_internal fallback without _MEIPASS)
    onedir_base = tmp_path / "onedir"
    internal_dir = onedir_base / "_internal"
    internal_dir.mkdir(parents=True)
    (internal_dir / "config.ini").write_text(
        "[STARTUP]\napp_name = Onedir App\n\n[TRAY]\nicon = onedir-custom.ico\n",
        encoding="utf-8",
    )
    onedir_ico = _write_synthetic_ico(internal_dir / "resources" / "onedir-custom.ico", (180, 40, 120, 255))

    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(svc, "get_base_dir", lambda: str(onedir_base))

    conf_onedir = svc.load_config()
    assert conf_onedir["tray_icon"] == "onedir-custom.ico"
    assert Path(svc.find_icon_path("onedir-custom.ico")) == onedir_ico

    # 3. Dev mode (resources/) and directory-name collision protection
    dev_dir = tmp_path / "dev_backend"
    (dev_dir / "resources" / "not-a-file.ico").mkdir(parents=True)
    dev_ico = _write_synthetic_ico(dev_dir / "resources" / "dev-custom.ico", (30, 160, 90, 255))
    monkeypatch.setattr(svc, "get_base_dir", lambda: str(dev_dir))

    assert svc.find_icon_path("not-a-file.ico") is None
    assert Path(svc.find_icon_path("dev-custom.ico")) == dev_ico


def test_get_tray_icon_image_loads_custom_ico_detached_rgba_and_pystray_compatible(tmp_path: Path, monkeypatch) -> None:
    custom_color = (20, 108, 67, 255)
    ico_path = _write_synthetic_ico(tmp_path / "resources" / "studio-custom.ico", custom_color)
    monkeypatch.setattr(svc, "get_base_dir", lambda: str(tmp_path))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    img = svc.get_tray_icon_image("studio-custom.ico")
    assert isinstance(img, Image.Image)
    assert img.mode == "RGBA"
    assert img.getpixel((0, 0)) == custom_color

    # Verify file handle was closed immediately (critical on Windows _MEIPASS cleanup)
    os.unlink(ico_path)
    assert not ico_path.exists()

    # Verify pystray Win32 serialization succeeds with the loaded PIL Image
    with serialized_image(img, "ICO") as tmp_ico_path:
        with Image.open(tmp_ico_path) as reloaded:
            assert reloaded.size[0] >= 16
            assert reloaded.convert("RGBA").getpixel((0, 0)) == custom_color


def test_get_tray_icon_image_handles_palette_ico(tmp_path: Path, monkeypatch) -> None:
    ico_path = _write_synthetic_ico(
        tmp_path / "resources" / "palette-custom.ico",
        (0, 128, 255, 255),
        mode="P",
        sizes=[(32, 32)],
    )
    monkeypatch.setattr(svc, "get_base_dir", lambda: str(tmp_path))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    img = svc.get_tray_icon_image("palette-custom.ico")
    assert img.mode == "RGBA"
    assert img.size == (32, 32)
    os.unlink(ico_path)

    with serialized_image(img, "ICO") as tmp_ico_path:
        assert Path(tmp_ico_path).is_file()


def test_service_controller_tray_service_and_setup_tray_use_custom_icon(tmp_path: Path, monkeypatch) -> None:
    primary_color = (42, 157, 143, 255)
    override_color = (231, 111, 81, 255)
    _write_synthetic_ico(tmp_path / "resources" / "primary-custom.ico", primary_color)
    _write_synthetic_ico(tmp_path / "resources" / "override-custom.ico", override_color)

    (tmp_path / "config.ini").write_text(
        "[STARTUP]\napp_name = Custom Brand\n\n[TRAY]\nicon = primary-custom.ico\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(svc, "get_base_dir", lambda: str(tmp_path))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    conf = svc.load_config()
    controller = svc.ServiceController(conf, enable_agent=False, init_supabase=False)
    assert controller.tray_service.config["icon"] == "primary-custom.ico"

    tray_primary = svc.setup_tray(controller)
    assert tray_primary.icon.mode == "RGBA"
    assert tray_primary.icon.getpixel((0, 0)) == primary_color

    # Runtime TrayService config override passes updated icon via tray_factory -> setup_tray
    res = controller.service_manager.apply_service_config(
        "tray_service",
        {"icon": "override-custom.ico"},
        config_version=2,
    )
    assert res["ok"] is True
    tray_override = controller.tray_service._tray_factory(dict(controller.tray_service.config))
    assert tray_override.icon.getpixel((0, 0)) == override_color

    controller.stop_all_services()


def test_run_ui_window_passes_resolved_custom_ico_to_webview_start(tmp_path: Path, monkeypatch) -> None:
    ico_path = _write_synthetic_ico(tmp_path / "resources" / "window-custom.ico", (16, 185, 129, 255))
    frontend_dir = tmp_path / "frontend_src"
    frontend_dir.mkdir()
    (frontend_dir / "index.html").write_text("<html><body>OK</body></html>", encoding="utf-8")

    monkeypatch.setattr(svc, "get_base_dir", lambda: str(tmp_path))
    monkeypatch.setattr(svc, "get_frontend_dir", lambda: str(frontend_dir))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    start_calls: list[dict] = []

    with (
        patch.object(svc.webview, "create_window"),
        patch.object(svc.webview, "start", side_effect=lambda **kw: start_calls.append(kw)),
    ):
        svc.run_ui_window(
            conf={
                "app_name": "Window Icon Test",
                "table_name": "hasil_ss_test",
                "tray_icon": "window-custom.ico",
                "date_invitation_text": "SABTU, 5 DESEMBER 2026",
                "date_countdown_target": "2026-12-05T12:00:00Z",
                "tanggal_date": "2026-12-05",
            }
        )

    assert len(start_calls) == 1
    assert start_calls[0].get("gui") == "edgechromium"
    assert Path(start_calls[0].get("icon")) == ico_path


def test_dual_app_icon_and_tray_icon_are_loaded_and_routed_independently(tmp_path: Path, monkeypatch) -> None:
    app_color = (14, 116, 144, 255)
    tray_color = (217, 119, 6, 255)
    app_ico_path = _write_synthetic_ico(tmp_path / "resources" / "desktop-brand.ico", app_color)
    _write_synthetic_ico(tmp_path / "resources" / "tray-mini.ico", tray_color)

    (tmp_path / "config.ini").write_text(
        "[STARTUP]\n"
        "app_name = Dual Icon Studio\n\n"
        "[TRAY]\n"
        "notifications = false\n"
        "app_icon = desktop-brand.ico\n"
        "icon = tray-mini.ico\n",
        encoding="utf-8",
    )
    frontend_dir = tmp_path / "frontend_src"
    frontend_dir.mkdir()
    (frontend_dir / "index.html").write_text("<html><body>OK</body></html>", encoding="utf-8")

    monkeypatch.setattr(svc, "get_base_dir", lambda: str(tmp_path))
    monkeypatch.setattr(svc, "get_frontend_dir", lambda: str(frontend_dir))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    conf = svc.load_config()
    assert conf["app_icon"] == "desktop-brand.ico"
    assert conf["tray_icon"] == "tray-mini.ico"

    # System tray uses tray_icon (#2)
    controller = svc.ServiceController(conf, enable_agent=False, init_supabase=False)
    tray = svc.setup_tray(controller)
    assert tray.icon.getpixel((0, 0)) == tray_color
    controller.stop_all_services()

    # Window / Taskbar uses app_icon (#1)
    start_calls: list[dict] = []
    with (
        patch.object(svc.webview, "create_window"),
        patch.object(svc.webview, "start", side_effect=lambda **kw: start_calls.append(kw)),
    ):
        svc.run_ui_window(conf=conf)

    assert len(start_calls) == 1
    assert Path(start_calls[0].get("icon")) == app_ico_path
