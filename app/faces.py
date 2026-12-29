"""Server-side face check for plate photos: the safety net behind the device's own face blurring.

Devices blur faces before a photo is saved (``device/faces.py`` in dalpr-device). The server does
not rely on that: every uploaded photo is decoded, checked with the same detector and settings,
any face found is pixelated and blurred, and the photo is re-encoded (which also drops any
metadata a modified client might have added). Only the result is stored.

* Detector: YuNet (``data/face_detection_yunet_2023mar.onnx``, MIT license, see
  ``data/YUNET_LICENSE.txt``), through OpenCV's ``cv2.FaceDetectorYN``.
* Tuned to over-blur, like the device.
* The plate stays sharp: at this low threshold YuNet now and then takes a plate, or a few characters
  on it, for a face. The caller says where the plate is (``photos.plate_area``) and that area is kept,
  unless the detector is sure (``SURE_SCORE``) of a face there that is also large enough to be a real one
  in front of the plate (``_in_front``): then the face is blurred, plate or not, because the server
  can't trust the sender's word for what is there.
* Fail closed: if the detector can't run, the upload is refused with 503 and the device keeps the
  photo and tries again later.

Keep this file's detection and blurring in step with ``device/faces.py`` (which always keeps the plate:
it has just read it).
"""
from __future__ import annotations

import threading
from pathlib import Path

MODEL = Path(__file__).parent / "data" / "face_detection_yunet_2023mar.onnx"

SCORE_THRESHOLD = 0.5     # YuNet's own default is 0.9; lower = blur more, miss less
SURE_SCORE = 0.8          # clear faces score 0.84 or more; false alarms on plates scored 0.5 to 0.73 in tests
MIN_FACE_VS_PLATE = 0.8   # a face in front of a plate looks at least about as tall as the plate (see _in_front)
NMS_THRESHOLD = 0.3
MIN_DETECT_WIDTH = 960    # enlarge smaller images to this width before detecting (finds small faces)
MAX_UPSCALE = 3.0
MAX_DETECT_WIDTH = 2304   # shrink wider pictures to this: at 4608 px the detector needs 1 GB of memory, and at
                          # this width it still finds faces about 20 px wide in the full-size picture
FACE_MARGIN = 0.35        # widen each face box by this fraction on every side before blurring
PLATE_MARGIN = 0.08       # keep a little border around the plate sharp too


class FaceCheckUnavailable(RuntimeError):
    """The face detector could not run, so the photo must not be kept."""


_lock = threading.Lock()
_detector = None


def _get_detector():
    global _detector
    with _lock:
        if _detector is None:
            try:
                import cv2
                if not MODEL.is_file():
                    raise FileNotFoundError(MODEL)
                _detector = cv2.FaceDetectorYN.create(str(MODEL), "", (320, 320),
                                                      SCORE_THRESHOLD, NMS_THRESHOLD, 5000)
            except Exception as e:  # missing model, old OpenCV without FaceDetectorYN, bad file
                raise FaceCheckUnavailable(f"face detector unavailable: {e}") from e
        return _detector


def available() -> bool:
    try:
        _get_detector()
        return True
    except FaceCheckUnavailable:
        return False


def detect(img) -> list[tuple[int, int, int, int, float]]:
    """Faces as (x1, y1, x2, y2, score), in ``img``'s pixel coordinates."""
    import cv2

    if img is None or not hasattr(img, "shape") or img.ndim != 3 or img.shape[0] < 8 or img.shape[1] < 8:
        return []
    h, w = img.shape[:2]
    scale = MAX_DETECT_WIDTH / w if w > MAX_DETECT_WIDTH else min(MAX_UPSCALE, max(1.0, MIN_DETECT_WIDTH / w))
    src = img if scale == 1.0 else cv2.resize(img, (round(w * scale), round(h * scale)),
                                              interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
    d = _get_detector()
    try:
        with _lock:  # one shared detector object; its input size is set per call
            d.setInputSize((src.shape[1], src.shape[0]))
            _, faces = d.detect(src)
    except Exception as e:
        raise FaceCheckUnavailable(f"face detection failed: {e}") from e
    out = []
    for f in ([] if faces is None else faces):
        x, y, fw, fh = (float(v) / scale for v in f[:4])
        x1, y1 = max(0, int(x)), max(0, int(y))
        x2, y2 = min(w, int(x + fw + 0.999)), min(h, int(y + fh + 0.999))
        if x2 > x1 and y2 > y1:
            out.append((x1, y1, x2, y2, float(f[14])))
    return out


def _widen(box, w: int, h: int, margin: float) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = box
    mx, my = (x2 - x1) * margin, (y2 - y1) * margin
    return max(0, int(x1 - mx)), max(0, int(y1 - my)), min(w, int(x2 + mx + 0.999)), min(h, int(y2 + my + 0.999))


def _overlap(a, b) -> bool:
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def _in_front(face, plate) -> bool:
    """Is ``face`` (x1, y1, x2, y2, score) a real face in front of ``plate``, not some of its characters?

    A head is taller than a US plate (6 in), and one that hides part of a plate is nearer the camera, so
    it looks taller still. Anything much smaller on the plate is letters or artwork, however sure the
    detector is.
    """
    return (face[4] >= SURE_SCORE and _overlap(face, plate)
            and face[3] - face[1] >= MIN_FACE_VS_PLATE * (plate[3] - plate[1]))


def _boxes(protect) -> list:
    """One box, a list of them, or None, as a list."""
    if protect is None or len(protect) == 0:
        return []
    return list(protect) if hasattr(protect[0], "__len__") else [protect]


def obscure(img, boxes, protect=None):
    """Pixelate + blur each box (widened by FACE_MARGIN) in place; keep ``protect`` (the plate, or a
    list of plates) sharp."""
    import cv2

    if not boxes:
        return img
    h, w = img.shape[:2]
    keep = [(x1, y1, x2, y2, img[y1:y2, x1:x2].copy())
            for x1, y1, x2, y2 in (_widen(p, w, h, PLATE_MARGIN) for p in _boxes(protect)) if x2 > x1 and y2 > y1]
    for b in boxes:
        x1, y1, x2, y2 = _widen(b, w, h, FACE_MARGIN)
        if x2 - x1 < 2 or y2 - y1 < 2:
            continue
        roi = img[y1:y2, x1:x2]
        bw, bh = max(1, (x2 - x1) // 8), max(1, (y2 - y1) // 8)  # at most ~8x8 blocks per face
        small = cv2.resize(roi, (max(1, (x2 - x1) // bw), max(1, (y2 - y1) // bh)), interpolation=cv2.INTER_AREA)
        pix = cv2.resize(small, (x2 - x1, y2 - y1), interpolation=cv2.INTER_NEAREST)
        k = max(3, (min(x2 - x1, y2 - y1) // 4) | 1)
        img[y1:y2, x1:x2] = cv2.GaussianBlur(pix, (k, k), 0)
    for x1, y1, x2, y2, sharp in keep:
        img[y1:y2, x1:x2] = sharp
    return img


def blur_faces(img, plate_box=None) -> tuple[object, int]:
    """Returns (img with every detected face obscured, number of faces). Modifies ``img`` in place.

    ``plate_box``: the plate to keep sharp, or a list of plates in a whole picture.

    Raises FaceCheckUnavailable if the detector can't run: the caller must then drop the photo.
    """
    found = detect(img)
    on_plate = [f[:4] for f in found if any(_in_front(f, p) for p in _boxes(plate_box))]
    obscure(img, [f[:4] for f in found if f[:4] not in on_plate], plate_box)
    obscure(img, on_plate)
    return img, len(found)
