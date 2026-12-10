# Hệ thống Smart Office IoT — Mô hình qua PC IoT Gateway

Hệ thống Văn phòng Thông minh (**Smart Office IoT**) tích hợp đa thiết bị hoạt động theo **Mô hình qua IoT Gateway**, kết nối từ tầng cảm biến không dây **ESP-NOW** $\rightarrow$ tầng điều khiển cục bộ **YoloUNO (ESP32-S3)** $\rightarrow$ tầng xử lý **PC IoT Gateway + AI Webcam** $\leftrightarrow$ đồng bộ hai chiều với nền tảng **Server CoreIOT (`app.coreiot.io`)**.

---

## 1. Kiến trúc hệ thống & Ánh xạ Yếu tố Công nghệ (BTL IoT)

| Mã | Yếu tố công nghệ | Điểm | Thành phần hiện thực trong dự án |
| :--- | :--- | :---: | :--- |
| **T06** | Giao tiếp không dây sử dụng **ESP-NOW** | **1.5** | `Node 1 (ESP32-C3 SuperMini)` đọc cảm biến I2C DHT20 + BH1750 và gửi gói tin `sensor_packet_t` qua ESP-NOW (tự động đồng bộ kênh Wi-Fi) sang `Node 2 (YoloUNO)`. |
| **T07** | **Webserver trên thiết bị** (tự hiện thực – hiển thị, điều khiển local) | **1.0** | `YoloUNO (ESP32-S3)` chạy HTTP WebServer cục bộ cổng `80` (hiển thị Nhiệt độ, Độ ẩm, Ánh sáng, trạng thái AI, bật/tắt Quạt D2, Đèn D3, chuyển Auto/Manual). |
| **T08** | **IoT Gateway trên PC**: tổng hợp dữ liệu, gửi lên CoreIOT, nhận lệnh từ CoreIOT phân phối về thiết bị local | **1.0** | `pc_gateway/gateway_app.py` + `yolouno_bridge.py` + `coreiot_client.py` hỗ trợ giao tiếp song công với YoloUNO qua **cáp USB Serial** hoặc **Wi-Fi REST API**. |
| **T09** | **Chức năng AI chạy trên IoT Gateway local** phát hiện và gửi kết quả lên server | **1.0** | `pc_gateway/ai_detector.py` dùng **YOLOv8 (`yolov8n.pt`)** (kèm cơ chế dự phòng OpenCV HOG+Face) nhận diện có người qua Webcam Laptop, tự động tắt Đèn/Quạt khi phòng trống và đẩy `occupied`, `person_count` lên CoreIOT. |
| **T10** | **Giao diện giám sát – điều khiển trên IoT Gateway local** | **1.0** | `pc_gateway/templates/dashboard.html` hiển thị trực tiếp luồng video AI, biểu đồ thời gian thực, điều khiển 2 chiều Đèn/Quạt/Ngưỡng và cấu hình kết nối tại `http://localhost:5000`. |
| **T11** | Thiết kế Dashboard, giám sát & điều khiển từ xa trên **CoreIOT** | **1.0** | Đồng bộ đầy đủ Telemetry, Attributes và xử lý các RPC Switch/Knob (`setFan`, `setLight`, `setAutoMode`...) từ Dashboard CoreIOT. |
| **T15** | **IoT Gateway trên CoreIOT** đồng bộ với IoT Gateway local | **2.0** | Hiện thực chuẩn **CoreIOT MQTT Gateway API** (`v1/gateway/connect`, `v1/gateway/telemetry`, `v1/gateway/rpc`, `v1/gateway/attributes`) quản lý 3 thiết bị con: `SmartOffice_Sensor_Node1`, `SmartOffice_YoloUNO_Node2`, `SmartOffice_AI_Camera`. |
| **N06** | *(Nâng cao)* Dashboard thiết kế riêng có khả năng **phát hiện và ghi nhận sự kiện** | **+1.0** | Hệ thống tự động phát hiện và lưu nhật ký sự kiện theo thời gian thực (cảnh báo nhiệt độ vượt ngưỡng, người vào/rời phòng, lệnh RPC từ CoreIOT, chuyển trạng thái tải). |

---

## 2. Cấu trúc thư mục mã nguồn

