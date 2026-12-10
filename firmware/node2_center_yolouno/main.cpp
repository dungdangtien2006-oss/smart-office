/**
 * ============================================================================
 * HỆ THỐNG SMART OFFICE IoT - MÔ HÌNH QUA IoT GATEWAY
 * NODE 2: NODE TRUNG TÂM ĐIỀU KHIỂN (YoloUNO / ESP32-S3) - PlatformIO
 * ============================================================================
 * Phần cứng & Đấu nối (theo sơ đồ mạch):
 *   - Vi điều khiển : YoloUNO (ESP32-S3)
 *   - Module Relay (Quạt):
 *       + IN1 -> Chân D2 (GPIO 5 trên YoloUNO) -> Điều khiển Quạt mini 5V (Tải
 * 1)
 *   - Module Đèn Giao Thông 3 màu (HCMUT/OhStem Grove 4-pin, cắm cổng D3-D4):
 *       + Chân A -> D3 (GPIO 6), Chân B -> D4 (GPIO 7)
 *       + Bảng chân trị in trên mạch (AB-LED): 00=OFF, 01=YEL, 10=GRN, 11=RED
 *       + Tự động đổi màu theo ánh sáng: lux < 50 -> ĐỎ | 50 <= lux <= 100 ->
 * VÀNG | lux > 100 -> XANH
 *
 * Chức năng chính:
 *   1. Nhận dữ liệu Nhiệt độ, Độ ẩm, Ánh sáng không dây từ Node 1 qua ESP-NOW
 * (T06)
 *   2. Chạy WebServer cục bộ hiển thị & điều khiển Đèn/Quạt/Chế độ Auto-Manual
 * (T07)
 *   3. Điều khiển Quạt (D2) và Đèn 3 màu theo ánh sáng (Grove D3-D4)
 *   4. Giao tiếp song công (2 chiều) với PC IoT Gateway qua:
 *        - Cáp USB-C Serial (JSON 115200 baud) HOẶC
 *        - Wi-Fi REST API (/api/status & /api/control)
 * ============================================================================
 */

#include <Arduino.h>
#include <WebServer.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>

// ======================= CẤU HÌNH CHÂN RELAY & ĐÈN 3 MÀU YOLOUNO
// ======================= Trên mạch YoloUNO (ESP32-S3): D2 = GPIO 5, cổng Grove
// D3-D4: D3 = GPIO 6, D4 = GPIO 7
#ifndef PIN_RELAY_FAN
#ifdef D2
#define PIN_RELAY_FAN D2
#else
#define PIN_RELAY_FAN 5
#endif
#endif

// Module đèn giao thông 3 màu (AB-LED: 00=OFF, 01=YEL, 10=GRN, 11=RED)
// Nếu màu Vàng và Xanh bị ngược nhau, chỉ cần đổi chỗ 6 và 7
#ifndef PIN_TRAFFIC_A
#define PIN_TRAFFIC_A 6 // D3 trên cổng Grove D3-D4
#endif

#ifndef PIN_TRAFFIC_B
#define PIN_TRAFFIC_B 7 // D4 trên cổng Grove D3-D4
#endif

enum TrafficColor : uint8_t {
  LIGHT_OFF = 0,    // AB = 00 -> OFF
  LIGHT_YELLOW = 1, // AB = 01 -> YEL
  LIGHT_GREEN = 2,  // AB = 10 -> GRN
  LIGHT_RED = 3     // AB = 11 -> RED
};

// Module Relay 2 kênh 5V thông dụng kích mức THẤP (LOW = Đóng tiếp điểm NO,
// HIGH = Ngắt). Đổi thành false nếu module relay của bạn kích mức CAO (Active
// HIGH).
#define RELAY_ACTIVE_LOW true

// ======================= CẤU HÌNH WI-FI =======================
// Điền Wi-Fi phòng học / văn phòng / hotspot điện thoại để truy cập WebServer &
// Wi-Fi Gateway
const char *WIFI_STA_SSID = "dat";
const char *WIFI_STA_PASS = "25012006";

// YoloUNO đồng thời phát Access Point riêng để:
// 1. Node 1 (ESP32-C3) tự động quét và đồng bộ đúng kênh Wi-Fi cho ESP-NOW
// 2. Có thể mở trực tiếp WebServer tại http://192.168.4.1 ngay cả khi không có
// Router!
const char *WIFI_AP_SSID = "SmartOffice_YoloUNO";
const char *WIFI_AP_PASS = "12345678";

