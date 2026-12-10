/**
 * ============================================================================
 * HỆ THỐNG SMART OFFICE IoT - MÔ HÌNH QUA IoT GATEWAY
 * NODE 1: NODE CẢM BIẾN (ESP32-C3 SuperMini) - PlatformIO
 * ============================================================================
 * Phần cứng & Đấu nối (theo sơ đồ mạch):
 *   - Vi điều khiển : ESP32-C3 SuperMini
 *   - Cảm biến 1    : AHT20 (Nhiệt độ, Độ ẩm - I2C addr 0x38)
 *   - Cảm biến 2    : BH1750 (Ánh sáng Lux   - I2C addr 0x23 hoặc 0x5C)
 *   - Chân I2C      : SDA -> GPIO 8 (Dây Vàng)
 *                     SCL -> GPIO 9 (Dây Xanh lá)
 *                     VCC -> 3V3 (Dây Đỏ), GND -> GND (Dây Đen)
 *
 * Giao thức truyền thông:
 *   - ESP-NOW gửi gói tin sensor_packet_t sang Node 2 (YoloUNO ESP32-S3)
 *   - Tự động quét kênh Wi-Fi của YoloUNO ("SmartOffice_YoloUNO") để đồng bộ
 *     channel khi YoloUNO vừa chạy ESP-NOW vừa kết nối Router Wi-Fi / WebServer.
 * ============================================================================
 */

#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <math.h>

// ======================= CẤU HÌNH PHẦN CỨNG =======================
#define I2C_SDA_PIN         8       // GPIO 8 theo sơ đồ đấu nối
#define I2C_SCL_PIN         9       // GPIO 9 theo sơ đồ đấu nối
#define SEND_INTERVAL_MS    200     // Chu kỳ đọc và gửi dữ liệu siêu nhanh: 200ms (5 lần/giây)
#define NODE_ID             1       // ID của Node cảm biến

// Địa chỉ I2C của cảm biến
#define AHT20_I2C_ADDR      0x38
#define BH1750_ADDR_LOW     0x23    // Chân ADDR nối GND hoặc để hở
#define BH1750_ADDR_HIGH    0x5C    // Chân ADDR nối 3V3

// ======================= CẤU HÌNH ĐỊA CHỈ MAC NODE 2 =======================
// Tên Wi-Fi AP do YoloUNO phát ra để Node 1 tự động tìm đúng kênh Wi-Fi (Channel)
const char* YOLOUNO_AP_SSID = "SmartOffice_YoloUNO";