```text
IOT Assignment/
├── platformio.ini                       # Cấu hình PlatformIO (2 môi trường: node1_esp32c3 & node2_yolouno)
├── firmware/
│   ├── node1_sensor_esp32c3/
│   │   └── main.cpp                     # Firmware ESP32-C3 SuperMini (DHT20 + BH1750 + ESP-NOW)
│   └── node2_center_yolouno/
│       └── main.cpp                     # Firmware YoloUNO ESP32-S3 (ESP-NOW Rx + WebServer + Relay D2/D3)
├── pc_gateway/
│   ├── config.json                      # File cấu hình cổng COM / IP YoloUNO / CoreIOT Token / AI Camera
│   ├── requirements.txt                 # Danh sách thư viện Python cho PC IoT Gateway
│   ├── yolouno_bridge.py                # Giao tiếp 2 chiều với YoloUNO (USB Serial / Wi-Fi HTTP / Mock)
│   ├── ai_detector.py                   # AI nhận diện có người qua Webcam (YOLOv8n + OpenCV fallback)
│   ├── coreiot_client.py                # Đồng bộ MQTT 2 chiều với Server CoreIOT (Gateway & Device API)
│   ├── gateway_app.py                   # Server chính của PC IoT Gateway (Flask + Automation + Event Log)
│   └── templates/
│       └── dashboard.html               # Giao diện Web Giám sát & Điều khiển cục bộ trên Laptop
└── README.md
```

---

## 3. Sơ đồ đấu nối phần cứng

### 3.1. Node 1: Cảm biến (`ESP32-C3 SuperMini`)
Cả hai cảm biến **DHT20** và **BH1750** mắc song song trên cùng bus I2C:
- `VCC` (DHT20 & BH1750) $\rightarrow$ Chân **`3V3`** trên ESP32-C3 SuperMini *(Dây Đỏ)*
- `GND` (DHT20 & BH1750) $\rightarrow$ Chân **`GND`** trên ESP32-C3 SuperMini *(Dây Đen)*
- `SDA` (DHT20 & BH1750) $\rightarrow$ Chân **`GPIO 8`** trên ESP32-C3 SuperMini *(Dây Vàng)*
- `SCL` (DHT20 & BH1750) $\rightarrow$ Chân **`GPIO 9`** trên ESP32-C3 SuperMini *(Dây Xanh lá)*

### 3.2. Node 2: Trung tâm Điều khiển (`YoloUNO / ESP32-S3`)
- Module Relay 2 kênh 5V:
  - `VCC` $\rightarrow$ Chân **`5V`** trên YoloUNO
  - `GND` $\rightarrow$ Chân **`GND`** trên YoloUNO
  - `IN1` $\rightarrow$ Chân **`D2`** (`GPIO 5` trên YoloUNO) — điều khiển **Quạt mini 5V (Tải 1)**
  - `IN2` $\rightarrow$ Chân **`D3`** (`GPIO 6` trên YoloUNO) — điều khiển **Đèn LED 5V (Tải 2)**
- Ngõ ra tiếp điểm Relay (`COM1`, `NO1`, `COM2`, `NO2`):
  - Cực dương nguồn `5V DC (V+)` đấu chung vào `COM1` và `COM2`.
  - `NO1` nối cực `+` Quạt mini 5V; `NO2` nối cực `+` Đèn LED 5V.
  - Cực `-` của Quạt và Đèn nối chung về `GND / V-` của nguồn 5V DC.

---

## 4. Hướng dẫn biên dịch & nạp Firmware bằng PlatformIO

> **Ưu điểm:** Dự án sử dụng **PlatformIO** với file [`platformio.ini`](platformio.ini) ở thư mục gốc, đã cấu hình sẵn `ARDUINO_USB_CDC_ON_BOOT=1` cho cả 2 mạch và tích hợp sẵn driver I2C cho `DHT20`/`BH1750` cùng bộ xử lý JSON nhẹ (**không cần cài thêm thư viện ngoài**).

Mở thư mục gốc `IOT Assignment` bằng **VS Code** (đã cài tiện ích **PlatformIO IDE**), hoặc dùng **PlatformIO CLI (`pio`)**:

### Biên dịch (Build) cả 2 mạch:
```powershell
pio run
```

### Bước 1: Nạp Node 2 (`YoloUNO / ESP32-S3` — môi trường `node2_yolouno`)
1. (Tùy chọn) Mở `firmware/node2_center_yolouno/main.cpp`, sửa `WIFI_STA_SSID` và `WIFI_STA_PASS` thành tên/mật khẩu Wi-Fi của bạn để truy cập WebServer qua mạng LAN. Ngay cả khi chưa sửa, YoloUNO vẫn tự phát Wi-Fi **`SmartOffice_YoloUNO`** (mật khẩu: `12345678`, địa chỉ WebServer: `http://192.168.4.1`).
2. *(Lưu ý Relay)*: Mặc định `#define RELAY_ACTIVE_LOW true` (chuẩn cho hầu hết module Relay 2 kênh opto 5V). Nếu relay kích mức cao, đổi thành `false`.
3. Cắm mạch YoloUNO qua cáp USB-C và nạp:
   ```powershell
   pio run -e node2_yolouno -t upload
   ```
   *(Hoặc trên thanh dưới VS Code chọn môi trường `env:node2_yolouno` $\rightarrow$ nhấn **Upload**).*

