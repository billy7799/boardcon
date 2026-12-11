# Boardcon EM1126B-P 카메라 시스템

Debian 12 Boardcon BSP에서 USB 카메라의 H.264 RTSP, 내장 PDM 마이크 녹음, RV1126B-P NPU 사람·사물 검출을 실행한다. iPhone BLE 앱으로 Wi-Fi AP를 등록하고, 같은 LAN에서 HTTPS 설정 페이지에 접속한다.

## 구성 파일

| 경로 | 내용 |
| --- | --- |
| `camera/` | GStreamer RTSP, HTTPS 화면 및 설정 API, 영상·음성 저장, LAN 주소 변경 감지 |
| `camera/ai/` | 보드의 RKNN Runtime을 사용하는 Python 연결 코드 |
| `wifi/` | BlueZ GATT, ESP BLE Provisioning 호환 프로토콜, NetworkManager 연결 |
| `models/` | 실제 배포한 YOLOv5n INT8 RKNN 모델 및 SHA-256 |
| `systemd/`, `udev/` | RTSP·녹화 사용자 서비스, BLE 시스템 서비스, NPU 장치 권한 |
| `tools/convert_rv1126b.py` | x86_64 변환용 INT8 및 FP16 빌드 스크립트 |

## 설치

설치 대상은 aarch64 Debian 12 Boardcon EM1126B-P다. BSP의 `linaro` 계정, `wlan0`, `/userdata` 마운트, 내장 PDM 마이크, `/dev/rknpu`, `/usr/lib/librknnrt.so` 및 Rockchip GStreamer 요소 `mppjpegdec`, `mpph264enc`가 필요하다. 검증 버전은 RKNN Runtime 2.3.2, RKNPU 드라이버 0.9.8이다. BSP 바이너리는 보드 이미지에서 제공한다.

테스트한 USB 카메라의 장치 링크는 `camera/server.py`와 `install.sh`에 있다. 다른 USB 카메라를 쓰면 두 경로를 함께 바꾸고 MJPEG 1920×1080/30 FPS 및 밝기·감마·채도 제어를 확인한다. 설치에 필요한 Debian 패키지와 Python 휠 다운로드가 가능해야 한다.

```bash
git clone https://github.com/billy7799/boardcon.git
cd boardcon/em1126b-p
bash install.sh --check
sudo bash install.sh
```

이미 설치된 보드에서 실행하면 프로그램과 서비스 정의가 갱신되고 카메라와 BLE 서비스가 재시작된다. 기존 관리자·뷰어 비밀번호, BLE 설정 코드, TLS 키, 사용자 설정 및 녹화 데이터는 보드에 유지된다. 새 설치에서는 필요한 인증 정보를 보드에서 생성하고, 녹화는 웹에서 켠다.

## 최초 접속

1. iPhone의 ESP BLE Provisioning 앱에서 `PROV_<보드 식별자>`를 선택한다. 보드 로컬에서 `sudo cat /etc/em1126b-wifi-setup/setup-code`로 확인한 설정 코드를 입력한 뒤 AP와 Wi-Fi 비밀번호를 입력한다.
2. 보드에서 `ip -4 addr show wlan0`으로 현재 LAN 주소를 확인한다. 브라우저에서 `https://<보드-IP>:8443/`을 열고 사용자 `camera-admin`으로 로그인한다. 비밀번호는 보드의 `/home/linaro/em1126b_rtsp/settings-password`에 있다. TLS 신뢰 등록에 사용하는 보드 인증서는 같은 경로의 `settings-cert.pem`이다.
3. VLC에서 `rtsp://<보드-IP>:8554/camera`를 열고 사용자 `viewer`로 로그인한다. 비밀번호는 `/home/linaro/em1126b_rtsp/viewer-password`에 있다.

설정 페이지에서 밝기·감마·채도, PDM 마이크 게인, RTSP, AI 검출, 영상·음성 저장을 제어할 수 있다. 영상은 약 100 MB 단위의 MP4로 저장되며, 음성 감지 조건을 충족한 녹화 구간에는 같은 파일명의 WAV가 생성된다. 음성만 켜도 음성 감지 WAV를 저장한다. 저장 위치는 `/userdata/camera_recordings/YYYY-MM-DD/`이며 날짜는 한국시간 기준이다.

## 서비스 및 확인 명령

`linaro` 사용자 systemd가 부팅 시 `em1126b-camera-rtsp.service`를 시작한다. `server.py`에서 LAN IPv4 주소를 확인한 뒤 HTTPS 8443과 RTSP 8554를 연다. 부팅 시 IPv4가 없으면 systemd가 5초 뒤 재시도한다. 실행 중 약 2초마다 LAN IP를 확인하며, 변경이 감지되면 서비스를 다시 시작한다.

```bash
# 사용자 서비스 명령은 보드의 linaro 계정으로 실행
systemctl --user status em1126b-camera-rtsp em1126b-camera-recording
journalctl --user -b -u em1126b-camera-rtsp
journalctl --user -b -u em1126b-camera-recording
sudo journalctl -b -u em1126b-wifi-setup
ss -ltn '( sport = :8443 or sport = :8554 )'
cat /proc/rknpu/version /proc/rknpu/load
findmnt /userdata
```

보드 검증에서 AI ON/OFF 모두 H.264 1080p 약 30 FPS를 유지했고, 사람과 버스를 검출했다. Wi-Fi 설정 삭제 및 재부팅 후 BLE AP 재등록 시험에서 새 주소의 RTSP와 HTTPS가 각각 약 8초와 9초 뒤 열렸다. 영상 단독, 음성 단독, 동시 저장을 확인했다.

## 모델 재생성

x86_64 호스트에서 RKNN-Toolkit2 2.3.2를 사용한다. Rockchip Model Zoo의 `yolov5n.onnx`와 보정 이미지 100~500장을 준비한다. 검증용 INT8 모델은 COCO128 이미지로 만들었다.

```bash
python tools/convert_rv1126b.py --onnx yolov5n.onnx \
  --calibration /path/to/coco128/images/train2017 \
  --output yolov5n-rv1126b-int8.rknn

python tools/convert_rv1126b.py --onnx yolov5n.onnx \
  --fp16 --output yolov5n-rv1126b-fp16.rknn
```

검증된 배포 모델을 교체할 경우 입력 640×640 RGB와 세 YOLOv5 출력 헤드 호환성을 확인하고 `models/SHA256SUMS`를 갱신한다. 모델의 원본, 소스와 라이선스는 [모델 안내](models/README.md)에 기록했다.
