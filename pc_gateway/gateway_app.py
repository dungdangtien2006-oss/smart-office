"""
================================================================================
HỆ THỐNG SMART OFFICE IoT - PC IoT GATEWAY SERVER (MAIN APPLICATION)
================================================================================
Chức năng chính:
  1. Kết nối song công với Node Trung tâm YoloUNO (ESP32-S3) qua USB Serial hoặc Wi-Fi (T08)
  2. Chạy AI nhận diện có người theo thời gian thực qua Webcam Laptop (T09)
  3. Gửi trạng thái AI xuống YoloUNO để tự động tắt Đèn/Quạt tiết kiệm điện khi phòng trống
  4. Hiển thị Web Dashboard giám sát, biểu đồ & điều khiển cục bộ tại http://localhost:5000 (T10)
  5. Phát hiện & ghi nhận lịch sử sự kiện thông minh - Event Detection & Recording (N06)
  6. Đồng bộ dữ liệu & lệnh điều khiển hai chiều với Server CoreIOT `app.coreiot.io` (T15)
"""

import collections
import datetime
import json
import os
import threading
import time
from typing import Any, Deque, Dict

from flask import Flask, Response, jsonify, render_template, request

from ai_detector import AIPersonDetector
from coreiot_client import CoreIOTClient
from yolouno_bridge import YoloUnoBridge

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")


def load_config() -> Dict[str, Any]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg: Dict[str, Any]) -> None:
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


app = Flask(__name__, template_folder=os.path.join(BASE_DIR, "templates"))
config = load_config()

# Bộ nhớ lưu lịch sử biểu đồ (60 điểm gần nhất) & Nhật ký sự kiện (100 sự kiện gần nhất)
history_lock = threading.Lock()
telemetry_history: Deque[Dict[str, Any]] = collections.deque(maxlen=60)
event_logs: Deque[Dict[str, Any]] = collections.deque(maxlen=100)
sse_cond = threading.Condition()
sse_seq = 0


def notify_sse() -> None:
    global sse_seq
    with sse_cond:
        sse_seq += 1
        sse_cond.notify_all()

_last_alert_temp_ts = 0.0
_last_cloud_push_ts = 0.0
_prev_fan = None
_prev_light = None
_prev_light_color = None


def record_event(level: str, category: str, message: str) -> None:
    now_str = datetime.datetime.now().strftime("%H:%M:%S")
    entry = {
        "time": now_str,
        "level": level,       # "info" | "success" | "warning" | "danger"
        "category": category, # "AI", "SENSOR", "CONTROL", "COREIOT"
        "message": message,
    }
    with history_lock:
        event_logs.appendleft(entry)
    print(f"[{now_str}] [{category}] {message}")


# ======================= CALLBACKS PHỐI HỢP CÁC MODULE =======================
def on_yolouno_telemetry(state: Dict[str, Any]) -> None:
    global _last_alert_temp_ts, _last_cloud_push_ts, _prev_fan, _prev_light, _prev_light_color

    now = time.time()
    ai_st = ai_detector.get_status()
    point = {
        "time": datetime.datetime.now().strftime("%H:%M:%S"),
        "temperature": state.get("temperature", 0.0),
        "humidity": state.get("humidity", 0.0),
        "lux": state.get("lux", 0.0),
        "person_count": ai_st.get("person_count", 0),
    }
    with history_lock:
        telemetry_history.append(point)

    state_changed = (
        (_prev_fan is not None and _prev_fan != state.get("fan"))
        or (_prev_light is not None and _prev_light != state.get("light"))
        or (_prev_light_color is not None and _prev_light_color != state.get("light_color"))
    )

    # Phát hiện sự kiện thay đổi trạng thái tải Đèn / Quạt
    if _prev_fan is not None and _prev_fan != state.get("fan"):
        record_event(
            "info",
            "CONTROL",
            f"Quạt mini (D2) chuyển sang trạng thái {'BẬT' if state.get('fan') else 'TẮT'}",
        )
    if _prev_light is not None and _prev_light != state.get("light"):
        record_event(
            "info",
            "CONTROL",
            f"Đèn 3 màu (D3-D4) chuyển sang trạng thái {'BẬT' if state.get('light') else 'TẮT'}",
        )
    _prev_fan = state.get("fan")
    _prev_light = state.get("light")
    _prev_light_color = state.get("light_color")

    # Đẩy ngay lên CoreIOT khi có gói mới từ YoloUNO (tối đa 5 lần/giây = 0.2s, hoặc tức thì khi đổi Quạt/Đèn/Màu)
    pub_interval = max(0.18, float(config.get("coreiot", {}).get("publish_interval_sec", 0.2)))
    if state_changed or (now - _last_cloud_push_ts >= pub_interval):
        _last_cloud_push_ts = now
        coreiot.publish_system_state(state, ai_st)

    notify_sse()

    # Cảnh báo nhiệt độ vượt ngưỡng nguy hiểm
    high_temp = float(config.get("automation", {}).get("high_temp_alert", 32.0))
    if state.get("node1_online") and state.get("temperature", 0.0) >= high_temp:
        if now - _last_alert_temp_ts > 30.0:
            _last_alert_temp_ts = now
            record_event(
                "danger",
                "SENSOR",
                f"Cảnh báo nhiệt độ cao: {state.get('temperature'):.1f}°C (vượt ngưỡng {high_temp:.1f}°C)!",
            )


