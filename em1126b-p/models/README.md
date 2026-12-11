# YOLOv5n RKNN 모델

- 배포 파일: `yolov5n-rv1126b-int8.rknn`
- 변환 대상: `rv1126b`, RKNN-Toolkit2 2.3.2, RGB 640×640, INT8
- 배포본은 실물 EM1126B-P에서 사용한 파일과 SHA-256이 일치한다.
- 모델을 재생성하는 스크립트는 `../tools/convert_rv1126b.py`에 있다.

원본 ONNX는 Rockchip Model Zoo의 YOLOv5n 예제 모델이다. 배포 RKNN은 이 ONNX를 RV1126B용으로 변환하고 INT8로 양자화한 결과다. YOLOv5 코드와 모델의 출처 및 관련 라이선스는 다음과 같다.

- [Rockchip YOLOv5 소스](https://github.com/airockchip/yolov5)
- [Rockchip Model Zoo YOLOv5 예제와 모델 다운로드 안내](https://github.com/airockchip/rknn_model_zoo/tree/main/examples/yolov5)
- [변환에 사용한 원본 ONNX](https://ftrg.zbox.filez.com/v2/delivery/data/95f00b0fc900458ba134f8b180b3f7a1/examples/yolov5/yolov5n.onnx), SHA-256 `b3237d0f59a5d90ff6ecec3dca220e0ada8abd929f8a158b08b12e1a3bad7232`
- [Rockchip YOLOv5 GPL-3.0 라이선스](../licenses/YOLOv5-GPL-3.0.txt)

FP16 모델은 비교 및 변환 점검에 사용했다. 카메라 서비스는 INT8 모델을 로드한다.