// Mặc định khởi đầu bằng Broadcast; khi quét thấy AP "SmartOffice_YoloUNO",
// Node 1 sẽ tự động lấy BSSID (MAC thực) của YoloUNO để gửi Unicast có phần cứng ACK & auto-retry!
uint8_t targetYoloMac[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

// ======================= CẤU TRÚC GÓI TIN ESP-NOW =======================
// Phải giống hệt struct bên Node 2 (YoloUNO)
typedef struct __attribute__((packed)) {
  uint8_t  node_id;         // ID Node cảm biến (1)
  uint32_t seq;             // Số thứ tự gói tin
  float    temperature;     // Nhiệt độ (*C)
  float    humidity;        // Độ ẩm (%)
  float    lux;             // Cường độ ánh sáng (lux)
  uint8_t  sensor_status;   // Bit 0: AHT20 OK, Bit 1: BH1750 OK
} sensor_packet_t;

sensor_packet_t txPacket;

// ======================= BIẾN TRẠNG THÁI =======================
uint8_t  bh1750Addr       = 0;
bool     aht20Available   = false;
bool     bh1750Available  = false;
bool     aht20Measuring   = false;
unsigned long aht20TrigMs = 0;
float    cachedTemp       = 0.0f;
float    cachedHum        = 0.0f;
bool     hasValidAht20    = false;
uint8_t  currentChannel   = 1;
bool     channelSynced    = false;
uint32_t packetSeq        = 0;
uint8_t  failCount        = 0;
volatile bool lastSendOk  = false;
unsigned long lastSendMs  = 0;

// ======================= DRIVER I2C TRỰC TIẾP CHO AHT20 =======================
bool initAHT20() {
  delay(40); // AHT20 cần >= 40ms sau khi cấp nguồn
  Wire.beginTransmission(AHT20_I2C_ADDR);
  if (Wire.endTransmission() != 0) {
    return false;
  }

  // Đọc byte trạng thái (0x71) kiểm tra bit 3 (Calibrated)
  Wire.beginTransmission(AHT20_I2C_ADDR);
  Wire.write(0x71);
  if (Wire.endTransmission() != 0) return false;

  Wire.requestFrom((uint8_t)AHT20_I2C_ADDR, (uint8_t)1);
  if (Wire.available()) {
    uint8_t status = Wire.read();
    if ((status & 0x08) == 0) {
      // Lệnh khởi tạo & hiệu chuẩn chuẩn AHT20: 0xBE, 0x08, 0x00
      Wire.beginTransmission(AHT20_I2C_ADDR);
      Wire.write(0xBE);
      Wire.write(0x08);
      Wire.write(0x00);
      if (Wire.endTransmission() != 0) return false;
      delay(10);
    }
  }
  return true;
}

bool triggerAHT20() {
  Wire.beginTransmission(AHT20_I2C_ADDR);
  Wire.write(0xAC);
  Wire.write(0x33);
  Wire.write(0x00);
  if (Wire.endTransmission() != 0) {
    return false;
  }
  aht20Measuring = true;
  aht20TrigMs = millis();
  return true;
}

// Đọc AHT20 phi đồng bộ (không tốn delay(85)ms làm chậm BH1750 & ESP-NOW)
bool pollAHT20NonBlocking(float &temperature, float &humidity) {
  if (!aht20Measuring) {
    if (!triggerAHT20()) return false;
    if (hasValidAht20) {
      temperature = cachedTemp;
      humidity = cachedHum;
      return true;
    }
    delay(82); // Chỉ chờ ở lần đọc đầu tiên sau khi khởi động
  } else if (millis() - aht20TrigMs < 82) {
    if (hasValidAht20) {
      temperature = cachedTemp;
      humidity = cachedHum;
      return true;
    }
    return false;
  }

  uint8_t data[7] = {0};
  uint8_t count = Wire.requestFrom((uint8_t)AHT20_I2C_ADDR, (uint8_t)7);
  if (count < 6) {
    aht20Measuring = false;
    return false;
  }
  for (uint8_t i = 0; i < count; i++) {
    data[i] = Wire.read();
  }

  // Nếu bit 7 (Busy) vẫn bằng 1, giữ nguyên giá trị gần nhất và đọc ở chu kỳ kế tiếp
  if ((data[0] & 0x80) != 0) {
    if (hasValidAht20) {
      temperature = cachedTemp;
      humidity = cachedHum;
      return true;
    }
    return false;
  }

  uint32_t rawHum = ((uint32_t)data[1] << 12) | ((uint32_t)data[2] << 4) | ((data[3] & 0xF0) >> 4);
  uint32_t rawTmp = ((uint32_t)(data[3] & 0x0F) << 16) | ((uint32_t)data[4] << 8) | data[5];

  float h = (rawHum * 100.0f) / 1048576.0f;
  float t = ((rawTmp * 200.0f) / 1048576.0f) - 50.0f;

  // Kích hoạt ngay phép đo kế tiếp cho chu kỳ 200ms sau
  aht20Measuring = false;
  triggerAHT20();

  if (h < 0.0f || h > 100.0f || t < -40.0f || t > 85.0f) {
    return hasValidAht20;
  }
  cachedHum = h;
  cachedTemp = t;
  hasValidAht20 = true;
  humidity = h;
  temperature = t;
  return true;
}

// ======================= DRIVER I2C TRỰC TIẾP CHO BH1750 =======================
bool initBH1750() {
  uint8_t candidates[2] = {BH1750_ADDR_LOW, BH1750_ADDR_HIGH};
  for (uint8_t addr : candidates) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0) {
      bh1750Addr = addr;
      // Power ON (0x01)
      Wire.beginTransmission(bh1750Addr);
      Wire.write(0x01);
      Wire.endTransmission();
      delay(10);
      // Continuous High Resolution Mode (0x10 - độ phân giải 1 lx)
      Wire.beginTransmission(bh1750Addr);
      Wire.write(0x10);
      if (Wire.endTransmission() == 0) {
        delay(180);
        return true;
      }
    }
  }
  return false;
}

bool readBH1750(float &lux) {
  if (bh1750Addr == 0) return false;
  uint8_t count = Wire.requestFrom(bh1750Addr, (uint8_t)2);
  if (count != 2) {
    return false;
  }
  uint16_t raw = ((uint16_t)Wire.read() << 8) | Wire.read();
  lux = raw / 1.2f;
  return true;
}

