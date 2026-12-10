"""Guards on the add-on start script (run.sh).

The production container is the ONLY place where some environment
contracts must hold; unit tests cannot execute run.sh, so these tests
pin the contract textually (same approach as test_frontend_static.py).
"""

from pathlib import Path

RUN_SH = Path(__file__).resolve().parent.parent / "run.sh"


class TestRunShContracts:
    def test_exports_slideshow_scan_flag(self):
        """The hourly photo rescan (app/main.py: periodic_photo_scan) only
        runs with SLIDESHOW_SCAN=1 — production must set it, otherwise new
        photos never enter the slideshow index without a manual rescan."""
        content = RUN_SH.read_text(encoding="utf-8")
        assert "export SLIDESHOW_SCAN=1" in content

    def test_exports_groundwater_refresh_flag(self):
        """The daily groundwater station refresh (app/sync.py) only runs with
        GROUNDWATER_REFRESH=1 — production must set it, otherwise the station
        list is only ever refreshed when someone opens the view."""
        content = RUN_SH.read_text(encoding="utf-8")
        assert "export GROUNDWATER_REFRESH=1" in content

    def test_exports_darts_tips_flag(self):
        """The darts tip loop (app/main.py: periodic_darts_tips) only runs with
        DARTS_TIPS=1 — without it no match is ever analysed or pushed."""
        content = RUN_SH.read_text(encoding="utf-8")
        assert "export DARTS_TIPS=1" in content
