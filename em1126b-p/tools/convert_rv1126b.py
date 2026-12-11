#!/usr/bin/env python3
"""Convert the Rockchip Model Zoo YOLOv5n ONNX model for RV1126B."""
import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2
from rknn.api import RKNN


def prepare_calibration(source, directory):
    images = sorted(source.glob("*.jpg"))
    if not 100 <= len(images) <= 500:
        raise ValueError("Expected a directory with 100 to 500 JPG images")
    prepared = []
    for image in images:
        frame = cv2.imread(str(image))
        if frame is None:
            raise ValueError(f"Cannot read {image}")
        height, width = frame.shape[:2]
        scale = min(640 / width, 640 / height)
        resized = cv2.resize(frame, (round(width * scale), round(height * scale)))
        height, width = resized.shape[:2]
        top, left = (640 - height) // 2, (640 - width) // 2
        padded = cv2.copyMakeBorder(resized, top, 640 - height - top, left,
                                    640 - width - left, cv2.BORDER_CONSTANT)
        output = directory / (image.stem + ".png")
        if not cv2.imwrite(str(output), padded):
            raise OSError(f"Cannot save {output}")
        prepared.append(output.name)
    dataset = directory / "dataset.txt"
    dataset.write_text("\n".join(prepared) + "\n", encoding="utf-8")
    return dataset


def checked(code, operation):
    if code != 0:
        raise RuntimeError(f"{operation} failed ({code})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--onnx", type=Path, required=True)
    parser.add_argument("--calibration", type=Path, help="Directory with JPG images for INT8")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fp16", action="store_true")
    args = parser.parse_args()
    if not args.fp16 and args.calibration is None:
        parser.error("--calibration is required for INT8")
    with TemporaryDirectory(prefix="rv1126b-calibration-") as temp:
        options = ({} if args.fp16 else
                   {"dataset": str(prepare_calibration(args.calibration, Path(temp)))})
        rknn = RKNN(verbose=True)
        try:
            checked(rknn.config(target_platform="rv1126b", mean_values=[[0, 0, 0]],
                                std_values=[[255, 255, 255]], quantized_algorithm="normal"), "config")
            checked(rknn.load_onnx(model=str(args.onnx.resolve()), inputs=["images"],
                                   input_size_list=[[1, 3, 640, 640]]), "load_onnx")
            checked(rknn.build(do_quantization=not args.fp16, **options), "build")
            checked(rknn.export_rknn(str(args.output.resolve())), "export_rknn")
        finally:
            rknn.release()


if __name__ == "__main__":
    main()