### Bước 2: Nạp Node 1 (`ESP32-C3 SuperMini` — môi trường `node1_esp32c3`)
1. Cắm mạch ESP32-C3 SuperMini qua cáp USB-C và nạp:
   ```powershell
   pio run -e node1_esp32c3 -t upload
   ```
   *(Hoặc chọn môi trường `env:node1_esp32c3` trong VS Code $\rightarrow$ nhấn **Upload**).*
2. Xem log qua Serial Monitor (`115200 baud`):
   ```powershell
   pio device monitor -e node1_esp32c3
   ```
3. Sau khi khởi động, Node 1 sẽ **tự động quét tìm kênh Wi-Fi của `SmartOffice_YoloUNO`** và truyền dữ liệu Nhiệt độ, Độ ẩm, Ánh sáng sang YoloUNO mỗi 2 giây qua ESP-NOW!

---

## 5. Hướng dẫn cấu hình Server CoreIOT (`app.coreiot.io`)

1. Đăng nhập vào `https://app.coreiot.io`.
2. Vào mục **Entities $\rightarrow$ Devices $\rightarrow$ Add new device (`+`)**:
   - Đặt tên thiết bị: ví dụ `SmartOffice_PC_Gateway`.
   - Tích chọn ô **`Is gateway`** *(khuyến nghị để đạt trọn điểm yếu tố **T15 - 2.0đ**; nếu không tích chọn, trên giao diện PC Dashboard bạn chỉ cần chuyển chế độ CoreIOT sang `Single Device` vẫn chạy bình thường!)*.
3. Mở thiết bị vừa tạo $\rightarrow$ nhấn **`Copy access token`** và dán vào ô **CoreIOT Access Token** trên giao diện Web của PC Gateway (hoặc điền vào `pc_gateway/config.json`).
4. Khi PC Gateway kết nối thành công ở chế độ `IoT Gateway`, CoreIOT sẽ tự động tạo và cập nhật dữ liệu cho 3 thiết bị con:
   - `SmartOffice_Sensor_Node1`: `temperature`, `humidity`, `lux`, `online`, `seq`
   - `SmartOffice_YoloUNO_Node2`: `fan`, `light`, `auto_mode`, `temp_threshold`, `lux_threshold`
   - `SmartOffice_AI_Camera`: `occupied`, `person_count`, `confidence`, `fps`
5. **Cấu hình nút điều khiển từ xa (RPC Switch Widget) trên CoreIOT Dashboard**:
   - Điều khiển Quạt: `Get value method` = `getFan`, `Set value method` = `setFan`
   - Điều khiển Đèn: `Get value method` = `getLight`, `Set value method` = `setLight`
   - Chế độ Tự động: `Get value method` = `getAutoMode`, `Set value method` = `setAutoMode`

---

## 6. Hướng dẫn cài đặt & chạy PC IoT Gateway trên Laptop

Mở **PowerShell** hoặc **Command Prompt** tại thư mục `pc_gateway`:

```powershell
cd "pc_gateway"
pip install -r requirements.txt
python gateway_app.py
```

Sau khi khởi động, mở trình duyệt truy cập:
- **Giao diện PC IoT Gateway**: `http://localhost:5000`
- **Giao diện WebServer cục bộ trên YoloUNO**: `http://<IP_của_YoloUNO>` (hoặc `http://192.168.4.1` khi nối vào Wi-Fi `SmartOffice_YoloUNO`)

### Chế độ kết nối linh hoạt trên giao diện `http://localhost:5000`:
- **Cáp USB Serial (`serial`)**: Để cổng COM là `AUTO`, Gateway tự động nhận diện cổng COM của YoloUNO ESP32-S3.
- **Wi-Fi cục bộ (`wifi`)**: Nhập địa chỉ IP của YoloUNO, PC Gateway giao tiếp không dây với YoloUNO qua HTTP REST (`/api/status` & `/api/control`).
- **Giả lập (`mock`)**: Cho phép chạy thử nghiệm toàn bộ AI Webcam + Biểu đồ + Đồng bộ 2 chiều CoreIOT ngay trên Laptop kể cả khi chưa cắm mạch phần cứng!
