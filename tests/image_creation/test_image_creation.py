"""Use the real task runner and H3 API graph with an isolated in-memory HTTP server."""
import asyncio
import json
import os

import httpx
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import (
    QBuffer,
    QIODevice,
    QMimeData,
    QPoint,
    QPointF,
    QSettings,
    Qt,
    QUrl,
)
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QImage, QPixmap, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QLabel,
    QMessageBox,
    QPushButton,
)

from core.common.cancellation import CancelToken, GenerationCancelled
from core.gui.main_window import MainWindow
from core.gui.pages.image_creation import workspace
from core.gui.pages.image_creation.viewer import ImageViewer
from core.image_creation import workflow
from core.image_creation.service import (
    DEFAULT_URL,
    ImageService,
    Inputs,
    Job,
    Picture,
    address,
)


def png(color):
    image = QImage(320, 180, QImage.Format_RGB32)
    image.fill(color)
    data = QBuffer()
    data.open(QIODevice.WriteOnly)
    assert image.save(data, "PNG")
    return bytes(data.data())


class Server:
    def __init__(self):
        self.calls = []
        self.submissions = []
        self.uploads = []
        self.results = [png(0x2244FF), png(0xFF2244), png(0x112233)]
        self.nodes = {n["class_type"]: {"input": {}} for n in
                      workflow.build("test", "1:1", 4, 1, ["base.png"]).values()}
        self.drop = self.broken = self.offline = False
        self.cancel = None
        self.service = ImageService(httpx.MockTransport(self.http))

    def http(self, request):
        path = request.url.path
        self.calls.append(path)
        if self.offline:
            raise httpx.ConnectError("offline")
        if path == "/system_stats":
            return httpx.Response(200, json={"system": {}})
        if path == "/object_info":
            return httpx.Response(200, json=self.nodes)
        if path == "/upload/image":
            self.uploads.append(request.content)
            return httpx.Response(200, json={"name": f"copy{len(self.uploads)}.png",
                                           "subfolder": "image_creation", "type": "input"})
        if path == "/prompt":
            self.submissions.append(json.loads(request.content))
            if self.drop:
                raise httpx.ReadTimeout("lost")
            if self.cancel:
                self.cancel.cancel()
            return httpx.Response(200, json={"prompt_id": str(len(self.submissions))})
        if path == "/queue":
            return httpx.Response(200, json={"queue_running": [], "queue_pending": [
                [0, "1", {}, self.submissions[0]["extra_data"]]]})
        if path == "/history":
            return httpx.Response(200, json={})
        if path.startswith("/history/"):
            key = path.split("/")[-1]
            return httpx.Response(200, json={key: {
                "status": {"completed": True, "status_str": "success"},
                "outputs": {"34": {"images": [{"filename": key+".png", "type": "output"}]},
                            "19": {"images": [{"filename": "wrong.png"}]}}}})
        if path == "/view":
            num = int(request.url.params["filename"].split(".")[0])
            return httpx.Response(200, content=b"bad data" if self.broken else self.results[num-1])
        raise AssertionError(path)


def test_template_and_mapping():
    graph = workflow.build("文字生成", "9:16", 4, 8, [])
    assert not any(n["class_type"] == "LoadImage" for n in graph.values())
    assert graph["30"]["inputs"]["vae"] == ["3", 0]
    assert graph["61"]["inputs"]["value"] == "文字生成"
    assert graph["37"]["inputs"]["steps"] == 6
    assert graph["38"]["class_type"] == "SamplerLCM"
    assert graph["24"]["inputs"]["aspect_ratio"].startswith("9:16 ")
    assert graph["35"]["inputs"]["noise_seed"] == 8
    names = [str(i)+".png" for i in range(10)]
    graph = workflow.build("<Picture 10>", "3:4", 16, 0, names)
    assert graph["24"]["inputs"]["megapixels"] == 16
    for i, name in enumerate(names, 1):
        source = graph["30"]["inputs"][f"images.image_{i}"][0]
        assert graph[source]["inputs"]["image"] == name
    for prompt, pictures in [(" ", []), ("<Picture 1>", []), ("<Picture 2>", names[:1]),
                             ("ok", names+["another.png"])]:
        with pytest.raises(ValueError):
            workflow.build(prompt, "16:9", 4, 42, pictures)
    for value in ("", "https://a:b@host", "file:///test", "http://host?secret=x"):
        with pytest.raises(ValueError):
            address(value)