// ======================= CẤU TRÚC GÓI TIN ESP-NOW =======================
typedef struct __attribute__((packed)) {
  uint8_t node_id;
  uint32_t seq;
  float temperature;
  float humidity;
  float lux;
  uint8_t sensor_status;
} sensor_packet_t;

// ======================= BIẾN TRẠNG THÁI HỆ THỐNG =======================
WebServer server(80);

volatile bool newEspNowFlag = false;
sensor_packet_t latestPacket = {1, 0, 0.0f, 0.0f, 0.0f, 0};
char senderMacStr[18] = "Chua ket noi";
unsigned long lastEspNowRxMs = 0;

bool fanState = false;               // Trạng thái Quạt (D2)
bool lightState = false;             // Trạng thái Đèn 3 màu (Grove D3-D4)
TrafficColor lightColor = LIGHT_OFF; // Màu hiện tại của đèn 3 màu
bool manualColorLock =
    false; // true = đang khóa 1 màu thủ công, false = tự đổi màu theo lux
bool autoMode = true; // true = Tự động thông minh, false = Thủ công

// Trạng thái AI Webcam do PC IoT Gateway gửi xuống
bool aiConnected = false;
bool aiOccupied = true; // Mặc định coi như có người khi chưa nối PC Gateway
int aiPersonCount = 0;
unsigned long lastAiUpdateMs = 0;

// Ngưỡng điều khiển tự động
float tempThreshold = 29.0f; // >= 29.0*C bật quạt
float luxThreshold = 150.0f; // <= 150 lux bật đèn

unsigned long lastSerialTxMs = 0;
String serialRxBuffer = "";

// ======================= HÀM ĐIỀU KHIỂN RELAY & ĐÈN 3 MÀU
// =======================
const char *trafficColorName(TrafficColor c) {
  switch (c) {
  case LIGHT_RED:
    return "RED";
  case LIGHT_YELLOW:
    return "YELLOW";
  case LIGHT_GREEN:
    return "GREEN";
  default:
    return "OFF";
  }
}

TrafficColor colorForLux(float lux) {
  if (lux < 50.0f)
    return LIGHT_RED; // lux < 50 -> ĐỎ
  if (lux <= 100.0f)
    return LIGHT_YELLOW; // 50 <= lux <= 100 -> VÀNG
  return LIGHT_GREEN;    // lux > 100 -> XANH
}

void applyRelayHardware() {
  if (RELAY_ACTIVE_LOW) {
    digitalWrite(PIN_RELAY_FAN, fanState ? HIGH : LOW);
  } else {
    digitalWrite(PIN_RELAY_FAN, fanState ? LOW : HIGH);
  }

  // Xuất 2 bit (A, B) cho module đèn giao thông (00=OFF, 01=YEL, 10=GRN,
  // 11=RED)
  TrafficColor active = lightState ? lightColor : LIGHT_OFF;
  uint8_t bitA = ((uint8_t)active >> 1) & 0x01;
  uint8_t bitB = ((uint8_t)active) & 0x01;
  digitalWrite(PIN_TRAFFIC_A, bitA ? HIGH : LOW);
  digitalWrite(PIN_TRAFFIC_B, bitB ? HIGH : LOW);
}

void setFan(bool state) {
  fanState = state;
  applyRelayHardware();
}

void setLightColor(TrafficColor color) {
  lightColor = color;
  lightState = (color != LIGHT_OFF);
  applyRelayHardware();
}

void setLight(bool state) {
  if (!state) {
    setLightColor(LIGHT_OFF);
  } else {
    setLightColor(colorForLux(latestPacket.lux));
  }
}

bool isNode1Online() {
  return (lastEspNowRxMs > 0) && (millis() - lastEspNowRxMs <= 10000);
}

bool isAiActive() {
  return aiConnected && (millis() - lastAiUpdateMs <= 15000);
}

