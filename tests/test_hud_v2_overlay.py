"""HUD v2 PR B: 3D hologram geometry, theme CSS, widget text (Qt-free) + offscreen overlay smoke."""

import importlib.util
import math
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import hud_config  # noqa: E402

HAS_QT = importlib.util.find_spec("PySide6") is not None


class TestHoloGeometry(unittest.TestCase):
    def test_icosahedron_shape(self):
        self.assertEqual(len(hud_config.ICOSA_VERTICES), 12)
        self.assertEqual(len(hud_config.ICOSA_EDGES), 30)
        for v in hud_config.ICOSA_VERTICES:
            self.assertAlmostEqual(math.dist(v, (0, 0, 0)), 1.0)
        degree = [0] * 12
        for i, j in hud_config.ICOSA_EDGES:
            degree[i] += 1
            degree[j] += 1
        self.assertEqual(set(degree), {5})  # every vertex touches 5 edges

    def test_rotation_keeps_length(self):
        p = hud_config.ICOSA_VERTICES[3]
        q = hud_config.rotate_point(p, 0.7, 1.9, 0.4)
        self.assertAlmostEqual(math.dist(q, (0, 0, 0)), 1.0)
        self.assertEqual(hud_config.rotate_point((1.0, 2.0, 3.0), 0, 0, 0), (1.0, 2.0, 3.0))

    def test_projection_depth_and_perspective(self):
        x, y, d = hud_config.project_point((0, 0, 0), 66, 66, 30)
        self.assertEqual((x, y, d), (66, 66, 0.5))
        near = hud_config.project_point((1, 0, 1), 0, 0, 10)
        far = hud_config.project_point((1, 0, -1), 0, 0, 10)
        self.assertGreater(near[0], far[0])  # nearer points spread wider
        self.assertEqual((near[2], far[2]), (1.0, 0.0))

    def test_orbit_ring_is_closed_unit_circle(self):
        ring = hud_config.orbit_ring(0.4, 1.1, segments=24)
        self.assertEqual(len(ring), 25)
        for p in ring:
            self.assertAlmostEqual(math.dist(p, (0, 0, 0)), 1.0)
        for a, b in zip(ring[0], ring[-1]):
            self.assertAlmostEqual(a, b)


class TestThemeCssAndWidgetText(unittest.TestCase):
    def test_theme_css_uses_tokens(self):
        theme = hud_config.validate_theme({"preset": "obsidian", "accent": "#102030", "opacity": 0.5})
        css = hud_config.theme_css(theme)
        self.assertEqual(css["accent"], "#102030")
        self.assertEqual(css["accent_soft"], "rgba(16, 32, 48, 30)")
        self.assertEqual(css["bg_top"], "rgba(11, 11, 14, 128)")  # opacity 0.5 -> alpha 128

    def test_format_system_stats(self):
        self.assertEqual(hud_config.format_system_stats({"available": False}), "시스템 상태: psutil 미설치")
        text = hud_config.format_system_stats(
            {"available": True, "cpuPercent": 12.4, "ramPercent": 48.6, "batteryPercent": None}
        )
        self.assertEqual(text, "CPU 12% · RAM 49%")
        with_battery = {"available": True, "cpuPercent": 1, "ramPercent": 2, "batteryPercent": 80}
        self.assertTrue(hud_config.format_system_stats(with_battery).endswith("배터리 80%"))

    def test_format_expense_summary(self):
        self.assertEqual(hud_config.format_expense_summary({"total": 12000, "count": 3}), "오늘 지출 12,000원 · 3건")
        self.assertEqual(hud_config.format_expense_summary({}), "오늘 지출 0원 · 0건")


@unittest.skipUnless(HAS_QT, "PySide6 not installed (runs in the Windows EXE build job)")
class TestOverlayOffscreen(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        import jarvis_overlay

        cls.ov = jarvis_overlay

    def test_holo_avatar_paints(self):
        from PySide6.QtGui import QColor, QImage, QPainter

        image = QImage(132, 132, QImage.Format_ARGB32)
        image.fill(0)
        painter = QPainter(image)
        self.ov.paint_holo_avatar(painter, 66, 66, 34, 1.3, 0.5, QColor("#22D3EE"), QColor("#34D399"))
        painter.end()
        lit = sum(1 for x in range(0, 132, 3) for y in range(0, 132, 3) if image.pixelColor(x, y).alpha() > 0)
        self.assertGreater(lit, 40)

    def test_drawer_theme_and_widgets(self):
        drawer = self.ov.SleekGlassDrawer(expense_provider=lambda: {"total": 5000, "count": 1})
        drawer.show()
        theme = hud_config.validate_theme({"preset": "stark_gold"})
        drawer.apply_theme(theme)
        self.assertIn("#FFC247", drawer.container.styleSheet())

        widgets = hud_config.validate_widgets([
            {"type": "recent_expenses", "enabled": True},
            {"type": "clock", "enabled": True},
            {"type": "system_stats", "enabled": False},
            {"type": "quick_buttons", "enabled": False},
        ])
        drawer.set_widgets(widgets)
        self.assertEqual(drawer.widget_layout.count(), 2)
        self.assertEqual(list(drawer._widget_labels), ["recent_expenses", "clock"])
        self.assertIn("5,000원", drawer._widget_labels["recent_expenses"].text())

        def broken():
            raise OSError("csv locked")

        drawer.expense_provider = broken
        drawer._widget_ticks = 0
        drawer._refresh_widgets()  # must not raise
        self.assertIn("0원", drawer._widget_labels["recent_expenses"].text())
        drawer.set_widgets([])
        self.assertFalse(drawer._widget_timer.isActive())
        drawer.close()

    def test_settings_dialog_hud_roundtrip(self):
        hud = hud_config.validate_hud_config({"avatarMode": "3d_holo", "theme": {"preset": "emerald"}})
        dlg = self.ov.SettingsDialog({}, hud=hud)
        self.assertEqual(dlg.tabs.count(), 2)
        self.assertEqual(hud_config.validate_hud_config(dlg.get_hud_values()), hud)

        dlg.widget_list.setCurrentRow(0)
        dlg._move_widget(1)  # clock moves below system_stats
        dlg.widget_list.item(0).setCheckState(self.ov.Qt.Unchecked)
        dlg.preset_combo.setCurrentIndex(dlg.preset_combo.findData("obsidian"))
        values = hud_config.validate_hud_config(dlg.get_hud_values())
        self.assertEqual([w["type"] for w in values["widgets"]][:2], ["system_stats", "clock"])
        self.assertFalse(values["widgets"][0]["enabled"])
        self.assertEqual(values["theme"]["accent"], hud_config.THEME_PRESETS["obsidian"]["accent"])
        dlg.close()


if __name__ == "__main__":
    unittest.main()