def test_check_never_submits():
    server = Server()
    asyncio.run(server.service.check(DEFAULT_URL))
    server.nodes["UNETLoader"]["input"] = {"required": {"unet_name": [["other"], {}]}}
    with pytest.raises(ValueError, match="缺少模型"):
        asyncio.run(server.service.check(DEFAULT_URL))
    del server.nodes["VAEDecode"]
    with pytest.raises(ValueError, match="缺少节点"):
        asyncio.run(server.service.check(DEFAULT_URL))
    server.offline = True
    with pytest.raises(httpx.ConnectError):
        asyncio.run(server.service.check(DEFAULT_URL))
    assert not server.uploads and not server.submissions


@pytest.mark.parametrize("failure", ["lost", "cancel", "download"])
def test_recovery_without_duplicate_generation(failure):
    server = Server()
    token = CancelToken()
    job = Job(DEFAULT_URL, Inputs("test", "16:9", 4, 77))
    server.drop = failure == "lost"
    server.broken = failure == "download"
    if failure == "cancel":
        server.cancel = token
    with pytest.raises({"lost": httpx.ReadTimeout, "cancel": GenerationCancelled,
                        "download": ValueError}[failure]):
        asyncio.run(server.service.run(job, token, lambda _: None))
    assert job.recoverable
    server.broken = False
    server.calls.clear()
    result = asyncio.run(server.service.run(job, CancelToken(), lambda _: None, resume=True))
    assert result.data == server.results[0]
    assert not job.recoverable
    assert len(server.submissions) == 1
    if failure == "download":
        assert server.calls == ["/view"]
    with pytest.raises(ValueError):
        asyncio.run(server.service.run(job, CancelToken(), lambda _: None))


@pytest.fixture
def studio(tmp_path, monkeypatch):
    from core.gui.pages.novel import revision_panel

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(revision_panel, "update_index", lambda *_: "ok")
    monkeypatch.setattr(workspace, "QSettings",
                        lambda *_: QSettings(str(tmp_path / "test.ini"), QSettings.IniFormat))
    window = MainWindow()
    window.novel.parameters_page.load(str(tmp_path / "novel"))
    window.navigation.setCurrentIndex(2)
    assert window.current is window.image and window.video is None
    assert not any(x.text() == "NovelWriter" for x in window.findChildren(QLabel))
    server = Server()
    window.image.service = server.service
    yield window.image, server
    window.deleteLater()
    app.processEvents()


def wait(page):
    for _ in range(500):
        QTest.qWait(10)
        if not page.busy:
            return
    pytest.fail("task did not finish")


def test_generate_edit_continue_and_save_selected(studio, tmp_path, monkeypatch):
    page, server = studio
    page.description.setPlainText("蓝伞")
    page.run_button.click()
    page.host.navigation.setCurrentIndex(0)
    assert page.host.current is page
    assert page.host.navigation.currentIndex() == 2
    assert not page.host.status._stop.isHidden()
    assert not page.host.novel.revision_panel._index_timer.isActive()
    wait(page)
    assert page.selected.result.data == server.results[0]
    for i, text in enumerate(["红伞", "夜景"]):
        page.use.click()
        assert page.base.data == server.results[i]
        page.instruction.setPlainText(text)
        page.run_button.click()
        wait(page)
        assert server.results[i] in server.uploads[i]
        graph = server.submissions[i+1]["prompt"]
        assert graph["41"]["inputs"]["image"] == f"image_creation/copy{i+1}.png"
        assert graph["61"]["inputs"]["value"] == text
        assert page.selected.result.data == server.results[i+1]
    page.use.click()
    page.history.setCurrentRow(1)
    assert page.base.data == server.results[2]
    page.compare.click()
    assert not page.preview.original.isNull()
    dest = tmp_path / "saved.png"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(dest), ""))
    page.save.click()
    assert dest.read_bytes() == server.results[1]
    assert len(server.submissions) == 3
    page.host.open_feature("novel")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Cancel)
    assert not page.host.close()
    page.host.open_feature("image")
    assert page.history.count() == 3 and page.host.video is None