// ======================= LOGIC TỰ ĐỘNG THÔNG MINH =======================
void evaluateAutoControl() {
  // Nếu đèn đang BẬT và không bị khóa màu thủ công -> luôn tự động đổi màu theo
  // lux
  if (lightState && !manualColorLock && isNode1Online() &&
      (latestPacket.sensor_status & 0x02) != 0) {
    TrafficColor targetColor = colorForLux(latestPacket.lux);
    if (lightColor != targetColor) {
      setLightColor(targetColor);
    }
  }

  if (!autoMode)
    return;

  // Nếu PC Gateway đang gửi trạng thái AI Webcam và phát hiện KHÔNG CÓ NGƯỜI ->
  // Tắt tiết kiệm điện
  if (isAiActive() && !aiOccupied) {
    if (fanState || lightState) {
      setFan(false);
      setLight(false);
    }
    return;
  }

  // Nếu chưa có dữ liệu cảm biến từ Node 1 thì giữ nguyên trạng thái an toàn
  if (!isNode1Online())
    return;

  float t = latestPacket.temperature;
  float l = latestPacket.lux;

  // Điều khiển Quạt theo nhiệt độ (có trễ hysteresis 0.5*C chống đóng/ngắt liên
  // tục)
  if ((latestPacket.sensor_status & 0x01) != 0) {
    if (!fanState && t >= tempThreshold) {
      setFan(true);
    } else if (fanState && t <= (tempThreshold - 0.5f)) {
      setFan(false);
    }
  }

  // Điều khiển Đèn 3 màu theo ánh sáng:
  //   lux < 50        -> ĐỎ   (11)
  //   50 <= lux <= 100 -> VÀNG (01)
  //   lux > 100       -> XANH (10)
  if ((latestPacket.sensor_status & 0x02) != 0) {
    TrafficColor targetColor = colorForLux(l);
    if (!lightState || lightColor != targetColor) {
      setLightColor(targetColor);
    }
  }
}

// ======================= CALLBACK NHẬN DỮ LIỆU ESP-NOW =======================
#if defined(ESP_ARDUINO_VERSION) &&                                            \
    ESP_ARDUINO_VERSION >= ESP_ARDUINO_VERSION_VAL(3, 0, 0)
void onDataRecv(const esp_now_recv_info_t *recv_info,
                const uint8_t *incomingData, int len) {
  if (len == sizeof(sensor_packet_t)) {
    memcpy((void *)&latestPacket, incomingData, sizeof(sensor_packet_t));
    const uint8_t *mac = recv_info->src_addr;
    snprintf(senderMacStr, sizeof(senderMacStr),
             "%02X:%02X:%02X:%02X:%02X:%02X", mac[0], mac[1], mac[2], mac[3],
             mac[4], mac[5]);
    lastEspNowRxMs = millis();
    newEspNowFlag = true;
  }
}
#else
void onDataRecv(const uint8_t *mac, const uint8_t *incomingData, int len) {
  if (len == sizeof(sensor_packet_t)) {
    memcpy((void *)&latestPacket, incomingData, sizeof(sensor_packet_t));
    snprintf(senderMacStr, sizeof(senderMacStr),
             "%02X:%02X:%02X:%02X:%02X:%02X", mac[0], mac[1], mac[2], mac[3],
             mac[4], mac[5]);
    lastEspNowRxMs = millis();
    newEspNowFlag = true;
  }
}
#endif

// ======================= TẠO CHUỖI JSON TRẠNG THÁI =======================
String buildStatusJson() {
  String ipStr = (WiFi.status() == WL_CONNECTED) ? WiFi.localIP().toString()
                                                 : WiFi.softAPIP().toString();

  char buf[560];
  snprintf(buf, sizeof(buf),
           "{\"type\":\"telemetry\","
           "\"node1_online\":%s,"
           "\"node1_mac\":\"%s\","
           "\"seq\":%lu,"
           "\"temperature\":%.1f,"
           "\"humidity\":%.1f,"
           "\"lux\":%.1f,"
           "\"sensor_status\":%u,"
           "\"fan\":%s,"
           "\"light\":%s,"
           "\"light_color\":\"%s\","
           "\"auto_mode\":%s,"
           "\"ai_active\":%s,"
           "\"ai_occupied\":%s,"
           "\"person_count\":%d,"
           "\"temp_threshold\":%.1f,"
           "\"lux_threshold\":%.1f,"
           "\"wifi_channel\":%d,"
           "\"ip\":\"%s\","
           "\"mac\":\"%s\"}",
           isNode1Online() ? "true" : "false", senderMacStr,
           (unsigned long)latestPacket.seq, latestPacket.temperature,
           latestPacket.humidity, latestPacket.lux, latestPacket.sensor_status,
           fanState ? "true" : "false", lightState ? "true" : "false",
           trafficColorName(lightState ? lightColor : LIGHT_OFF),
           autoMode ? "true" : "false", isAiActive() ? "true" : "false",
           aiOccupied ? "true" : "false", aiPersonCount, tempThreshold,
           luxThreshold, WiFi.channel(), ipStr.c_str(),
           WiFi.macAddress().c_str());
  return String(buf);
}

