"""
Module giao tiếp song công (2 chiều) giữa PC IoT Gateway và Node Trung tâm YoloUNO (ESP32-S3).
Hỗ trợ 3 chế độ kết nối linh hoạt:
  1. "serial" : Qua cáp USB-C Serial (tự động dò cổng COM của ESP32-S3 nếu để "AUTO")
  2. "wifi"   : Qua mạng Wi-Fi cục bộ bằng REST API (/api/status & /api/control)
  3. "mock"   : Chế độ giả lập dữ liệu cảm biến để kiểm thử PC Gateway & CoreIOT khi chưa cắm mạch
"""

import json
import math
import threading
import time
from typing import Any, Callable, Dict, Optional

import requests
import serial
import serial.tools.list_ports


class YoloUnoBridge:
    def __init__(
        self,
        config: Dict[str, Any],
        on_telemetry: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.cfg = config
        self.on_telemetry = on_telemetry
        self._lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._ser: Optional[serial.Serial] = None
        self._http = requests.Session()
        self._ports_cache: list = []
        self._ports_cache_ts: float = 0.0
        self._paused_until: float = 0.0
        self._rx_partial: str = ""

        self.state: Dict[str, Any] = {
            "bridge_connected": False,
            "bridge_mode": self.cfg.get("mode", "serial"),
            "active_endpoint": "",
            "node1_online": False,
            "node1_mac": "--",
            "seq": 0,
            "temperature": 0.0,
            "humidity": 0.0,
            "lux": 0.0,
            "fan": False,
            "light": False,
            "light_color": "OFF",
            "auto_mode": True,
            "temp_threshold": 29.0,
            "lux_threshold": 150.0,
            "ip": "--",
            "mac": "--",
            "last_update_ts": 0.0,
        }

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        with self._lock:
            if self._ser and self._ser.is_open:
                try:
                    self._ser.close()
                except Exception:
                    pass

    def update_connection_config(self, mode: str, serial_port: str, wifi_ip: str) -> None:
        with self._lock:
            self.cfg["mode"] = mode
            self.cfg["serial_port"] = serial_port
            self.cfg["wifi_ip"] = wifi_ip
            self.state["bridge_mode"] = mode
            self.state["bridge_connected"] = False
            if self._ser and self._ser.is_open:
                try:
                    self._ser.close()
                except Exception:
                    pass
            self._ser = None

    def pause_serial(self, seconds: float = 60.0) -> None:
        """Tạm đóng cổng COM để PlatformIO nạp code mà không cần tắt gateway_app.py."""
        with self._lock:
            self._paused_until = time.time() + max(5.0, seconds)
            if self._ser:
                try:
                    if self._ser.is_open:
                        self._ser.close()
                except Exception:
                    pass
                self._ser = None
            self.state["bridge_connected"] = False
            self.state["active_endpoint"] = "Đang tạm nhả cổng COM cho PlatformIO Upload..."
        print(f"[YoloUNO Bridge] Tam nha cong COM trong {seconds:.0f}s de nap firmware...")

    def resume_serial(self) -> None:
        """Kết nối lại cổng COM ngay sau khi PlatformIO nạp code xong."""
        with self._lock:
            self._paused_until = 0.0
        print("[YoloUNO Bridge] PlatformIO nap xong -> Ket noi lai cong COM!")

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self.state)

    @staticmethod
    def detect_esp32_port() -> Optional[str]:
        ports = list(serial.tools.list_ports.comports())
        keywords = ("esp32", "usb jtag", "serial debug", "cp210", "ch340", "ch343", "usb serial")
        for p in ports:
            desc = f"{p.description} {p.manufacturer or ''}".lower()
            if any(k in desc for k in keywords):
                return p.device
        return ports[0].device if ports else None

    def list_serial_ports(self) -> list:
        now = time.time()
        if now - self._ports_cache_ts > 10.0 or not self._ports_cache:
            self._ports_cache = [
                {"port": p.device, "description": p.description}
                for p in serial.tools.list_ports.comports()
            ]
            self._ports_cache_ts = now
        return self._ports_cache

    # ======================= GỬI LỆNH XUỐNG YOLOUNO =======================
    def send_command(self, payload: Dict[str, Any]) -> bool:
        mode = self.cfg.get("mode", "serial").lower()

        if mode == "serial":
            line = json.dumps(payload, separators=(",", ":")) + "\n"
            with self._lock:
                if self._ser and self._ser.is_open:
                    try:
                        self._ser.write(line.encode("utf-8"))
                        self._ser.flush()
                        # Cập nhật lạc quan trạng thái cục bộ ngay lập tức để UI không phải đợi vòng đọc Serial
                        cmd = payload.get("cmd")
                        if cmd == "set_fan":
                            self.state["auto_mode"] = False
                            self.state["fan"] = bool(payload.get("value", False))
                        elif cmd == "set_light":
                            self.state["auto_mode"] = False
                            self.state["light"] = bool(payload.get("value", False))
                        elif cmd == "set_auto":
                            self.state["auto_mode"] = bool(payload.get("value", True))
                        elif cmd == "set_thresholds":
                            if "temp" in payload:
                                self.state["temp_threshold"] = float(payload["temp"])
                            if "lux" in payload:
                                self.state["lux_threshold"] = float(payload["lux"])
                        return True
                    except Exception as exc:
                        print(f"[YoloUNO Serial] Loi ghi lenh: {exc}")
                        return False
            return False

        if mode == "wifi":
            ip = self.cfg.get("wifi_ip", "192.168.4.1").strip()
            url = f"http://{ip}/api/control"
            try:
                resp = self._http.post(url, json=payload, timeout=1.5)
                if resp.ok:
                    self._ingest_json(resp.json(), endpoint=f"Wi-Fi ({ip})")
                    return True
            except Exception as exc:
                print(f"[YoloUNO Wi-Fi] Loi gui lenh toi {url}: {exc}")
            return False

        if mode == "mock":
            self._apply_mock_command(payload)
            return True

        return False

    # ======================= VÒNG LẶP ĐỌC DỮ LIỆU =======================
    def _worker_loop(self) -> None:
        mock_tick = 0.0
        while self._running:
            mode = self.cfg.get("mode", "serial").lower()

            if mode == "serial":
                self._poll_serial()
            elif mode == "wifi":
                self._poll_wifi()
                time.sleep(float(self.cfg.get("poll_interval_sec", 1.5)))
            else:
                mock_tick += 0.15
                self._poll_mock(mock_tick)
                time.sleep(1.5)

    def _poll_serial(self) -> None:
        if time.time() < self._paused_until:
            if self._ser is not None:
                with self._lock:
                    if self._ser:
                        try:
                            self._ser.close()
                        except Exception:
                            pass
                        self._ser = None
            time.sleep(0.4)
            return

        if self._ser is None or not self._ser.is_open:
            port_cfg = str(self.cfg.get("serial_port", "AUTO")).strip()
            port = self.detect_esp32_port() if port_cfg.upper() == "AUTO" else port_cfg
            if not port:
                with self._lock:
                    self.state["bridge_connected"] = False
                    self.state["active_endpoint"] = "Chưa tìm thấy cổng COM"
                time.sleep(2.0)
                return

            try:
                baud = int(self.cfg.get("baudrate", 115200))
                ser = serial.Serial(port=port, baudrate=baud, timeout=0.05)
                ser.reset_input_buffer()
                with self._lock:
                    self._ser = ser
                    self._rx_partial = ""
                    self.state["bridge_connected"] = True
                    self.state["active_endpoint"] = f"USB Serial ({port})"
                print(f"[YoloUNO Bridge] Da ket noi USB Serial tai {port} ({baud} baud)")
                self.send_command({"cmd": "get_status"})
            except Exception as exc:
                with self._lock:
                    self.state["bridge_connected"] = False
                    self.state["active_endpoint"] = f"Lỗi mở {port}: {exc}"
                time.sleep(2.5)
                return

        try:
            # Đọc toàn bộ dữ liệu đang chờ trong buffer để luôn lấy gói MỚI NHẤT (0ms trễ hàng đợi FIFO)
            waiting = self._ser.in_waiting
            chunk = self._ser.read(waiting if waiting > 0 else 1)
            if not chunk:
                return
            if self._ser.in_waiting > 0:
                chunk += self._ser.read(self._ser.in_waiting)

            self._rx_partial += chunk.decode("utf-8", errors="ignore")
            if len(self._rx_partial) > 8192:
                self._rx_partial = self._rx_partial[-4096:]

            if "\n" not in self._rx_partial:
                return

            lines = self._rx_partial.split("\n")
            self._rx_partial = lines[-1]

            newest_data = None
            for raw_line in reversed(lines[:-1]):
                line = raw_line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        newest_data = json.loads(line)
                        break
                    except json.JSONDecodeError:
                        continue

            if newest_data is not None:
                port_name = self._ser.port if self._ser else "COM"
                self._ingest_json(newest_data, endpoint=f"USB Serial ({port_name})")
        except Exception as exc:
            print(f"[YoloUNO Serial] Mat ket noi: {exc}")
            with self._lock:
                self.state["bridge_connected"] = False
                if self._ser:
                    try:
                        self._ser.close()
                    except Exception:
                        pass
                    self._ser = None
            time.sleep(1.5)

    def _poll_wifi(self) -> None:
        ip = self.cfg.get("wifi_ip", "192.168.4.1").strip()
        url = f"http://{ip}/api/status"
        try:
            resp = self._http.get(url, timeout=1.5)
            if resp.ok:
                self._ingest_json(resp.json(), endpoint=f"Wi-Fi ({ip})")
                return
        except Exception:
            pass

        with self._lock:
            self.state["bridge_connected"] = False
            self.state["active_endpoint"] = f"Wi-Fi Offline ({ip})"

    def _poll_mock(self, tick: float) -> None:
        with self._lock:
            seq = int(self.state["seq"]) + 1
            temp = round(28.5 + 2.2 * math.sin(tick), 1)
            hum = round(62.0 + 6.0 * math.cos(tick * 0.7), 1)
            lux = round(140.0 + 80.0 * math.sin(tick * 0.5), 1)
            auto_mode = bool(self.state["auto_mode"])
            fan = self.state["fan"]
            light = self.state["light"]
            t_th = float(self.state["temp_threshold"])
            l_th = float(self.state["lux_threshold"])

            if auto_mode:
                fan = temp >= t_th
                light = lux <= l_th

            mock_payload = {
                "node1_online": True,
                "node1_mac": "AA:BB:CC:11:22:33",
                "seq": seq,
                "temperature": temp,
                "humidity": hum,
                "lux": lux,
                "fan": fan,
                "light": light,
                "auto_mode": auto_mode,
                "temp_threshold": t_th,
                "lux_threshold": l_th,
                "ip": "127.0.0.1 (Mock)",
                "mac": "DC:DA:0C:FF:EE:01",
            }
        self._ingest_json(mock_payload, endpoint="Chế độ Giả lập (Mock)")

    def _apply_mock_command(self, payload: Dict[str, Any]) -> None:
        cmd = payload.get("cmd")
        with self._lock:
            if cmd == "set_fan":
                self.state["auto_mode"] = False
                self.state["fan"] = bool(payload.get("value", False))
            elif cmd == "set_light":
                self.state["auto_mode"] = False
                self.state["light"] = bool(payload.get("value", False))
            elif cmd == "set_auto":
                self.state["auto_mode"] = bool(payload.get("value", True))
            elif cmd == "set_thresholds":
                if "temp" in payload:
                    self.state["temp_threshold"] = float(payload["temp"])
                if "lux" in payload:
                    self.state["lux_threshold"] = float(payload["lux"])
            elif cmd == "ai_update" and self.state["auto_mode"]:
                if not bool(payload.get("occupied", True)):
                    self.state["fan"] = False
                    self.state["light"] = False
            snapshot = dict(self.state)

        if self.on_telemetry:
            self.on_telemetry(snapshot)

    def _ingest_json(self, data: Dict[str, Any], endpoint: str) -> None:
        with self._lock:
            self.state["bridge_connected"] = True
            self.state["bridge_mode"] = self.cfg.get("mode", "serial")
            self.state["active_endpoint"] = endpoint
            self.state["node1_online"] = bool(data.get("node1_online", False))
            self.state["node1_mac"] = str(data.get("node1_mac", "--"))
            self.state["seq"] = int(data.get("seq", self.state["seq"]))
            self.state["temperature"] = float(data.get("temperature", 0.0))
            self.state["humidity"] = float(data.get("humidity", 0.0))
            self.state["lux"] = float(data.get("lux", 0.0))
            self.state["fan"] = bool(data.get("fan", False))
            self.state["light"] = bool(data.get("light", False))
            self.state["light_color"] = str(data.get("light_color", "OFF"))
            self.state["auto_mode"] = bool(data.get("auto_mode", True))
            self.state["temp_threshold"] = float(
                data.get("temp_threshold", self.state["temp_threshold"])
            )
            self.state["lux_threshold"] = float(
                data.get("lux_threshold", self.state["lux_threshold"])
            )
            self.state["ip"] = str(data.get("ip", "--"))
            self.state["mac"] = str(data.get("mac", "--"))
            self.state["last_update_ts"] = time.time()
            snapshot = dict(self.state)

        if self.on_telemetry:
            self.on_telemetry(snapshot)