def input_button(page, number, name):
    row, col = divmod(number - 1, 3)
    widget = page.images.grid.itemAtPosition(row, col).widget()
    if widget.objectName() == name:
        return widget
    return widget.findChild(QPushButton, name)


def local_files(tmp_path, images):
    files = []
    for i, data in enumerate(images):
        path = tmp_path / f"图片 {i}.png"
        path.write_bytes(data)
        files.append(str(path))
    return files


def test_local_inputs_and_reference_order(studio, tmp_path, monkeypatch):
    page, server = studio
    page.edit.click()
    files = local_files(tmp_path, server.results)
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *_: (files[:1], ""))
    input_button(page, 1, "PictureAdd").click()
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *_: (files[1:], ""))
    input_button(page, 2, "PictureAdd").click()
    assert [input_button(page, n, "PictureLink").text() for n in (1, 2, 3)] == [
        "picture1", "picture2", "picture3"
    ]
    page.instruction.setPlainText("参考 <Picture 2>")
    input_button(page, 2, "PictureRemove").click()
    assert input_button(page, 2, "PictureLink").text() == "picture2"
    assert page.preview.image.isNull() and not page.zoom.isEnabled()
    assert not page.version.text() and not page.info.text()
    assert page.renumbered and page.refs[0].data == server.results[-1]
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.No)
    page.run_button.click()
    assert not server.calls
    input_button(page, 1, "PictureRemove").click()
    assert page.base is None and len(page.refs) == 1
    assert input_button(page, 1, "PictureAdd")
    page.run_button.click()
    assert not server.calls and (tmp_path / "图片 0.png").read_bytes() == server.results[0]


@pytest.fixture
def viewers(monkeypatch):
    opened = []

    def show_hidden(dialog):
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        dialog.resize(820, 600)
        dialog.show()
        opened.append(dialog)

    monkeypatch.setattr(ImageViewer, "showFullScreen", show_hidden)
    return opened


def test_input_viewer_does_not_create_result(studio, tmp_path, viewers):
    page, server = studio
    page.add_pictures(local_files(tmp_path, server.results[:1]))
    assert not viewers and not page.history.count() and not page.zoom.isEnabled()
    input_button(page, 1, "PictureThumbnail").click()
    assert viewers[-1].windowTitle() == "底图 · picture1"
    viewers[-1].close_button.click()
    assert not viewers[-1].isVisible()
    assert page.preview.image.isNull() and not page.save.isEnabled()
    assert page.selected is None and not server.calls