// ======================= QUẢN LÝ KÊNH WI-FI & ESP-NOW =======================
// Hỗ trợ tương thích cả ESP32 Arduino Core 2.x và Core 3.x
#if defined(ESP_ARDUINO_VERSION) && ESP_ARDUINO_VERSION >= ESP_ARDUINO_VERSION_VAL(3, 0, 0)
void onDataSent(const wifi_tx_info_t *info, esp_now_send_status_t status) {
  lastSendOk = (status == ESP_NOW_SEND_SUCCESS);
}
#else
void onDataSent(const uint8_t *mac_addr, esp_now_send_status_t status) {
  lastSendOk = (status == ESP_NOW_SEND_SUCCESS);
}
#endif

bool registerPeer(uint8_t channel, const uint8_t *newMac = nullptr) {
  esp_now_del_peer(targetYoloMac);
  if (newMac != nullptr) {
    memcpy(targetYoloMac, newMac, 6);
    esp_now_del_peer(targetYoloMac);
  }

  esp_wifi_set_promiscuous(true);
  esp_wifi_set_channel(channel, WIFI_SECOND_CHAN_NONE);
  esp_wifi_set_promiscuous(false);

  esp_now_peer_info_t peerInfo = {};
  memcpy(peerInfo.peer_addr, targetYoloMac, 6);
  peerInfo.channel = 0; // 0 = luôn phát trên kênh hiện tại vừa khoá bằng esp_wifi_set_channel
  peerInfo.ifidx = WIFI_IF_STA;
  peerInfo.encrypt = false;

  if (esp_now_add_peer(&peerInfo) != ESP_OK) {
    Serial.printf("[ESP-NOW] Loi dang ky Peer tren kenh %d\n", channel);
    return false;
  }
  currentChannel = channel;
  return true;
}

/**
 * Quét tìm Wi-Fi AP "SmartOffice_YoloUNO" của Node 2 để đồng bộ đúng kênh Wi-Fi
 * và lấy luôn địa chỉ MAC (BSSID) thực của YoloUNO để gửi Unicast có ACK phần cứng!
 */