def on_ai_occupancy_change(occupied: bool, person_count: int) -> None:
    if occupied:
        record_event("success", "AI", f"AI Webcam phát hiện CÓ NGƯỜI trong phòng ({person_count} người)")
    else:
        record_event("warning", "AI", "AI Webcam xác nhận PHÒNG TRỐNG -> Kích hoạt chế độ tiết kiệm điện")

    # Đẩy ngay kết quả AI xuống YoloUNO & CoreIOT + SSE Dashboard
    bridge.send_command(
        {
            "cmd": "ai_update",
            "occupied": occupied,
            "person_count": person_count,
        }
    )
    coreiot.publish_system_state(bridge.get_state(), ai_detector.get_status())
    notify_sse()


def on_coreiot_remote_command(cmd_payload: Dict[str, Any], description: str) -> Dict[str, Any]:
    if cmd_payload.get("cmd") != "query_only":
        if description:
            record_event("info", "COREIOT", f"Nhận lệnh điều khiển từ xa: {description}")
        bridge.send_command(cmd_payload)
        time.sleep(0.15)
    return bridge.get_state()


# Khởi tạo 3 thành phần cốt lõi của PC IoT Gateway
bridge = YoloUnoBridge(config["yolouno"], on_telemetry=on_yolouno_telemetry)
ai_detector = AIPersonDetector(config["ai_camera"], on_occupancy_change=on_ai_occupancy_change)
coreiot = CoreIOTClient(config["coreiot"], on_remote_command=on_coreiot_remote_command)


def background_sync_worker() -> None:
    """Luồng nền định kỳ đồng bộ AI -> YoloUNO và đẩy dữ liệu tổng hợp + khung hình Camera lên CoreIOT."""
    last_ai_push = 0.0
    last_cloud_push = 0.0
    last_cam_push = 0.0

    while True:
        now = time.time()
        yolo_st = bridge.get_state()
        ai_st = ai_detector.get_status()

        # Mỗi 4 giây gửi heartbeat trạng thái AI xuống YoloUNO
        if ai_st.get("camera_ok") and (now - last_ai_push >= 4.0):
            last_ai_push = now
            bridge.send_command(
                {
                    "cmd": "ai_update",
                    "occupied": ai_st.get("occupied", True),
                    "person_count": ai_st.get("person_count", 0),
                }
            )

        # Định kỳ đồng bộ dự phòng lên Server CoreIOT
        pub_interval = float(config.get("coreiot", {}).get("publish_interval_sec", 0.2))
        if now - max(last_cloud_push, _last_cloud_push_ts) >= max(0.8, pub_interval):
            last_cloud_push = now
            coreiot.publish_system_state(yolo_st, ai_st)

        notify_sse()
        time.sleep(0.25)


# ======================= FLASK WEB ROUTES & REST API =======================
@app.route("/")
def index():
    return render_template("dashboard.html")


@app.route("/video_feed")
def video_feed():
    def generate_mjpeg():
        try:
            while True:
                frame_bytes = ai_detector.get_jpeg_frame()
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n\r\n" + frame_bytes + b"\r\n"
                )
                time.sleep(0.065)
        except GeneratorExit:
            return

    resp = Response(generate_mjpeg(), mimetype="multipart/x-mixed-replace; boundary=frame")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