def test_preview_and_insert_are_separate(studio, tmp_path, viewers):
    page, server = studio
    page.description.setPlainText("文字生成")
    page.start()
    wait(page)
    selected = page.selected
    files = local_files(tmp_path, server.results)
    page.add_pictures(files)
    assert page.selected is selected and not viewers
    page.instruction.setPlainText("把改成红色")
    cursor = page.instruction.textCursor()
    cursor.setPosition(1)
    page.instruction.setTextCursor(cursor)
    QTest.mouseClick(input_button(page, 2, "PictureThumbnail"), Qt.LeftButton)
    dialog = viewers[-1]
    assert dialog.windowTitle() == "参考图 · picture2"
    assert dialog.canvas.image.toImage().pixel(0, 0) == QImage.fromData(server.results[1]).pixel(0, 0)
    QTest.keyClick(dialog, Qt.Key_Escape)
    assert not dialog.isVisible()
    assert page.preview.image.toImage().pixel(0, 0) == QImage.fromData(server.results[0]).pixel(0, 0)
    assert page.instruction.toPlainText() == "把改成红色" and page.version.text() == "V01"
    assert page.base.data == server.results[0] and page.save.isEnabled()
    QTest.mouseClick(input_button(page, 1, "PictureLink"), Qt.LeftButton)
    assert page.instruction.toPlainText() == "把<Picture 1>改成红色"
    assert page.instruction.textCursor().position() == len("把<Picture 1>")
    assert len(viewers) == 1
    input_button(page, 2, "PictureRemove").click()
    page.add_pictures(files[2:], replace_base=True)
    assert page.version.text() == "V01" and page.selected is selected
    page.zoom.click()
    assert viewers[-1].windowTitle() == "生成结果 · V01"
    viewers[-1].close()
    assert page.save.isEnabled() and len(server.submissions) == 1


def test_viewer_preserves_comparison_and_save_target(studio, tmp_path, viewers, monkeypatch):
    page, server = studio
    files = local_files(tmp_path, server.results)
    page.add_pictures(files[1:])
    page.instruction.setPlainText("修改背景")
    page.start()
    wait(page)
    page.compare.click()
    page.preview.fraction = 0.35
    page.add_pictures(files[2:], replace_base=True)
    input_button(page, 1, "PictureThumbnail").click()
    viewers[-1].close()
    assert page.compare.isChecked() and page.preview.fraction == 0.35
    assert page.preview.original.toImage().pixel(0, 0) == QImage.fromData(server.results[1]).pixel(0, 0)
    QTest.mouseDClick(page.preview, Qt.LeftButton)
    assert viewers[-1].windowTitle() == "生成结果 · V01"
    viewers[-1].close()
    dest = tmp_path / "export.png"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(dest), ""))
    page.save.click()
    assert dest.read_bytes() == server.results[0]


