"""
Module AI Nhận diện có người qua Webcam Laptop trên PC IoT Gateway (Yếu tố công nghệ T09).
  - Ưu tiên sử dụng mô hình Deep Learning YOLOv8n (class 0 = person) từ thư viện `ultralytics`.
  - Tự động chuyển sang bộ phát hiện OpenCV HOG + FrontalFace/UpperBody nếu máy chưa cài `ultralytics`,
    đảm bảo hệ thống luôn chạy mượt trên mọi Laptop.
  - Có cơ chế chống nhiễu (debounce `empty_room_delay_sec`): chỉ kết luận phòng trống khi
    không phát hiện người liên tục sau N giây, tránh tắt đèn nhầm khi người dùng cúi xuống.
"""

import base64
import os
import threading
import time
from typing import Any, Callable, Dict, Optional

import cv2
import numpy as np


class AIPersonDetector:
    def __init__(
        self,
        config: Dict[str, Any],
        on_occupancy_change: Optional[Callable[[bool, int], None]] = None,
    ):
        self.cfg = config
        self.on_occupancy_change = on_occupancy_change

        self._lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None

        self._yolo_model = None
        self._nanodet = None
        self._nanodet_out_names: list = []
        self._yunet = None
        self._yunet_size = (0, 0)
        self._hog = None
        self._face_cascade = None
        self._bg_sub = None
        self._engine_name = "Khởi tạo..."

        self._latest_jpeg: bytes = self._create_placeholder_jpeg("Dang khoi dong AI Webcam...")
        self._latest_thumb_b64: str = ""
        self._last_thumb_ts: float = 0.0
        self._last_person_seen_ts: float = 0.0

        self.status: Dict[str, Any] = {
            "camera_ok": False,
            "engine": "Init",
            "person_count": 0,
            "raw_person_count": 0,
            "occupied": False,
            "confidence_max": 0.0,
            "fps": 0.0,
        }

    def _load_models(self) -> None:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        models_dir = os.path.join(base_dir, "models")
        nanodet_path = os.path.join(models_dir, "nanodet_2022nov.onnx")
        yunet_path = os.path.join(models_dir, "face_detection_yunet_2023mar.onnx")

        if self.cfg.get("use_yolo", True):
            try:
                from ultralytics import YOLO  # type: ignore

                model_path = self.cfg.get("yolo_model", "yolov8n.pt")
                self._yolo_model = YOLO(model_path)
                self._engine_name = f"YOLOv8 ({model_path})"
                print(f"[AI Camera] Da tai model {self._engine_name}")
                return
            except Exception:
                pass

        # Ưu tiên mô hình Deep Learning ONNX (NanoDet COCO Person + YuNet Face) nhận diện người NGỒI YÊN không cần chuyển động
        loaded_engines = []
        if os.path.isfile(nanodet_path) and hasattr(cv2, "dnn"):
            try:
                self._nanodet = cv2.dnn.readNetFromONNX(nanodet_path)
                self._nanodet_out_names = list(self._nanodet.getUnconnectedOutLayersNames())
                loaded_engines.append("NanoDet-Person")
            except Exception as exc:
                print(f"[AI Camera] Loi tai NanoDet ONNX: {exc}")
                self._nanodet = None

        if os.path.isfile(yunet_path) and hasattr(cv2, "FaceDetectorYN"):
            try:
                self._yunet = cv2.FaceDetectorYN.create(yunet_path, "", (640, 480), 0.5, 0.3, 5000)
                self._yunet_size = (640, 480)
                loaded_engines.append("YuNet-Face")
            except Exception as exc:
                print(f"[AI Camera] Loi tai YuNet ONNX: {exc}")
                self._yunet = None

        if loaded_engines:
            self._engine_name = "ONNX (" + " + ".join(loaded_engines) + ")"
            print(f"[AI Camera] Da kich hoat Deep Learning: {self._engine_name}")
            return

        # Fallback nhẹ bằng OpenCV tích hợp sẵn (tương thích cả OpenCV 4.x và 5.x)
        if hasattr(cv2, "HOGDescriptor"):
            try:
                self._hog = cv2.HOGDescriptor()
                self._hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
            except Exception:
                self._hog = None

        if hasattr(cv2, "CascadeClassifier") and hasattr(cv2, "data"):
            try:
                cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
                fc = cv2.CascadeClassifier(cascade_path)
                if not fc.empty():
                    self._face_cascade = fc
            except Exception:
                self._face_cascade = None

        if self._hog is None and self._face_cascade is None and hasattr(cv2, "createBackgroundSubtractorMOG2"):
            self._bg_sub = cv2.createBackgroundSubtractorMOG2(history=200, varThreshold=40, detectShadows=False)
            self._engine_name = "OpenCV Motion Vision"
        else:
            self._engine_name = "OpenCV Vision"

    def start(self) -> None:
        if self._running or not self.cfg.get("enabled", True):
            return
        self._running = True
        self._thread = threading.Thread(target=self._capture_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self.status)

    def get_jpeg_frame(self) -> bytes:
        with self._lock:
            return self._latest_jpeg

    def get_thumbnail_b64(self) -> str:
        with self._lock:
            return self._latest_thumb_b64

    @staticmethod
    def _create_placeholder_jpeg(message: str) -> bytes:
        img = np.zeros((360, 640, 3), dtype=np.uint8)
        img[:] = (30, 23, 15)
        cv2.putText(
            img,
            "SMART OFFICE AI VISION",
            (150, 155),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.85,
            (248, 189, 56),
            2,
            cv2.LINE_AA,
        )
        cv2.putText(
            img,
            message,
            (130, 205),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (200, 210, 225),
            1,
            cv2.LINE_AA,
        )
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        return buf.tobytes() if ok else b""

    def _detect_onnx_person_and_face(self, frame: np.ndarray, conf_thres: float) -> tuple[int, float, list]:
        h_img, w_img = frame.shape[:2]
        person_boxes = []
        max_conf = 0.0

        # 1. NanoDet COCO Object Detection (Class 0 = Person, phát hiện toàn thân/bán thân kể cả khi ngồi bất động)
        if self._nanodet is not None:
            inp_size = 416
            resized = cv2.resize(frame, (inp_size, inp_size))
            blob = cv2.dnn.blobFromImage(
                resized,
                1.0 / 57.375,
                (inp_size, inp_size),
                (103.53, 116.28, 123.675),
                swapRB=False,
            )
            self._nanodet.setInput(blob)
            raw_outs = self._nanodet.forward(self._nanodet_out_names)

            cls_by_cells = {}
            reg_by_cells = {}
            for arr in raw_outs:
                if arr.ndim == 3 and arr.shape[2] == 80:
                    cls_by_cells[arr.shape[1]] = arr[0]
                elif arr.ndim == 3 and arr.shape[2] == 32:
                    reg_by_cells[arr.shape[1]] = arr[0]

            bins = np.arange(8, dtype=np.float32)
            sx = w_img / float(inp_size)
            sy = h_img / float(inp_size)
            cand_xywh = []
            cand_scores = []

            for stride in (8, 16, 32):
                grid_n = inp_size // stride
                n_cells = grid_n * grid_n
                if n_cells not in cls_by_cells or n_cells not in reg_by_cells:
                    continue
                person_scores = cls_by_cells[n_cells][:, 0]  # Class 0 = person
                idxs = np.where(person_scores >= conf_thres)[0]
                if len(idxs) == 0:
                    continue
                regs = reg_by_cells[n_cells][idxs].reshape(-1, 4, 8)
                # Softmax DFL trên 8 bin
                regs_exp = np.exp(regs - np.max(regs, axis=2, keepdims=True))
                regs_prob = regs_exp / np.sum(regs_exp, axis=2, keepdims=True)
                dists = np.sum(regs_prob * bins, axis=2) * stride  # (K, 4): l, t, r, b

                gy = (idxs // grid_n).astype(np.float32)
                gx = (idxs % grid_n).astype(np.float32)
                cx = (gx + 0.5) * stride
                cy = (gy + 0.5) * stride

                x1s = np.clip((cx - dists[:, 0]) * sx, 0, w_img - 1)
                y1s = np.clip((cy - dists[:, 1]) * sy, 0, h_img - 1)
                x2s = np.clip((cx + dists[:, 2]) * sx, 0, w_img - 1)
                y2s = np.clip((cy + dists[:, 3]) * sy, 0, h_img - 1)

                for k, idx_cell in enumerate(idxs):
                    bw = float(x2s[k] - x1s[k])
                    bh = float(y2s[k] - y1s[k])
                    if bw >= 28 and bh >= 28:
                        cand_xywh.append([int(x1s[k]), int(y1s[k]), int(bw), int(bh)])
                        cand_scores.append(float(person_scores[idx_cell]))

            if cand_xywh:
                keep = cv2.dnn.NMSBoxes(cand_xywh, cand_scores, conf_thres, 0.45)
                if len(keep) > 0:
                    for ki in np.array(keep).flatten():
                        bx, by, bw, bh = cand_xywh[ki]
                        sc = cand_scores[ki]
                        person_boxes.append([bx, by, bx + bw, by + bh, sc, "Person"])
                        if sc > max_conf:
                            max_conf = sc

        # 2. YuNet ONNX Face Detector (bắt chính xác khuôn mặt ngồi gần Webcam Laptop ngay cả khi chỉ lộ đầu/vai)
        if self._yunet is not None:
            if self._yunet_size != (w_img, h_img):
                self._yunet.setInputSize((w_img, h_img))
                self._yunet_size = (w_img, h_img)
            _, faces = self._yunet.detect(frame)
            if faces is not None:
                for f in faces:
                    fx, fy, fw, fh = int(f[0]), int(f[1]), int(f[2]), int(f[3])
                    fconf = float(f[-1])
                    if fconf < max(0.5, conf_thres):
                        continue
                    fcx = fx + fw * 0.5
                    fcy = fy + fh * 0.5
                    # Kiểm tra xem khuôn mặt này đã nằm trong khung Person nào của NanoDet chưa (tránh đếm trùng 1 người thành 2)
                    matched = False
                    for pb in person_boxes:
                        if (pb[0] - 15) <= fcx <= (pb[2] + 15) and (pb[1] - 25) <= fcy <= (pb[3] + 15):
                            pb[4] = max(pb[4], fconf)
                            max_conf = max(max_conf, pb[4])
                            matched = True
                            break
                    if not matched:
                        x1 = max(0, fx - int(fw * 0.35))
                        y1 = max(0, fy - int(fh * 0.2))
                        x2 = min(w_img - 1, fx + fw + int(fw * 0.35))
                        y2 = min(h_img - 1, fy + fh + int(fh * 0.8))
                        person_boxes.append([x1, y1, x2, y2, fconf, "Person"])
                        max_conf = max(max_conf, fconf)

        boxes_out = [(b[0], b[1], b[2], b[3], b[4], b[5]) for b in person_boxes]
        return len(boxes_out), round(max_conf, 2), boxes_out

    def _detect_frame(self, frame: np.ndarray) -> tuple[int, float, list]:
        conf_thres = float(self.cfg.get("confidence", 0.42))
        boxes_out = []
        max_conf = 0.0

        if self._yolo_model is not None:
            results = self._yolo_model.predict(
                source=frame,
                classes=[0],  # Class 0 trong COCO là 'person'
                conf=conf_thres,
                verbose=False,
                imgsz=480,
            )
            for r in results:
                if r.boxes is None:
                    continue
                for b in r.boxes:
                    c = float(b.conf[0])
                    x1, y1, x2, y2 = map(int, b.xyxy[0])
                    boxes_out.append((x1, y1, x2, y2, c, "Person"))
                    if c > max_conf:
                        max_conf = c
            return len(boxes_out), round(max_conf, 2), boxes_out

        if self._nanodet is not None or self._yunet is not None:
            return self._detect_onnx_person_and_face(frame, conf_thres)

        # Fallback OpenCV Face + HOG
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        if self._face_cascade is not None:
            faces = self._face_cascade.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=5, minSize=(48, 48))
            for (x, y, w, h) in faces:
                boxes_out.append((int(x), int(y), int(x + w), int(y + h), 0.85, "Person(Face)"))
                max_conf = 0.85

        if not boxes_out and self._hog is not None:
            rects, weights = self._hog.detectMultiScale(frame, winStride=(8, 8), padding=(8, 8), scale=1.08)
            for (x, y, w, h), weight in zip(rects, weights):
                c = min(0.99, float(weight))
                if c >= 0.35:
                    boxes_out.append((int(x), int(y), int(x + w), int(y + h), c, "Person(HOG)"))
                    max_conf = max(max_conf, c)

        if not boxes_out and self._bg_sub is not None:
            fg = self._bg_sub.apply(gray)
            fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
            fg = cv2.dilate(fg, np.ones((9, 9), np.uint8), iterations=2)
            cnts, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            for cnt in cnts:
                area = cv2.contourArea(cnt)
                if area >= 3500:
                    x, y, w, h = cv2.boundingRect(cnt)
                    c = min(0.92, round(area / 25000.0 + 0.5, 2))
                    boxes_out.append((int(x), int(y), int(x + w), int(y + h), c, "Person(Motion)"))
                    max_conf = max(max_conf, c)

        return len(boxes_out), round(max_conf, 2), boxes_out

    def _capture_loop(self) -> None:
        self._load_models()
        cam_idx = int(self.cfg.get("camera_index", 0))

        while self._running:
            # Trên Windows dùng CAP_DSHOW mở Webcam nhanh và ổn định hơn
            cap = cv2.VideoCapture(cam_idx, cv2.CAP_DSHOW)
            if not cap.isOpened():
                cap = cv2.VideoCapture(cam_idx)

            if not cap.isOpened():
                with self._lock:
                    self.status["camera_ok"] = False
                    self.status["engine"] = self._engine_name
                    self._latest_jpeg = self._create_placeholder_jpeg(
                        f"Khong mo duoc Webcam #{cam_idx} - Dang thu lai..."
                    )
                time.sleep(3.0)
                continue

            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            print(f"[AI Camera] Da mo Webcam #{cam_idx} thanh cong ({self._engine_name})")

            prev_ts = time.time()
            while self._running:
                ret, frame = cap.read()
                if not ret or frame is None:
                    break

                now = time.time()
                dt = max(now - prev_ts, 1e-3)
                prev_ts = now
                fps = round(1.0 / dt, 1)

                raw_count, max_conf, boxes = self._detect_frame(frame)
                if raw_count > 0:
                    self._last_person_seen_ts = now

                empty_delay = float(self.cfg.get("empty_room_delay_sec", 8.0))
                occupied = (raw_count > 0) or (
                    self._last_person_seen_ts > 0 and (now - self._last_person_seen_ts) < empty_delay
                )

                # Vẽ khung nhận diện & HUD thông tin lên luồng Video
                for (x1, y1, x2, y2, conf, label) in boxes:
                    cv2.rectangle(frame, (x1, y1), (x2, y2), (34, 197, 94), 2)
                    tag = f"{label} {int(conf * 100)}%"
                    cv2.rectangle(frame, (x1, max(0, y1 - 24)), (x1 + 145, y1), (34, 197, 94), -1)
                    cv2.putText(
                        frame, tag, (x1 + 5, max(15, y1 - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.52, (15, 23, 42), 2, cv2.LINE_AA,
                    )

                banner_color = (34, 197, 94) if occupied else (71, 85, 105)
                status_label = f"CO NGUOI ({raw_count})" if occupied else "PHONG TRONG (0)"
                cv2.rectangle(frame, (10, 10), (355, 46), (15, 23, 42), -1)
                cv2.rectangle(frame, (10, 10), (355, 46), banner_color, 2)
                cv2.putText(
                    frame,
                    f"{status_label} | {fps:.1f} FPS",
                    (20, 34),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.62,
                    banner_color,
                    2,
                    cv2.LINE_AA,
                )

                ok, jpeg_buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 78])
                thumb_b64_new = ""
                if now - self._last_thumb_ts >= 1.8:
                    self._last_thumb_ts = now
                    small = cv2.resize(frame, (320, 180), interpolation=cv2.INTER_AREA)
                    ok_s, buf_s = cv2.imencode(".jpg", small, [int(cv2.IMWRITE_JPEG_QUALITY), 42])
                    if ok_s:
                        thumb_b64_new = "data:image/jpeg;base64," + base64.b64encode(buf_s.tobytes()).decode("ascii")

                changed = False
                with self._lock:
                    prev_occ = self.status["occupied"]
                    prev_cnt = self.status["person_count"]
                    self.status.update(
                        {
                            "camera_ok": True,
                            "engine": self._engine_name,
                            "person_count": raw_count if raw_count > 0 else (1 if occupied else 0),
                            "raw_person_count": raw_count,
                            "occupied": occupied,
                            "confidence_max": max_conf,
                            "fps": fps,
                        }
                    )
                    if ok:
                        self._latest_jpeg = jpeg_buf.tobytes()
                    if thumb_b64_new:
                        self._latest_thumb_b64 = thumb_b64_new
                    if prev_occ != occupied or prev_cnt != self.status["person_count"]:
                        changed = True
                        notify_occ = occupied
                        notify_cnt = self.status["person_count"]

                if changed and self.on_occupancy_change:
                    self.on_occupancy_change(notify_occ, notify_cnt)

                # Giới hạn ~10-12 FPS để tiết kiệm CPU cho Laptop
                time.sleep(0.06)

            cap.release()
            time.sleep(2.0)