void sendTelemetrySerial() {
  // Trên ESP32-S3 Native USB CDC, chỉ ghi khi cổng USB đang có máy tính kết nối
  // và còn trống buffer (>= 64 byte) để vừa không bị rớt gói vừa không block
  // WebServer
  if (!Serial)
    return;
  if (Serial.availableForWrite() >= 64) {
    Serial.println(buildStatusJson());
  }
}

// ======================= XỬ LÝ LỆNH JSON TỪ PC GATEWAY / REST
// ======================= Parser JSON gọn nhẹ không cần cài thêm thư viện
// ArduinoJson
bool extractBoolField(const String &json, const char *key, bool &outVal) {
  String pattern = String("\"") + key + "\":";
  int idx = json.indexOf(pattern);
  if (idx < 0)
    return false;
  String tail = json.substring(idx + pattern.length());
  tail.trim();
  if (tail.startsWith("true") || tail.startsWith("1")) {
    outVal = true;
    return true;
  }
  if (tail.startsWith("false") || tail.startsWith("0")) {
    outVal = false;
    return true;
  }
  return false;
}

bool extractFloatField(const String &json, const char *key, float &outVal) {
  String pattern = String("\"") + key + "\":";
  int idx = json.indexOf(pattern);
  if (idx < 0)
    return false;
  String tail = json.substring(idx + pattern.length());
  tail.trim();
  outVal = tail.toFloat();
  return true;
}

bool extractStringField(const String &json, const char *key, String &outVal) {
  String pattern = String("\"") + key + "\":\"";
  int idx = json.indexOf(pattern);
  if (idx < 0)
    return false;
  int start = idx + pattern.length();
  int end = json.indexOf("\"", start);
  if (end < 0)
    return false;
  outVal = json.substring(start, end);
  return true;
}

void processCommandJson(const String &jsonLine) {
  String cmd = "";
  extractStringField(jsonLine, "cmd", cmd);

  bool bVal = false;
  float fVal = 0.0f;
  bool stateChanged = false;

  if (cmd == "set_fan") {
    if (extractBoolField(jsonLine, "value", bVal)) {
      autoMode = false; // Chuyển sang Manual khi người dùng điều khiển tay
      setFan(bVal);
      stateChanged = true;
    }
  } else if (cmd == "set_light") {
    if (extractBoolField(jsonLine, "value", bVal)) {
      autoMode = false;
      manualColorLock =
          false; // Bật lại đèn -> tiếp tục tự động đổi màu theo ánh sáng (lux)
      setLight(bVal);
      stateChanged = true;
    }
  } else if (cmd == "set_light_color") {
    String colorStr = "";
    if (extractStringField(jsonLine, "color", colorStr)) {
      autoMode = false;
      colorStr.toUpperCase();
      if (colorStr == "RED") {
        manualColorLock = true;
        setLightColor(LIGHT_RED);
      } else if (colorStr == "YELLOW") {
        manualColorLock = true;
        setLightColor(LIGHT_YELLOW);
      } else if (colorStr == "GREEN") {
        manualColorLock = true;
        setLightColor(LIGHT_GREEN);
      } else {
        manualColorLock = false;
        setLightColor(LIGHT_OFF);
      }
      stateChanged = true;
    }
  } else if (cmd == "set_auto") {
    if (extractBoolField(jsonLine, "value", bVal)) {
      autoMode = bVal;
      if (autoMode)
        manualColorLock = false;
      evaluateAutoControl();
      stateChanged = true;
    }
  } else if (cmd == "set_thresholds") {
    if (extractFloatField(jsonLine, "temp", fVal) && fVal > 10.0f &&
        fVal < 60.0f) {
      tempThreshold = fVal;
    }
    if (extractFloatField(jsonLine, "lux", fVal) && fVal >= 0.0f &&
        fVal < 5000.0f) {
      luxThreshold = fVal;
    }
    evaluateAutoControl();
    stateChanged = true;
  } else if (cmd == "ai_update") {
    if (extractBoolField(jsonLine, "occupied", bVal)) {
      aiOccupied = bVal;
    }
    if (extractFloatField(jsonLine, "person_count", fVal)) {
      aiPersonCount = (int)fVal;
    }
    aiConnected = true;
    lastAiUpdateMs = millis();
    evaluateAutoControl();
    stateChanged = true;
  } else if (cmd == "set_all") {
    // Cho phép cập nhật nhiều trường cùng lúc
    if (extractBoolField(jsonLine, "auto_mode", bVal))
      autoMode = bVal;
    if (!autoMode) {
      if (extractBoolField(jsonLine, "fan", bVal))
        setFan(bVal);
      if (extractBoolField(jsonLine, "light", bVal))
        setLight(bVal);
    } else {
      evaluateAutoControl();
    }
    stateChanged = true;
  } else if (cmd == "get_status") {
    stateChanged = true;
  }

  if (stateChanged) {
    sendTelemetrySerial();
  }
}

