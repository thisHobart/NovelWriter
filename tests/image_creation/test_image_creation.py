"""Use the real task runner and H3 API graph with an isolated in-memory HTTP server."""
import asyncio
import json
import os

import httpx
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QBuffer, QIODevice, QSettings
from PySide6.QtGui import QImage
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


def test_local_inputs_and_reference_order(studio, tmp_path, monkeypatch):
    page, server = studio
    page.edit.click()
    assert [button.text() for button in page.image_inputs.findChildren(QPushButton)] == [
        "选择底图", "移除"
    ]
    source = tmp_path / "blue.png"
    source.write_bytes(server.results[0])
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(source), ""))
    page.add.click()
    assert page.add.text() == "添加参考图"
    files = []
    for i, data in enumerate(server.results[1:]):
        path = tmp_path / f"ref{i}.png"
        path.write_bytes(data)
        files.append(str(path))
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *_: (files, ""))
    page.add.click()
    assert [page.images.item(i).text() for i in range(page.images.count())] == [
        "picture1", "picture2", "picture3"
    ]
    page.instruction.setPlainText("参考 <Picture 2>")
    page.images.setCurrentRow(1)
    page.remove.click()
    assert page.images.count() == 2 and page.images.item(1).text() == "picture2"
    assert page.renumbered and page.refs[0].data == server.results[-1]
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.No)
    page.run_button.click()
    assert not server.calls
    page.images.setCurrentRow(0)
    page.remove.click()
    assert page.base is None and len(page.refs) == 1
    page.run_button.click()
    assert not server.calls and source.read_bytes() == server.results[0]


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


def test_multi_picture_submission_in_input_order(studio):
    page, server = studio
    a, b, c = [Picture.read(f"{i}.png", data) for i, data in enumerate(server.results)]
    page.base, page.refs = a, [b, c]
    page.set_mode(True)
    page.images.setCurrentRow(2)
    page.instruction.setPlainText("修改 <Picture 1>，使用 <Picture 2> 和 <Picture 3>")
    page.random.setChecked(False)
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