def test_image_viewer_fit_zoom_and_drag(studio, viewers):
    page, _ = studio
    image = QPixmap(2400, 1800)
    image.fill(Qt.blue)
    viewer = ImageViewer(page, image, "底图", "picture1")
    viewer.showFullScreen()
    canvas = viewer.canvas
    assert canvas.fitting and canvas.zoom < 1
    assert canvas.width() >= canvas.image_rect().width()
    assert canvas.height() >= canvas.image_rect().height()
    QTest.mouseDClick(canvas, Qt.LeftButton)
    assert canvas.zoom == 1 and viewer.percent.text() == "100%"
    assert canvas.image_rect().width() * canvas.devicePixelRatioF() == pytest.approx(image.width())
    anchor = QPoint(250, 190)
    before = canvas.image_rect()
    event = QWheelEvent(QPointF(anchor), QPointF(anchor), QPoint(), QPoint(0, 120),
                        Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
    QApplication.sendEvent(canvas, event)
    after = canvas.image_rect()
    assert canvas.zoom == 1.25
    assert (anchor.x()-before.x()) / before.width() == pytest.approx(
        (anchor.x()-after.x()) / after.width())
    QTest.mousePress(canvas, Qt.LeftButton, pos=anchor)
    QTest.mouseMove(canvas, anchor + QPoint(30, 20))
    QTest.mouseRelease(canvas, Qt.LeftButton, pos=anchor + QPoint(30, 20))
    assert canvas.image_rect().x() == pytest.approx(after.x() + 30)
    QTest.mouseDClick(canvas, Qt.LeftButton)
    assert canvas.fitting and canvas.offset.isNull()
    viewer.actual.click()
    viewer.plus.click()
    assert viewer.percent.text() == "125%"
    viewer.minus.click()
    assert viewer.percent.text() == "100%"
    viewer.fit_button.click()
    assert canvas.fitting
    viewer.close()


def drop_urls(page, urls):
    data = QMimeData()
    data.setUrls(urls)
    args = (Qt.CopyAction, data, Qt.LeftButton, Qt.NoModifier)
    enter = QDragEnterEvent(QPoint(10, 10), *args)
    QApplication.sendEvent(page.images, enter)
    if not enter.isAccepted():
        return False
    drop = QDropEvent(QPointF(10, 10), *args)
    QApplication.sendEvent(page.images, drop)
    return drop.isAccepted()


def test_drop_inputs_and_limits(studio, tmp_path):
    page, server = studio
    page.edit.click()
    page.host.setAttribute(Qt.WA_DontShowOnScreen)
    page.host.show()
    QApplication.processEvents()
    files = local_files(tmp_path, server.results)
    urls = [QUrl.fromLocalFile(p) for p in files]
    assert not drop_urls(page, [QUrl("https://example.com/photo.png")])
    assert drop_urls(page, urls[:2])
    assert page.preview.image.isNull() and page.selected is None
    assert page.base.data == server.results[0] and page.refs[0].data == server.results[1]
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"bad")
    drop_urls(page, [urls[0], QUrl.fromLocalFile(str(bad))])
    assert len(page.refs) == 1
    drop_urls(page, urls * 3)
    assert len(page.refs) == 1
    assert drop_urls(page, urls[2:] * 8)
    assert "10 / 10" in page.count.text() and page.images.grid.count() == 10
    input_button(page, 10, "PictureLink").click()
    assert page.instruction.toPlainText() == "<Picture 10>"
    input_button(page, 1, "PictureRemove").click()
    assert page.base is None and "9 / 10" in page.count.text()
    assert drop_urls(page, urls[:1])
    assert page.base.data == server.results[0] and len(page.refs) == 9
    assert not server.calls


def test_retrieve_after_failed_download(studio):
    page, server = studio
    server.broken = True
    page.description.setPlainText("生成")
    page.start()
    wait(page)
    assert page.pending and page.query.text() == "重新取回"
    server.broken = False
    page.query.click()
    wait(page)
    assert not page.pending and len(server.submissions) == 1 and page.selected.result


def test_configuration_probe_and_isolation(studio, monkeypatch):
    page, server = studio
    page.description.setPlainText("保留输入")

    def check(dialog):
        dialog.url.setText("http://localhost:8189/")
        dialog.check.click()
        wait(dialog.runner)
        assert dialog.checked == "http://localhost:8189"
        return workspace.QDialog.Accepted

    monkeypatch.setattr(workspace.ConfigDialog, "exec", check)
    page.config.click()
    assert page.settings.value("comfy_url") == "http://localhost:8189"
    assert page.host.video is None
    assert page.description.toPlainText() == "保留输入"
    assert server.calls == ["/system_stats", "/object_info"]


def test_failed_save_retains_result_and_never_regenerates(studio, tmp_path, monkeypatch):
    page, server = studio
    page.description.setPlainText("保留结果")
    page.start()
    wait(page)
    dest = tmp_path / "missing" / "file.png"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(dest), ""))
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: QMessageBox.Ok)
    assert not page.save_result(page.selected)
    assert page.selected.saved is None and not dest.exists()
    dest.parent.mkdir()
    assert page.save_result(page.selected)
    assert dest.read_bytes() == server.results[0] and len(server.submissions) == 1