void pollSerialCommands() {
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      serialRxBuffer.trim();
      if (serialRxBuffer.startsWith("{") && serialRxBuffer.endsWith("}")) {
        processCommandJson(serialRxBuffer);
      }
      serialRxBuffer = "";
    } else {
      if (serialRxBuffer.length() < 512) {
        serialRxBuffer += c;
      } else {
        serialRxBuffer = "";
      }
    }
  }
}

// ======================= GIAO DIỆN WEBSERVER CỤC BỘ (T07)
// =======================
const char INDEX_HTML[] PROGMEM = R"rawliteral(
<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>YoloUNO Local Server - Smart Office IoT</title>
  <style>
    :root { --bg:#0f172a; --card:#1e293b; --accent:#38bdf8; --ok:#22c55e; --off:#64748b; --warn:#f59e0b; --text:#f8fafc; }
    * { box-sizing:border-box; margin:0; padding:0; font-family:system-ui,-apple-system,sans-serif; }
    body { background:var(--bg); color:var(--text); padding:20px; max-width:860px; margin:0 auto; }
    header { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:20px; padding-bottom:14px; border-bottom:1px solid #334155; }
    h1 { font-size:1.35rem; color:var(--accent); }
    .badge { padding:5px 12px; border-radius:999px; font-size:0.8rem; font-weight:600; background:#334155; }
    .badge.online { background:rgba(34,197,94,0.2); color:var(--ok); border:1px solid var(--ok); }
    .badge.offline { background:rgba(245,158,11,0.2); color:var(--warn); border:1px solid var(--warn); }
    .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:14px; margin-bottom:20px; }
    .card { background:var(--card); border:1px solid #334155; border-radius:14px; padding:18px; }
    .label { font-size:0.85rem; color:#94a3b8; margin-bottom:6px; }
    .val { font-size:2rem; font-weight:700; }
    .unit { font-size:0.95rem; color:#94a3b8; font-weight:400; }
    .controls { display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:14px; }
    .ctrl-row { display:flex; justify-content:space-between; align-items:center; margin-top:10px; }
    button { cursor:pointer; border:none; border-radius:10px; padding:10px 18px; font-weight:600; font-size:0.95rem; transition:0.2s; color:#fff; background:#475569; }
    button.active { background:var(--ok); box-shadow:0 0 12px rgba(34,197,94,0.4); }
    button.auto-btn.active { background:#0284c7; box-shadow:0 0 12px rgba(56,189,248,0.4); }
    .threshold-box { display:flex; gap:8px; margin-top:10px; align-items:center; }
    input[type=number] { width:80px; padding:7px; border-radius:8px; border:1px solid #475569; background:#0f172a; color:#fff; }
    footer { margin-top:22px; font-size:0.8rem; color:#64748b; text-align:center; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Smart Office IoT — YoloUNO WebServer</h1>
      <div style="font-size:0.82rem;color:#94a3b8;margin-top:4px;">ESP-NOW Receiver &bull; Local Control (D2 Quạt / D3-D4 Đèn 3 màu)</div>
    </div>
    <span id="nodeBadge" class="badge offline">Node 1: Đang chờ...</span>
  </header>

  <div class="grid">
    <div class="card">
      <div class="label">Nhiệt độ (AHT20)</div>
      <div class="val"><span id="temp">--</span> <span class="unit">&deg;C</span></div>
    </div>
    <div class="card">
      <div class="label">Độ ẩm (AHT20)</div>
      <div class="val"><span id="hum">--</span> <span class="unit">%</span></div>
    </div>
    <div class="card">
      <div class="label">Ánh sáng (BH1750)</div>
      <div class="val"><span id="lux">--</span> <span class="unit">lux</span></div>
    </div>
    <div class="card">
      <div class="label">AI Webcam (PC Gateway)</div>
      <div class="val" style="font-size:1.35rem;margin-top:8px;" id="aiStatus">Độc lập</div>
      <div style="font-size:0.8rem;color:#94a3b8;margin-top:4px;" id="aiCount">Số người: --</div>
    </div>
  </div>

  <div class="controls">
    <div class="card">
      <div class="label">Chế độ vận hành</div>
      <div class="ctrl-row">
        <span id="modeText" style="font-weight:600;">Tự động (AUTO)</span>
        <button id="btnAuto" class="auto-btn" onclick="toggleAuto()">AUTO</button>
      </div>
      <div class="threshold-box">
        <span style="font-size:0.82rem;color:#94a3b8;">Ngưỡng &deg;C / Lux:</span>
        <input type="number" id="inTemp" step="0.5" value="29.0">
        <input type="number" id="inLux" step="10" value="150">
        <button style="padding:7px 12px;background:#0284c7;" onclick="saveThresh()">Lưu</button>
      </div>
    </div>

    <div class="card">
      <div class="label">Điều khiển Quạt &amp; Đèn 3 màu (Grove D3-D4)</div>
      <div class="ctrl-row">
        <span>Quạt mini 5V (Chân D2)</span>
        <button id="btnFan" onclick="toggleDevice('fan')">TẮT</button>
      </div>
      <div class="ctrl-row" style="margin-top:14px;">
        <span>Đèn 3 màu: <strong id="colorLabel">TẮT</strong></span>
        <button id="btnLight" onclick="toggleDevice('light')">TẮT</button>
      </div>
      <div style="display:flex;gap:6px;margin-top:10px;flex-wrap:wrap;">
        <button style="padding:6px 10px;font-size:0.8rem;background:#dc2626;" onclick="setColor('RED')">Đỏ (&lt;50)</button>
        <button style="padding:6px 10px;font-size:0.8rem;background:#ca8a04;" onclick="setColor('YELLOW')">Vàng (50-100)</button>
        <button style="padding:6px 10px;font-size:0.8rem;background:#16a34a;" onclick="setColor('GREEN')">Xanh (&gt;100)</button>
        <button style="padding:6px 10px;font-size:0.8rem;background:#475569;" onclick="setColor('OFF')">Tắt</button>
      </div>
    </div>
  </div>

  <footer id="metaInfo">YoloUNO ESP32-S3 &bull; Gói tin ESP-NOW #0</footer>

  <script>
    let curState = { fan:false, light:false, auto_mode:true };
    let editingInput = false;
    let isFetching = false;
    let isSendingCmd = false;
    let pollTimer = null;

    document.querySelectorAll('input').forEach(el => {
      el.addEventListener('focus', () => editingInput = true);
      el.addEventListener('blur',  () => editingInput = false);
    });

    function renderState(d) {
      curState = d;
      document.getElementById('temp').textContent = d.temperature.toFixed(1);
      document.getElementById('hum').textContent  = d.humidity.toFixed(1);
      document.getElementById('lux').textContent  = d.lux.toFixed(0);

      const badge = document.getElementById('nodeBadge');
      badge.textContent = d.node1_online ? 'Node 1 ESP-NOW: Online' : 'Node 1 ESP-NOW: Offline';
      badge.className = 'badge ' + (d.node1_online ? 'online' : 'offline');

      document.getElementById('aiStatus').textContent = d.ai_active
        ? (d.ai_occupied ? 'Có người' : 'Không có người')
        : 'Chạy độc lập';
      document.getElementById('aiCount').textContent = d.ai_active
        ? ('Số người phát hiện: ' + d.person_count)
        : 'Chưa kết nối AI Gateway';

      const btnFan = document.getElementById('btnFan');
      btnFan.textContent = d.fan ? 'ĐANG BẬT' : 'ĐANG TẮT';
      btnFan.className = d.fan ? 'active' : '';

      const btnLight = document.getElementById('btnLight');
      btnLight.textContent = d.light ? 'ĐANG BẬT' : 'ĐANG TẮT';
      btnLight.className = d.light ? 'active' : '';

      const colorMap = { RED:'ĐỎ', YELLOW:'VÀNG', GREEN:'XANH', OFF:'TẮT' };
      const colorCss = { RED:'#ef4444', YELLOW:'#facc15', GREEN:'#22c55e', OFF:'#94a3b8' };
      const cKey = d.light_color || 'OFF';
      const cEl = document.getElementById('colorLabel');
      cEl.textContent = colorMap[cKey] || 'TẮT';
      cEl.style.color = colorCss[cKey] || '#94a3b8';

      const btnAuto = document.getElementById('btnAuto');
      btnAuto.textContent = d.auto_mode ? 'AUTO: BẬT' : 'MANUAL';
      btnAuto.className = 'auto-btn ' + (d.auto_mode ? 'active' : '');
      document.getElementById('modeText').textContent = d.auto_mode ? 'Tự động (AUTO)' : 'Thủ công (MANUAL)';

      if (!editingInput) {
        document.getElementById('inTemp').value = d.temp_threshold;
        document.getElementById('inLux').value  = d.lux_threshold;
      }

      document.getElementById('metaInfo').textContent =
        `IP: ${d.ip} | MAC: ${d.mac} | Kênh Wi-Fi: ${d.wifi_channel} | Gói ESP-NOW #${d.seq}`;
    }

    function schedulePoll(ms = 400) {
      if (pollTimer) clearTimeout(pollTimer);
      pollTimer = setTimeout(fetchStatus, ms);
    }

    async function fetchStatus() {
      if (isFetching || isSendingCmd) { schedulePoll(200); return; }
      isFetching = true;
      try {
        const ctrl = new AbortController();
        const tId = setTimeout(() => ctrl.abort(), 1500);
        const r = await fetch('/api/status', { signal: ctrl.signal, cache: 'no-store' });
        clearTimeout(tId);
        if (r.ok && !isSendingCmd) {
          renderState(await r.json());
        }
      } catch (e) {}
      isFetching = false;
      schedulePoll(400);
    }

    async function sendCmd(payload) {
      isSendingCmd = true;
      if (pollTimer) clearTimeout(pollTimer);

      // Cập nhật giao diện tức thì (Optimistic UI) để phản hồi ngay lập tức
      if (payload.cmd === 'set_fan')         renderState({ ...curState, fan: payload.value, auto_mode: false });
      if (payload.cmd === 'set_light')       renderState({ ...curState, light: payload.value, auto_mode: false });
      if (payload.cmd === 'set_light_color') renderState({ ...curState, light: payload.color !== 'OFF', light_color: payload.color, auto_mode: false });
      if (payload.cmd === 'set_auto')        renderState({ ...curState, auto_mode: payload.value });

      try {
        const r = await fetch('/api/control', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload)
        });
        if (r.ok) {
          // Dùng luôn JSON trả về từ /api/control, không gọi thêm /api/status
          renderState(await r.json());
        }
      } catch (e) {}
      isSendingCmd = false;
      schedulePoll(300);
    }

    function toggleDevice(dev) {
      if (dev === 'fan')   sendCmd({cmd:'set_fan',   value:!curState.fan});
      if (dev === 'light') sendCmd({cmd:'set_light', value:!curState.light});
    }
    function setColor(color) {
      sendCmd({cmd:'set_light_color', color:color});
    }
    function toggleAuto() {
      sendCmd({cmd:'set_auto', value:!curState.auto_mode});
    }
    function saveThresh() {
      const t = parseFloat(document.getElementById('inTemp').value);
      const l = parseFloat(document.getElementById('inLux').value);
      sendCmd({cmd:'set_thresholds', temp:t, lux:l});
    }

    fetchStatus();
  </script>
</body>
</html>
)rawliteral";

void addCorsHeaders() {
  server.sendHeader("Access-Control-Allow-Origin", "*");
  server.sendHeader("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
  server.sendHeader("Access-Control-Allow-Headers", "Content-Type");
}

void setupWebServer() {
  server.on("/", HTTP_GET, []() {
    server.send_P(200, "text/html; charset=utf-8", INDEX_HTML);
  });

  server.on("/api/status", HTTP_GET, []() {
    addCorsHeaders();
    server.send(200, "application/json", buildStatusJson());
  });

  server.on("/api/control", HTTP_OPTIONS, []() {
    addCorsHeaders();
    server.send(204);
  });

  server.on("/api/control", HTTP_POST, []() {
    addCorsHeaders();
    if (server.hasArg("plain")) {
      processCommandJson(server.arg("plain"));
    }
    server.send(200, "application/json", buildStatusJson());
  });

  server.begin();
}

// ======================= SETUP & LOOP =======================
void setup() {
  Serial.begin(115200);
  Serial.setTxTimeoutMs(0); // QUAN TRỌNG: Không block WebServer khi cắm USB nhưng không mở Serial Monitor
  delay(500);

  // 1. Khởi tạo chân Relay Quạt (D2) & Đèn 3 màu (Grove D3-D4) ở trạng thái TẮT
  // an toàn
  pinMode(PIN_RELAY_FAN, OUTPUT);
  pinMode(PIN_TRAFFIC_A, OUTPUT);
  pinMode(PIN_TRAFFIC_B, OUTPUT);
  setFan(false);
  setLightColor(LIGHT_OFF);

  // 2. Cấu hình Wi-Fi chế độ kép AP + STA và tắt Modem Sleep để WebServer phản
  // hồi tức thì
  WiFi.mode(WIFI_AP_STA);
  WiFi.setSleep(false);
  esp_wifi_set_ps(WIFI_PS_NONE);

  // Kết nối Wi-Fi Router (nếu người dùng đã cấu hình SSID thực tế)
  if (strlen(WIFI_STA_SSID) > 0 &&
      strcmp(WIFI_STA_SSID, "YOUR_WIFI_SSID") != 0) {
    WiFi.begin(WIFI_STA_SSID, WIFI_STA_PASS);
    unsigned long startAttempt = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - startAttempt < 8000) {
      delay(250);
    }
    // Nếu sau 8s không nối được Router, ngắt tìm kiếm STA để không đảo kênh làm đứt ESP-NOW & lag WebServer AP!
    if (WiFi.status() != WL_CONNECTED) {
      WiFi.disconnect(false);
    }
  }

  // Phát Wi-Fi AP trên CÙNG KÊNH với Router (hoặc kênh 1 nếu chạy không Router)
  uint8_t activeChannel = (WiFi.status() == WL_CONNECTED) ? WiFi.channel() : 1;
  WiFi.softAP(WIFI_AP_SSID, WIFI_AP_PASS, activeChannel);

  // 3. Khởi tạo ESP-NOW nhận dữ liệu từ Node 1
  if (esp_now_init() == ESP_OK) {
    esp_now_register_recv_cb(onDataRecv);
  }

  // 4. Khởi động WebServer cục bộ cổng 80
  setupWebServer();

  // Gửi ngay bản tin thông tin khởi động lên Serial
  sendTelemetrySerial();
}

void loop() {
  // Xử lý HTTP WebServer cục bộ & REST API cho PC Gateway
  server.handleClient();

  // Đọc lệnh điều khiển JSON từ PC IoT Gateway qua cáp USB Serial
  pollSerialCommands();

  // Khi vừa nhận gói ESP-NOW mới từ Node 1
  if (newEspNowFlag) {
    newEspNowFlag = false;
    evaluateAutoControl();
    sendTelemetrySerial();
    lastSerialTxMs = millis();
  }

  // Định kỳ mỗi 1 giây gửi trạng thái tổng hợp lên PC IoT Gateway & kiểm tra
  // timeout
  unsigned long now = millis();
  if (now - lastSerialTxMs >= 1000) {
    lastSerialTxMs = now;
    evaluateAutoControl();
    sendTelemetrySerial();
  }
}
