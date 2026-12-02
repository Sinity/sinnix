import os
from pathlib import Path

import pytest
from PySide6.QtCore import QPointF, Qt, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine
from PySide6.QtQuick import QQuickItem, QQuickWindow
from PySide6.QtTest import QTest


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("QT_QUICK_BACKEND", "software")
    return QGuiApplication.instance() or QGuiApplication([])


def test_playback_returns_both_panes_to_their_full_contact_sheets(app):
    root = Path(os.environ.get("COMPARE_QML_DIR", Path(__file__).resolve().parents[1]))
    engine = QQmlEngine()
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(root / "ItemPane.qml")))
    assert component.isReady(), component.errorString()
    controller = QQmlComponent(engine)
    controller.setData(b"""
        import QtQuick
        QtObject {
            property bool busy: false
            signal frame_changed(string path, int pct)
            signal comment_saved(string key)
            signal changed()
            function frame(path, pct) { return ({}) }
        }
    """, QUrl())
    fake = controller.create()
    assert fake, controller.errorString()
    window = QQuickWindow()
    window.resize(1600, 1150)
    window.show()
    panes = []
    try:
        for index, side in enumerate(("left", "right")):
            pane = component.createWithInitialProperties({
                "rankController": fake, "side": side, "active": index == 0,
                "focused": False, "muted": True, "info": {
                    "key": side, "kind": "video", "aspect": 16 / 9,
                    "frames": [
                        {"pct": pct, "fraction": pct / 100, "label": f"0:{pct:02}"}
                        for pct in (5, 22, 39, 56, 73, 90)
                    ],
                },
            })
            assert pane, component.errorString()
            pane.setParentItem(window.contentItem())
            pane.setX(index * 768)
            pane.setWidth(768)
            pane.setHeight(1010)
            panes.append(pane)
        QTest.qWait(100)

        def geometry(pane):
            grid = pane.findChild(QQuickItem, "videoFrames")
            return grid.y(), grid.height(), grid.parentItem().height()

        def click(item):
            point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
            QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=point.toPoint())
            QTest.qWait(100)

        def check_tiles(pane):
            grid = pane.findChild(QQuickItem, "videoFrames")
            tiles = [child for child in grid.childItems() if child.objectName().startswith("videoFrame")]
            assert len(tiles) == 6
            for tile in tiles:
                assert tile.isVisible()
                assert 0 <= tile.x() < grid.width()
                assert 0 <= tile.y() < grid.height()
                assert tile.x() + tile.width() <= grid.width() + 0.01
                assert tile.y() + tile.height() <= grid.height() + 0.01

        for index, pane in enumerate(panes):
            other = panes[1 - index]
            original = geometry(pane)
            other_original = geometry(other)
            assert original[1] > original[2] / 2
            for _ in range(2):
                grid = pane.findChild(QQuickItem, "videoFrames")
                moments = {child.objectName(): child for child in grid.childItems()}
                click(moments["videoFrame1"])
                assert pane.property("videoVisible")
                assert geometry(pane)[1] < original[1] / 2
                click(pane.findChild(QQuickItem, "returnToFrames"))
                assert not pane.property("videoVisible")
                assert geometry(pane) == pytest.approx(original, abs=1)
                check_tiles(pane)
                assert geometry(other) == pytest.approx(other_original, abs=1)

            pane.setProperty("focused", True)
            other.setVisible(False)
            pane.setX(0)
            pane.setWidth(1480)
            pane.setHeight(1140)
            QTest.qWait(100)
            expanded = geometry(pane)
            assert expanded[1] > original[1]
            pane.jump(0.56)
            QTest.qWait(100)
            click(pane.findChild(QQuickItem, "returnToFrames"))
            assert geometry(pane) == pytest.approx(expanded, abs=1)
            check_tiles(pane)
            pane.setProperty("focused", False)
            pane.setX(index * 768)
            pane.setWidth(768)
            pane.setHeight(1010)
            other.setVisible(True)
            QTest.qWait(100)
    finally:
        window.close()