def _build_state_dict() -> Dict[str, Any]:
    with history_lock:
        hist = list(telemetry_history)
        logs = list(event_logs)

    return {
        "yolouno": bridge.get_state(),
        "ai": ai_detector.get_status(),
        "coreiot": coreiot.get_status(),
        "history": hist,
        "events": logs[:30],
        "serial_ports": bridge.list_serial_ports(),
        "config": {
            "yolouno": config["yolouno"],
            "coreiot": {
                "host": config["coreiot"].get("host", "app.coreiot.io"),
                "port": config["coreiot"].get("port", 1883),
                "access_token": config["coreiot"].get("access_token", ""),
                "is_gateway_mode": config["coreiot"].get("is_gateway_mode", True),
            },
        },
    }


@app.route("/api/state", methods=["GET"])
def api_state():
    return jsonify(_build_state_dict())


@app.route("/api/stream", methods=["GET"])
def api_stream():
    """Server-Sent Events (SSE): đẩy tức thì trạng thái mới xuống trình duyệt (<10ms)."""
    def event_gen():
        last_seen = -1
        try:
            while True:
                with sse_cond:
                    if sse_seq == last_seen:
                        sse_cond.wait(timeout=0.5)
                    last_seen = sse_seq
                payload = json.dumps(_build_state_dict(), separators=(",", ":"), ensure_ascii=False)
                yield f"data: {payload}\n\n"
        except GeneratorExit:
            return

    resp = Response(event_gen(), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@app.route("/api/control", methods=["POST"])
def api_control():
    body = request.get_json(force=True, silent=True) or {}
    cmd = body.get("cmd", "")
    ok = bridge.send_command(body)
    record_event(
        "info" if ok else "warning",
        "CONTROL",
        f"Lệnh từ PC Dashboard: {cmd} ({json.dumps(body, ensure_ascii=False)}) -> {'Thành công' if ok else 'Chưa gửi được'}",
    )
    yolo_st = bridge.get_state()
    ai_st = ai_detector.get_status()
    notify_sse()
    # Đẩy lên CoreIOT ở luồng nền để không làm chậm phản hồi nút bấm trên Dashboard
    threading.Thread(
        target=coreiot.publish_system_state,
        args=(yolo_st, ai_st),
        daemon=True,
    ).start()
    return jsonify({"ok": ok, "yolouno": yolo_st})


@app.route("/api/serial/pause", methods=["POST", "GET"])
def api_serial_pause():
    sec = float(request.args.get("seconds", 60.0))
    bridge.pause_serial(seconds=sec)
    return jsonify({"ok": True, "status": "paused", "seconds": sec})


@app.route("/api/serial/resume", methods=["POST", "GET"])
def api_serial_resume():
    bridge.resume_serial()
    return jsonify({"ok": True, "status": "resumed"})


@app.route("/api/settings/connection", methods=["POST"])
def api_settings_connection():
    body = request.get_json(force=True, silent=True) or {}
    mode = str(body.get("mode", "serial")).strip().lower()
    serial_port = str(body.get("serial_port", "AUTO")).strip()
    wifi_ip = str(body.get("wifi_ip", "192.168.4.1")).strip()

    bridge.update_connection_config(mode=mode, serial_port=serial_port, wifi_ip=wifi_ip)
    save_config(config)
    record_event("info", "CONTROL", f"Đổi phương thức kết nối YoloUNO sang: {mode.upper()} ({serial_port if mode=='serial' else wifi_ip})")
    return jsonify({"ok": True})


@app.route("/api/settings/coreiot", methods=["POST"])
def api_settings_coreiot():
    body = request.get_json(force=True, silent=True) or {}
    host = str(body.get("host", "app.coreiot.io")).strip()
    port = int(body.get("port", 1883))
    token = str(body.get("access_token", "")).strip()
    gw_mode = bool(body.get("is_gateway_mode", True))

    coreiot.reconfigure(host=host, port=port, access_token=token, is_gateway_mode=gw_mode)
    save_config(config)
    record_event("info", "COREIOT", f"Cập nhật cấu hình CoreIOT ({host}:{port}, GatewayMode={gw_mode})")
    return jsonify({"ok": True, "coreiot": coreiot.get_status()})


def main() -> None:
    record_event("info", "CONTROL", "Khởi động hệ thống Smart Office PC IoT Gateway")
    bridge.start()
    ai_detector.start()
    coreiot.start()

    sync_thread = threading.Thread(target=background_sync_worker, daemon=True)
    sync_thread.start()

    web_cfg = config.get("web_server", {})
    host = web_cfg.get("host", "0.0.0.0")
    port = int(web_cfg.get("port", 5000))

    print("\n============================================================")
    print(f"  PC IoT GATEWAY DASHBOARD: http://localhost:{port}")
    print("============================================================\n")
    app.run(host=host, port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
