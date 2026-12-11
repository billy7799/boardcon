"""Synchronous RV1126B inference with the board's RKNN Runtime 2.3.2."""
import ctypes as c
from contextlib import contextmanager
from math import prod
import os

import numpy as np

UINT8 = 3
NHWC = 1
NCHW = 0
AFFINE = 2


class Tensor(c.Structure):
    _fields_ = [
        ("index", c.c_uint32), ("n_dims", c.c_uint32), ("dims", c.c_uint32 * 16),
        ("name", c.c_char * 256), ("n_elems", c.c_uint32), ("size", c.c_uint32),
        ("fmt", c.c_int), ("type", c.c_int), ("qnt_type", c.c_int),
        ("fl", c.c_int8), ("zp", c.c_int32), ("scale", c.c_float),
        ("w_stride", c.c_uint32), ("size_with_stride", c.c_uint32),
        ("pass_through", c.c_uint8), ("h_stride", c.c_uint32),
    ]

    @property
    def shape(self):
        return tuple(self.dims[:self.n_dims])


class Counts(c.Structure):
    _fields_ = [("inputs", c.c_uint32), ("outputs", c.c_uint32)]


class Version(c.Structure):
    _fields_ = [("api", c.c_char * 256), ("driver", c.c_char * 256)]


class Input(c.Structure):
    _fields_ = [
        ("index", c.c_uint32), ("buf", c.c_void_p), ("size", c.c_uint32),
        ("pass_through", c.c_uint8), ("type", c.c_int), ("fmt", c.c_int),
    ]


class Output(c.Structure):
    _fields_ = [
        ("want_float", c.c_uint8), ("is_prealloc", c.c_uint8),
        ("index", c.c_uint32), ("buf", c.c_void_p), ("size", c.c_uint32),
    ]


def check(code, operation):
    if code != 0:
        raise RuntimeError(f"{operation} failed ({code})")


class RknnRuntime:
    def __init__(self, model, require_int8=True):
        lib = c.CDLL("/usr/lib/librknnrt.so")
        signatures = {
            "rknn_init": [c.POINTER(c.c_uint64), c.c_char_p, c.c_uint32, c.c_uint32, c.c_void_p],
            "rknn_query": [c.c_uint64, c.c_int, c.c_void_p, c.c_uint32],
            "rknn_inputs_set": [c.c_uint64, c.c_uint32, c.POINTER(Input)],
            "rknn_run": [c.c_uint64, c.c_void_p],
            "rknn_outputs_get": [c.c_uint64, c.c_uint32, c.POINTER(Output), c.c_void_p],
            "rknn_outputs_release": [c.c_uint64, c.c_uint32, c.POINTER(Output)],
            "rknn_destroy": [c.c_uint64],
        }
        for name, args in signatures.items():
            function = getattr(lib, name)
            function.argtypes = args
            function.restype = c.c_int
        self.lib = lib
        self.context = c.c_uint64()
        check(lib.rknn_init(c.byref(self.context), os.fsencode(model), 0, 0, None), "rknn_init")
        try:
            counts = self.query(0, Counts())
            if (counts.inputs, counts.outputs) != (1, 3):
                raise ValueError("Expected one YOLOv5n input and three output heads")
            image = self.query(1, Tensor(index=0))
            if (image.fmt, image.shape) not in ((NHWC, (1, 640, 640, 3)), (NCHW, (1, 3, 640, 640))):
                raise ValueError(f"Unexpected input tensor layout: {image.shape}")
            self.heads = [self.query(2, Tensor(index=i)) for i in range(counts.outputs)]
            self.heads.sort(key=lambda head: head.n_elems, reverse=True)
            for head, width in zip(self.heads, (80, 40, 20), strict=True):
                shape = (1, 255, width, width) if head.fmt == NCHW else (1, width, width, 255)
                if head.fmt not in (NCHW, NHWC) or head.shape != shape:
                    raise ValueError(f"Unexpected output tensor layout: {head.shape}")
            if require_int8 and not all(self.quantized(head) for head in self.heads):
                raise ValueError("Expected three affine INT8/UINT8 output tensors")
            version = self.query(5, Version())
            self.version = version.api.decode(), version.driver.decode()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def quantized(head):
        return head.qnt_type == AFFINE and head.type in (2, UINT8) and head.scale > 0

    def query(self, command, result):
        check(self.lib.rknn_query(self.context, command, c.byref(result), c.sizeof(result)),
              f"rknn_query({command})")
        return result

    def close(self):
        if self.context.value:
            self.lib.rknn_destroy(self.context)
            self.context.value = 0

    @contextmanager
    def inference(self, image):
        image = np.ascontiguousarray(image, dtype=np.uint8)
        if image.shape != (640, 640, 3):
            raise ValueError(f"Unexpected RGB frame shape: {image.shape}")
        tensor = Input(0, image.ctypes.data, image.nbytes, 0, UINT8, NHWC)
        check(self.lib.rknn_inputs_set(self.context, 1, c.byref(tensor)), "rknn_inputs_set")
        check(self.lib.rknn_run(self.context, None), "rknn_run")
        results = (Output * 3)()
        for head in self.heads:
            results[head.index].index = head.index
            results[head.index].want_float = int(not self.quantized(head))
        check(self.lib.rknn_outputs_get(self.context, 3, results, None), "rknn_outputs_get")
        try:
            heads = []
            for head in self.heads:
                result = results[head.index]
                quantized = self.quantized(head)
                kind = (c.c_uint8 if head.type == UINT8 else c.c_int8) if quantized else c.c_float
                size = prod(head.shape)
                if not result.buf or result.size != size * c.sizeof(kind):
                    raise ValueError(f"Unexpected output byte size: {result.size}")
                values = np.ctypeslib.as_array((kind * size).from_address(result.buf)).reshape(head.shape)
                if head.fmt == NHWC:
                    values = values.transpose(0, 3, 1, 2)
                heads.append((values, head.zp if quantized else 0, head.scale if quantized else 1.0))
            yield heads
        finally:
            check(self.lib.rknn_outputs_release(self.context, 3, results), "rknn_outputs_release")