def test_delete_unsaved_record_keeps_current_base_and_clears_last_result(studio, monkeypatch):
    page, server = studio
    assert not page.delete_button.isEnabled()
    page.description.setPlainText("底图")
    page.start()
    wait(page)
    original = page.selected
    page.use.click()
    page.instruction.setPlainText("保留底图")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.No)
    page.delete_button.click()
    assert page.selected is original and page.history.count() == 1
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    calls = list(server.calls)
    page.delete_button.click()
    assert server.calls == calls
    assert page.base is original.result and page.instruction.toPlainText() == "保留底图"
    assert not page.results and page.last is None and page.selected is None
    assert page.can_close() and page.history.count() == 0 and page.total.text() == "0"
    assert page.preview.image.isNull() and not page.version.text() and not page.info.text()
    assert all(not b.isEnabled() for b in (
        page.delete_button, page.use, page.save, page.zoom, page.compare, page.parameters
    ))
    page.start()
    wait(page)
    assert page.version.text() == "V02" and server.results[0] in server.uploads[0]


def test_delete_saved_record_preserves_png_and_version_numbers(studio, tmp_path, monkeypatch, viewers):
    page, server = studio
    page.description.setPlainText("第一张")
    page.start()
    wait(page)
    page.use.click()
    page.instruction.setPlainText("改图")
    page.start()
    assert not page.delete_button.isEnabled()
    wait(page)
    second = page.selected
    dest = tmp_path / "saved.png"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(dest), ""))
    page.save.click()
    page.start()
    wait(page)
    page.history.setCurrentRow(1)
    assert page.selected is second and page.version.text() == "V02"
    page.delete_button.click()
    assert dest.read_bytes() == server.results[1]
    assert page.total.text() == "2" and page.version.text() == "V01"
    assert page.selected.result.data == server.results[0]
    page.history.setCurrentRow(0)
    page.compare.click()
    page.compare.click()
    assert page.version.text() == "V03" and page.selected.result.data == server.results[2]
    page.zoom.click()
    assert viewers[-1].windowTitle() == "生成结果 · V03"
    viewers[-1].close()
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    page.history.setCurrentRow(1)
    page.delete_button.click()
    assert page.selected.result.data == server.results[2] and page.version.text() == "V03"
    assert page.selected.inputs.pictures[0].data == server.results[0]


def test_seed_stays_fixed_until_random_is_enabled(studio, monkeypatch):
    page, server = studio
    assert not page.random.isChecked() and page.seed.isEnabled() and page.shuffle.isEnabled()
    initial = int(page.seed.text())
    values = iter([101, 202, 303])
    monkeypatch.setattr(workspace.secrets, "randbits", lambda bits: next(values))
    page.description.setPlainText("生成")
    page.start()
    wait(page)
    page.use.click()
    page.instruction.setPlainText("修改")
    page.start()
    wait(page)
    page.shuffle.click()
    assert page.seed.text() == "101" and not page.random.isChecked()
    page.random.click()
    assert not page.seed.isEnabled() and not page.shuffle.isEnabled()
    page.start()
    wait(page)
    page.random.click()
    assert page.seed.text() == "202" and page.shuffle.isEnabled()
    assert [s["prompt"]["35"]["inputs"]["noise_seed"] for s in server.submissions] == [
        initial, initial, 202
    ]


def test_multi_picture_submission_in_input_order(studio):
    page, server = studio
    a, b, c = [Picture.read(f"{i}.png", data) for i, data in enumerate(server.results)]
    page.base, page.refs = a, [b, c]
    page.set_mode(True)
    page.instruction.setPlainText("修改 <Picture 1>，使用 <Picture 2> 和 <Picture 3>")
    page.seed.setText("234")
    page.high.click()
    page.start()
    wait(page)
    assert len(server.uploads) == 3
    for upload, picture in zip(server.uploads, (a, b, c)):
        assert picture.data in upload
    assert page.selected.inputs.pictures == (a, b, c)
    assert page.selected.inputs.seed == 234 and page.selected.inputs.mp == 16
    page.generate.click()
    page.description.setPlainText("仅文字")
    page.start()
    wait(page)
    assert len(server.uploads) == 3 and not page.selected.inputs.pictures