void syncChannelWithYoloUNO() {
  Serial.println("[WiFi Scan] Dang tim kenh Wi-Fi cua YoloUNO...");
  int n = WiFi.scanNetworks(false, false);
  int foundChannel = -1;
  uint8_t foundBssid[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

  for (int i = 0; i < n; i++) {
    if (WiFi.SSID(i) == YOLOUNO_AP_SSID) {
      foundChannel = WiFi.channel(i);
      const uint8_t *bssid = WiFi.BSSID(i);
      if (bssid != nullptr) {
        memcpy(foundBssid, bssid, 6);
      }
      Serial.printf("[WiFi Scan] Tim thay %s tai Channel %d (MAC AP: %02X:%02X:%02X:%02X:%02X:%02X, RSSI: %d dBm)\n",
                    YOLOUNO_AP_SSID, foundChannel,
                    foundBssid[0], foundBssid[1], foundBssid[2],
                    foundBssid[3], foundBssid[4], foundBssid[5],
                    WiFi.RSSI(i));
      break;
    }
  }
  WiFi.scanDelete();

  if (foundChannel > 0) {
    channelSynced = true;
    registerPeer((uint8_t)foundChannel, foundBssid);
  } else {
    channelSynced = false;
    const uint8_t bcast[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};
    uint8_t nextCh = (currentChannel % 13) + 1;
    Serial.printf("[WiFi Scan] Khong thay AP YoloUNO -> Thu Broadcast kenh %d\n", nextCh);
    registerPeer(nextCh, bcast);
  }
}

// ======================= SETUP & LOOP =======================
void setup() {
  Serial.begin(115200);
  Serial.setTxTimeoutMs(0); // Không block vòng lặp khi không mở Serial Monitor
  delay(500);

  Serial.println("\n====================================================");
  Serial.println("  SMART OFFICE IoT - NODE 1: CAM BIEN (ESP32-C3)");
  Serial.println("====================================================");

  // 1. Khởi tạo giao tiếp I2C tốc độ cao (400kHz) trên GPIO 8 (SDA) và GPIO 9 (SCL)
  Wire.begin(I2C_SDA_PIN, I2C_SCL_PIN);
  Wire.setClock(400000);

  aht20Available  = initAHT20();
  bh1750Available = initBH1750();

  Serial.printf("[I2C] AHT20  (0x38): %s\n", aht20Available  ? "OK" : "KHONG TIM THAY");
  Serial.printf("[I2C] BH1750 (0x%02X): %s\n", bh1750Addr ? bh1750Addr : 0x23,
                bh1750Available ? "OK" : "KHONG TIM THAY");

  // 2. Khởi tạo Wi-Fi chế độ Station cho ESP-NOW
  // QUAN TRỌNG cho ESP32-C3 SuperMini:
  //   - Tắt Modem Sleep để radio không ngủ sau 5 giây
  //   - Hạ công suất phát xuống 8.5 dBm để tránh bão hòa tầng PA trên anten gốm mini
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  esp_wifi_set_ps(WIFI_PS_NONE);
  WiFi.setTxPower(WIFI_POWER_8_5dBm);
  WiFi.disconnect();
  delay(100);

  Serial.print("[WiFi] Dia chi MAC Node 1: ");
  Serial.println(WiFi.macAddress());

  // 3. Khởi tạo ESP-NOW
  if (esp_now_init() != ESP_OK) {
    Serial.println("[ESP-NOW] Khoi tao that bai! Dang khoi dong lai...");
    delay(2000);
    ESP.restart();
  }
  esp_now_register_send_cb(onDataSent);

  // 4. Quét tìm kênh Wi-Fi của YoloUNO và đăng ký Peer
  registerPeer(1);
  syncChannelWithYoloUNO();
}

void loop() {
  unsigned long now = millis();
  if (now - lastSendMs < SEND_INTERVAL_MS) {
    return;
  }
  lastSendMs = now;

  // Tự thử khởi tạo lại nếu cảm biến bị lỏng dây trước đó
  if (!aht20Available)  aht20Available  = initAHT20();
  if (!bh1750Available) bh1750Available = initBH1750();

  float temp = 0.0f, hum = 0.0f, lux = 0.0f;
  uint8_t statusMask = 0;

  if (aht20Available && pollAHT20NonBlocking(temp, hum)) {
    statusMask |= 0x01;
  } else {
    aht20Available = false;
  }

  if (bh1750Available && readBH1750(lux)) {
    statusMask |= 0x02;
  } else {
    bh1750Available = false;
  }

  // Đóng gói dữ liệu gửi qua ESP-NOW
  txPacket.node_id       = NODE_ID;
  txPacket.seq           = ++packetSeq;
  txPacket.temperature   = roundf(temp * 10.0f) / 10.0f;
  txPacket.humidity      = roundf(hum * 10.0f) / 10.0f;
  txPacket.lux           = roundf(lux * 10.0f) / 10.0f;
  txPacket.sensor_status = statusMask;

  lastSendOk = false;
  esp_err_t result = esp_now_send(targetYoloMac, (uint8_t *)&txPacket, sizeof(txPacket));
  // Chờ tối đa 15ms để nhận phần cứng ACK từ YoloUNO
  unsigned long waitStart = millis();
  while (!lastSendOk && (millis() - waitStart < 15)) {
    delay(1);
  }

  bool isBroadcast = (targetYoloMac[0] == 0xFF && targetYoloMac[5] == 0xFF);
  bool ackOk = isBroadcast ? (result == ESP_OK) : (result == ESP_OK && lastSendOk);

  Serial.printf("[TX #%lu | Ch %d] Temp: %.1f C | Hum: %.1f %% | Lux: %.1f lx | SensorMask: 0x%02X | ACK: %s\n",
                (unsigned long)txPacket.seq,
                currentChannel,
                txPacket.temperature,
                txPacket.humidity,
                txPacket.lux,
                txPacket.sensor_status,
                ackOk ? "OK" : "MISS");

  // Nếu mất ACK 5 gói liên tiếp (~2 giây) hoặc chưa đồng bộ được MAC/kênh của YoloUNO -> tự quét lại ngay!
  if (!ackOk) {
    failCount++;
    if (failCount >= 5) {
      failCount = 0;
      syncChannelWithYoloUNO();
    }
  } else {
    failCount = 0;
  }

  // Nếu vẫn đang ở chế độ Broadcast (chưa tìm thấy AP YoloUNO), thử quét lại mỗi 15 gói (~6 giây)
  if (isBroadcast && (packetSeq % 15 == 0)) {
    syncChannelWithYoloUNO();
  }
}
