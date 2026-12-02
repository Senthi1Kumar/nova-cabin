import numpy as np

from cabin.vision.camera import Camera, find_device
from cabin.vision.face_track import driver_face, driver_roi
from cabin.vision.scrfd import Face, decode_faces


def _face(x0, y0, x1, y1, score=0.9):
    return Face((x0, y0, x1, y1), score, [])


def test_driver_face_roi_and_largest():
    small = _face(100, 100, 140, 150)
    big = _face(300, 100, 400, 220)
    left = _face(10, 100, 120, 260)
    assert driver_face([small, big], 640, 480) is big
    assert driver_face([left, small], 640, 480, roi=(0.4, 1.0)) is None
    assert driver_face([left, big], 640, 480, roi=(0.4, 1.0)) is big
    assert driver_face([], 640, 480) is None


def test_driver_roi_parses_env(monkeypatch):
    assert driver_roi() == (0.0, 1.0)
    monkeypatch.setenv("DRIVER_ROI", "0.3,0.9")
    assert driver_roi() == (0.3, 0.9)
    monkeypatch.setenv("DRIVER_ROI", "junk")
    assert driver_roi() == (0.0, 1.0)


def test_find_device_never_picks_f450(tmp_path):
    for n in ("usb-Intel_Intel_F450_X-video-index0", "usb-Intel_Intel_F450_X-video-index1",
              "usb-046d_Logi_Webcam_C920e_A1-video-index1",
              "usb-046d_Logi_Webcam_C920e_A1-video-index0"):
        (tmp_path / n).touch()
    got = find_device("Logi_Webcam", tmp_path)
    assert got is not None and "Logi_Webcam" in got and got.endswith("video-index0")
    assert "F450" not in got
    only_f450 = tmp_path / "x"
    only_f450.mkdir()
    (only_f450 / "usb-Intel_Intel_F450_X-video-index0").touch()
    assert find_device("Logi_Webcam", only_f450) is None


def test_camera_without_device_is_not_ok(tmp_path, monkeypatch):
    monkeypatch.delenv("CAMERA_INDEX", raising=False)
    cam = Camera(by_id_dir=tmp_path)
    cam.start()
    assert not cam.ok and cam.latest() is None
    cam.stop()


def test_decode_faces_single_hit():
    # one stride-8 grid cell above threshold on a 64x64 input, others empty
    hw = (64, 64)
    raw = {}
    for stride in (8, 16, 32):
        g = hw[0] // stride
        raw[f"b{stride}"] = np.zeros((1, g, g, 8), np.float32)
        raw[f"s{stride}"] = np.zeros((1, g, g, 2), np.float32)
        raw[f"k{stride}"] = np.zeros((1, g, g, 20), np.float32)
    raw["b8"][0, 3, 3, :] = 2.0
    raw["s8"][0, 3, 3, 0] = 0.95
    faces = decode_faces(raw, hw, 1.0, 0, 0, 64, 64)
    assert len(faces) == 1 and faces[0].score > 0.9 and len(faces[0].kps) == 5


def test_plausibility_rejects_tiny_box_and_keeps_real_face():
    from cabin.vision.scrfd import plausible_face

    tiny = Face((100.0, 100.0, 110.0, 112.0), 0.62, [])
    real = Face((200.0, 100.0, 320.0, 240.0), 0.9, [])
    assert not plausible_face(tiny, 640, 480, 0.6)
    assert plausible_face(real, 640, 480, 0.6)
    assert not plausible_face(Face(real.box, 0.5, []), 640, 480, 0.6)


def test_widen_box_when_landmarks_outside():
    from cabin.vision.scrfd import widen_box

    kps = [(50.0, 50.0), (90.0, 50.0), (70.0, 70.0), (55.0, 90.0), (85.0, 90.0)]
    assert widen_box((0.0, 0.0, 200.0, 200.0), kps, 640, 480) == (0.0, 0.0, 200.0, 200.0)
    wide = widen_box((60.0, 60.0, 80.0, 80.0), kps, 640, 480)
    assert wide[0] < 50 and wide[2] > 90


def test_camera_latest_none_when_not_ok(tmp_path):
    cam = Camera(by_id_dir=tmp_path)
    cam._frame = np.zeros((2, 2, 3), np.uint8)
    assert cam.latest() is None


def test_camera_latest_drops_a_stale_frame(tmp_path):
    import time

    cam = Camera(by_id_dir=tmp_path)
    cam.ok = True
    cam._frame = np.zeros((2, 2, 3), np.uint8)
    cam._stamp = time.monotonic()
    assert cam.latest() is not None
    cam._stamp = time.monotonic() - 5
    assert cam.latest() is None and cam.latest(max_age_s=None) is not None
    assert cam.frame_age_s() >= 5


def test_camera_goes_not_ok_only_after_a_stall_window(tmp_path):
    import time

    class Cap:
        def grab(self):
            return True

        def retrieve(self):
            return False, None

        def release(self):
            pass

    cam = Camera(by_id_dir=tmp_path)
    cam.ok = True
    cam.stall_s = 0.3
    t0 = time.monotonic()
    cam._run(Cap())
    assert cam.ok is False and time.monotonic() - t0 >= 0.3      # many quick failures alone do not trip it


def test_camera_start_clears_the_old_frame(tmp_path):
    cam = Camera(by_id_dir=tmp_path)
    cam._frame = np.zeros((2, 2, 3), np.uint8)
    cam.start()                                                    # no device: stays down
    assert cam.ok is False


def test_a_superseded_grab_thread_exits_without_touching_the_camera(tmp_path):
    import threading

    gate = threading.Event()
    released = threading.Event()

    class Cap:
        def grab(self):
            gate.wait(5)
            return True

        def retrieve(self):
            return True, np.zeros((2, 2, 3), np.uint8)

        def release(self):
            released.set()

    cam = Camera(by_id_dir=tmp_path)
    cam.ok = True
    old = threading.Event()
    t = threading.Thread(target=cam._run, args=(Cap(), old), daemon=True)
    t.start()
    old.set()                                          # stop() of the old thread ...
    cam._stop = threading.Event()                      # ... then start() of a new one: a fresh, clear flag
    gate.set()                                         # the old grab finally returns
    t.join(2)
    assert not t.is_alive() and released.is_set()
    assert cam.ok is True and cam._frame is None
