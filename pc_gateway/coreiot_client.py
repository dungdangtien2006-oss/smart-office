"""
Module Đồng bộ dữ liệu hai chiều với Server CoreIOT (`app.coreiot.io`) qua giao thức MQTT.
Đáp ứng đầy đủ các yếu tố công nghệ:
  - T08: Tổng hợp dữ liệu gửi lên CoreIOT & nhận lệnh điều khiển từ CoreIOT phân phối về YoloUNO
  - T11/T12/T15: Đồng bộ chuẩn ThingsBoard / CoreIOT MQTT Gateway API (`v1/gateway/*`) cho nhiều
    thiết bị con (Node 1 Cảm biến, Node 2 YoloUNO, AI Camera) VÀ đồng thời tương thích với
    Device API (`v1/devices/me/*`) để Dashboard CoreIOT cấu hình kiểu nào cũng hoạt động ngay!
"""

import json
import threading
import time
from typing import Any, Callable, Dict, Optional

import paho.mqtt.client as mqtt
import requests


class CoreIOTClient:
    def __init__(
        self,
        config: Dict[str, Any],
        on_remote_command: Optional[Callable[[Dict[str, Any], str], Any]] = None,
    ):
        self.cfg = config
        self.on_remote_command = on_remote_command

        self._lock = threading.Lock()
        self._client: Optional[mqtt.Client] = None
        self._running = False
        self._mqtt_connected = False
        self._http = requests.Session()
        self._rpc_thread: Optional[threading.Thread] = None

        self.status: Dict[str, Any] = {
            "enabled": bool(self.cfg.get("enabled", True)),
            "connected": False,
            "host": self.cfg.get("host", "app.coreiot.io"),
            "is_gateway_mode": bool(self.cfg.get("is_gateway_mode", True)),
            "tx_count": 0,
            "rx_rpc_count": 0,
            "last_error": "",
            "last_sync_ts": 0.0,
        }

    def _is_token_configured(self) -> bool:
        token = str(self.cfg.get("access_token", "")).strip()
        return bool(token) and token != "YOUR_COREIOT_ACCESS_TOKEN"

    def start(self) -> None:
        if not self.cfg.get("enabled", True):
            with self._lock:
                self.status["last_error"] = "Đang tắt đồng bộ CoreIOT trong cấu hình"
            return

        if not self._is_token_configured():
            with self._lock:
                self.status["connected"] = False
                self.status["last_error"] = "Chưa nhập Access Token của CoreIOT"
            print("[CoreIOT] Chua cau hinh Access Token -> Tam dung ket noi MQTT (co the nhap tren Dashboard)")
            return

        self.stop()
        self._running = True

        # Tương thích cả paho-mqtt 1.x và 2.x
        if hasattr(mqtt, "CallbackAPIVersion"):
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=f"SmartOffice_GW_{int(time.time())}")
        else:
            client = mqtt.Client(client_id=f"SmartOffice_GW_{int(time.time())}")

        token = str(self.cfg.get("access_token", "")).strip()
        client.username_pw_set(token)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(min_delay=2, max_delay=30)

        host = str(self.cfg.get("host", "app.coreiot.io")).strip()
        port = int(self.cfg.get("port", 1883))

        try:
            client.connect_async(host, port, keepalive=60)
            client.loop_start()
            self._client = client
            print(f"[CoreIOT] Dang ket noi MQTT toi {host}:{port} (tu dong dung HTTPS neu cong 1883 bi chan)...")
        except Exception as exc:
            with self._lock:
                self.status["connected"] = False
                self.status["last_error"] = str(exc)

        # Luồng dự phòng nhận RPC qua HTTPS nếu cổng MQTT 1883 bị tường lửa Wi-Fi chặn
        if self._rpc_thread is None or not self._rpc_thread.is_alive():
            self._rpc_thread = threading.Thread(target=self._http_rpc_loop, daemon=True)
            self._rpc_thread.start()

    def stop(self) -> None:
        self._running = False
        if self._client is not None:
            try:
                self._client.loop_stop()
                self._client.disconnect()
            except Exception:
                pass
            self._client = None
        with self._lock:
            self._mqtt_connected = False
            self.status["connected"] = False

    def reconfigure(self, host: str, port: int, access_token: str, is_gateway_mode: bool) -> None:
        self.cfg["enabled"] = True
        self.cfg["host"] = host.strip()
        self.cfg["port"] = int(port)
        self.cfg["access_token"] = access_token.strip()
        self.cfg["is_gateway_mode"] = bool(is_gateway_mode)
        with self._lock:
            self.status["host"] = self.cfg["host"]
            self.status["is_gateway_mode"] = self.cfg["is_gateway_mode"]
            self.status["last_error"] = ""
        self.start()

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self.status)

    # ======================= MQTT CALLBACKS =======================
    def _on_connect(self, client, userdata, flags, rc) -> None:
        if rc == 0:
            with self._lock:
                self._mqtt_connected = True
                self.status["connected"] = True
                self.status["last_error"] = ""
            print("[CoreIOT] Ket noi thanh cong toi Server CoreIOT!")

            # Đăng ký nhận RPC & Shared Attributes cho cả chế độ Device và Gateway
            client.subscribe("v1/devices/me/rpc/request/+")
            client.subscribe("v1/devices/me/attributes")

            if self.cfg.get("is_gateway_mode", True):
                client.subscribe("v1/gateway/rpc")
                client.subscribe("v1/gateway/attributes")
                # Thông báo các thiết bị con đã kết nối qua PC IoT Gateway
                sub_devs = self.cfg.get("sub_devices", {})
                for dev_name in sub_devs.values():
                    client.publish("v1/gateway/connect", json.dumps({"device": dev_name}), qos=1)
        else:
            err_map = {
                4: "Sai Access Token (Bad username/password)",
                5: "Không được cấp quyền (Not authorized - kiểm tra Access Token)",
            }
            msg = err_map.get(rc, f"Mã lỗi kết nối MQTT rc={rc}")
            with self._lock:
                self.status["connected"] = False
                self.status["last_error"] = msg
            print(f"[CoreIOT] Ket noi that bai: {msg}")

    def _on_disconnect(self, client, userdata, rc) -> None:
        with self._lock:
            self._mqtt_connected = False
            if rc != 0:
                self.status["last_error"] = f"MQTT tạm ngắt (rc={rc}), đang dùng HTTPS dự phòng..."

    def _on_message(self, client, userdata, msg) -> None:
        topic = msg.topic
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except Exception:
            return

        with self._lock:
            self.status["rx_rpc_count"] += 1

        # 1. Lệnh RPC từ CoreIOT Gateway API: {"device": "...", "id": 12, "data": {"method": "...", "params": ...}}
        if topic == "v1/gateway/rpc":
            dev_name = payload.get("device", "")
            req_id = payload.get("id")
            rpc_data = payload.get("data", {})
            method = rpc_data.get("method", "")
            params = rpc_data.get("params")
            result = self._dispatch_rpc(method, params, source=f"CoreIOT Gateway RPC ({dev_name})")
            resp = {"device": dev_name, "id": req_id, "data": result}
            client.publish("v1/gateway/rpc", json.dumps(resp), qos=1)
            return

        # 2. Lệnh RPC trực tiếp trên Device Token: topic = v1/devices/me/rpc/request/<id>
        if topic.startswith("v1/devices/me/rpc/request/"):
            req_id = topic.rsplit("/", 1)[-1]
            method = payload.get("method", "")
            params = payload.get("params")
            result = self._dispatch_rpc(method, params, source="CoreIOT Device RPC")
            client.publish(f"v1/devices/me/rpc/response/{req_id}", json.dumps(result), qos=1)
            return

        # 3. Đồng bộ Shared Attributes từ CoreIOT
        if topic == "v1/gateway/attributes":
            attrs = payload.get("data", {})
            self._handle_shared_attributes(attrs, source="CoreIOT Gateway Attributes")
        elif topic == "v1/devices/me/attributes":
            self._handle_shared_attributes(payload, source="CoreIOT Shared Attributes")

    # ======================= XỬ LÝ LỆNH ĐIỀU KHIỂN HAI CHIỀU =======================
    def _dispatch_rpc(self, method: str, params: Any, source: str) -> Dict[str, Any]:
        m = str(method).strip().lower()
        print(f"[CoreIOT RX] Method={method} | Params={params} | Source={source}")

        cmd_payload: Optional[Dict[str, Any]] = None

        # Hỗ trợ linh hoạt mọi tên method phổ biến trên CoreIOT Switch / Knob Widget
        if m in ("setfan", "setvaluefan", "set_fan", "fan"):
            cmd_payload = {"cmd": "set_fan", "value": self._to_bool(params)}
        elif m in ("setlight", "setvaluelight", "set_light", "setled", "light"):
            cmd_payload = {"cmd": "set_light", "value": self._to_bool(params)}
        elif m in ("setlightcolor", "set_light_color", "lightcolor"):
            cmd_payload = {"cmd": "set_light_color", "color": str(params).strip().upper()}
        elif m in ("setauto", "setautomode", "setvalueauto", "set_auto", "automode"):
            cmd_payload = {"cmd": "set_auto", "value": self._to_bool(params)}
        elif m in ("settempthreshold", "set_temp_threshold"):
            cmd_payload = {"cmd": "set_thresholds", "temp": float(params)}
        elif m in ("setluxthreshold", "set_lux_threshold"):
            cmd_payload = {"cmd": "set_thresholds", "lux": float(params)}
        elif m == "setgpio" and isinstance(params, dict):
            pin = int(params.get("pin", 0))
            enabled = self._to_bool(params.get("enabled", False))
            if pin in (2, 5):
                cmd_payload = {"cmd": "set_fan", "value": enabled}
            elif pin in (3, 6):
                cmd_payload = {"cmd": "set_light", "value": enabled}

        if cmd_payload and self.on_remote_command:
            state = self.on_remote_command(cmd_payload, f"{source}: {method}({params})")
            return {"success": True, "state": state}

        # Các lệnh get* của Switch Widget trên CoreIOT khi vừa mở Dashboard
        if self.on_remote_command:
            state = self.on_remote_command({"cmd": "query_only"}, "")
            if m in ("getfan", "getvaluefan"):
                return state.get("fan", False)  # type: ignore
            if m in ("getlight", "getvaluelight", "getled"):
                return state.get("light", False)  # type: ignore
            if m in ("getauto", "getautomode", "getvalueauto"):
                return state.get("auto_mode", True)  # type: ignore

        return {"success": True, "method": method}

    def _handle_shared_attributes(self, attrs: Dict[str, Any], source: str) -> None:
        if not isinstance(attrs, dict) or not self.on_remote_command:
            return
        if "fan" in attrs:
            self.on_remote_command({"cmd": "set_fan", "value": self._to_bool(attrs["fan"])}, source)
        if "light" in attrs:
            self.on_remote_command({"cmd": "set_light", "value": self._to_bool(attrs["light"])}, source)
        if "auto_mode" in attrs:
            self.on_remote_command({"cmd": "set_auto", "value": self._to_bool(attrs["auto_mode"])}, source)
        if "temp_threshold" in attrs or "lux_threshold" in attrs:
            cmd: Dict[str, Any] = {"cmd": "set_thresholds"}
            if "temp_threshold" in attrs:
                cmd["temp"] = float(attrs["temp_threshold"])
            if "lux_threshold" in attrs:
                cmd["lux"] = float(attrs["lux_threshold"])
            self.on_remote_command(cmd, source)

    @staticmethod
    def _to_bool(val: Any) -> bool:
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return val != 0
        if isinstance(val, str):
            return val.strip().lower() in ("true", "1", "on", "yes")
        if isinstance(val, dict) and "value" in val:
            return CoreIOTClient._to_bool(val["value"])
        return bool(val)

    # ======================= DỰ PHÒNG HTTPS KHI CỔNG 1883 BỊ CHẶN =======================
    def _http_rpc_loop(self) -> None:
        while self._running:
            with self._lock:
                mqtt_ok = self._mqtt_connected
            if mqtt_ok or not self._is_token_configured():
                time.sleep(2.0)
                continue

            host = str(self.cfg.get("host", "app.coreiot.io")).strip()
            token = str(self.cfg.get("access_token", "")).strip()
            try:
                url = f"https://{host}/api/v1/{token}/rpc?timeout=5000"
                resp = self._http.get(url, timeout=7.0)
                if resp.status_code == 200 and resp.text.strip():
                    data = resp.json()
                    req_id = data.get("id")
                    method = data.get("method", "")
                    params = data.get("params")
                    with self._lock:
                        self.status["rx_rpc_count"] += 1
                    result = self._dispatch_rpc(method, params, source="CoreIOT HTTPS RPC")
                    if req_id is not None:
                        self._http.post(
                            f"https://{host}/api/v1/{token}/rpc/{req_id}",
                            json=result,
                            timeout=3.0,
                        )
            except Exception:
                time.sleep(2.0)

    def _publish_via_https(self, combined_telemetry: Dict[str, Any], client_attrs: Dict[str, Any]) -> bool:
        host = str(self.cfg.get("host", "app.coreiot.io")).strip()
        token = str(self.cfg.get("access_token", "")).strip()
        try:
            r1 = self._http.post(
                f"https://{host}/api/v1/{token}/telemetry",
                json=combined_telemetry,
                timeout=3.0,
            )
            if r1.status_code in (200, 204):
                self._http.post(
                    f"https://{host}/api/v1/{token}/attributes",
                    json=client_attrs,
                    timeout=3.0,
                )
                with self._lock:
                    self.status["connected"] = True
                    self.status["last_error"] = ""
                    self.status["tx_count"] += 1
                    self.status["last_sync_ts"] = time.time()
                return True
            with self._lock:
                self.status["connected"] = False
                self.status["last_error"] = f"CoreIOT HTTPS lỗi HTTP {r1.status_code} (kiểm tra Access Token)"
        except Exception as exc:
            with self._lock:
                self.status["connected"] = False
                self.status["last_error"] = f"Không kết nối được {host} ({exc})"
        return False

    # ======================= ĐẨY DỮ LIỆU LÊN COREIOT =======================
    def publish_system_state(self, yolo_state: Dict[str, Any], ai_state: Dict[str, Any]) -> None:
        if not self.cfg.get("enabled", True) or not self._is_token_configured():
            return

        with self._lock:
            mqtt_ok = self._mqtt_connected

        ts_ms = int(time.time() * 1000)

        # 1. Dữ liệu Telemetry & Attributes tổng hợp
        combined_telemetry = {
            "temperature": yolo_state.get("temperature", 0.0),
            "humidity": yolo_state.get("humidity", 0.0),
            "lux": yolo_state.get("lux", 0.0),
            "fan": yolo_state.get("fan", False),
            "light": yolo_state.get("light", False),
            "light_color": yolo_state.get("light_color", "OFF"),
            "auto_mode": yolo_state.get("auto_mode", True),
            "occupied": ai_state.get("occupied", False),
            "person_count": ai_state.get("person_count", 0),
            "ai_fps": ai_state.get("fps", 0.0),
            "ai_engine": ai_state.get("engine", "OpenCV"),
            "node1_online": yolo_state.get("node1_online", False),
            "temp_threshold": yolo_state.get("temp_threshold", 29.0),
            "lux_threshold": yolo_state.get("lux_threshold", 150.0),
        }
        client_attrs = {
            "fan": combined_telemetry["fan"],
            "light": combined_telemetry["light"],
            "light_color": combined_telemetry["light_color"],
            "auto_mode": combined_telemetry["auto_mode"],
            "yolouno_ip": yolo_state.get("ip", "--"),
            "bridge_endpoint": yolo_state.get("active_endpoint", "--"),
        }

        # Nếu MQTT (cổng 1883) chưa kết nối được (ví dụ Wi-Fi trường chặn cổng 1883) -> tự động đẩy qua HTTPS (cổng 443)
        if not mqtt_ok or self._client is None:
            self._publish_via_https(combined_telemetry, client_attrs)
            return

        self._client.publish("v1/devices/me/telemetry", json.dumps(combined_telemetry))
        self._client.publish("v1/devices/me/attributes", json.dumps(client_attrs))

        # 2. Nếu bật chuẩn IoT Gateway Mode (T15): đồng bộ từng thiết bị con qua `v1/gateway/telemetry`
        if self.cfg.get("is_gateway_mode", True):
            sub_devs = self.cfg.get("sub_devices", {})
            sensor_dev = sub_devs.get("sensor_node", "SmartOffice_Sensor_Node1")
            control_dev = sub_devs.get("control_node", "SmartOffice_YoloUNO_Node2")
            ai_dev = sub_devs.get("ai_node", "SmartOffice_AI_Camera")

            gw_payload = {
                sensor_dev: [
                    {
                        "ts": ts_ms,
                        "values": {
                            "temperature": yolo_state.get("temperature", 0.0),
                            "humidity": yolo_state.get("humidity", 0.0),
                            "lux": yolo_state.get("lux", 0.0),
                            "online": yolo_state.get("node1_online", False),
                            "seq": yolo_state.get("seq", 0),
                        },
                    }
                ],
                control_dev: [
                    {
                        "ts": ts_ms,
                        "values": {
                            "fan": yolo_state.get("fan", False),
                            "light": yolo_state.get("light", False),
                            "light_color": yolo_state.get("light_color", "OFF"),
                            "auto_mode": yolo_state.get("auto_mode", True),
                            "temp_threshold": yolo_state.get("temp_threshold", 29.0),
                            "lux_threshold": yolo_state.get("lux_threshold", 150.0),
                        },
                    }
                ],
                ai_dev: [
                    {
                        "ts": ts_ms,
                        "values": {
                            "occupied": ai_state.get("occupied", False),
                            "person_count": ai_state.get("person_count", 0),
                            "confidence": ai_state.get("confidence_max", 0.0),
                            "fps": ai_state.get("fps", 0.0),
                        },
                    }
                ],
            }
            self._client.publish("v1/gateway/telemetry", json.dumps(gw_payload))

        with self._lock:
            self.status["tx_count"] += 1
            self.status["last_sync_ts"] = time.time()

    def publish_camera_frame(self, thumb_b64: str) -> None:
        """Đẩy ảnh thumbnail Base64 nhẹ (~5-7KB) lên CoreIOT để xem được Camera cả từ xa."""
        if not thumb_b64 or not self.cfg.get("enabled", True) or not self._is_token_configured():
            return
        payload = {"camera_frame": thumb_b64}
        with self._lock:
            mqtt_ok = self._mqtt_connected
        if mqtt_ok and self._client is not None:
            self._client.publish("v1/devices/me/telemetry", json.dumps(payload))
        else:
            host = str(self.cfg.get("host", "app.coreiot.io")).strip()
            token = str(self.cfg.get("access_token", "")).strip()
            try:
                self._http.post(f"https://{host}/api/v1/{token}/telemetry", json=payload, timeout=3.0)
            except Exception:
                pass
