# -*- coding: utf-8 -*-
"""掘金 gm SDK 与新版 protobuf 的兼容垫片

背景
    gm SDK 3.0.193 声明依赖 protobuf <4.0，但它的实现只用到两处老 API：
      1. `gm/pb/*_pb2.py` 由旧版 protoc 生成 —— 在 protobuf >=4.21 的 C/upb 实现下会抛
         `TypeError: Descriptors cannot be created directly`；
      2. `gm/pb_to_dict.py` 用 `FieldDescriptor.label` —— 该属性在 protobuf 7.x 已移除
         （只剩 `_label`），会抛 `AttributeError: 'FieldDescriptor' object has no attribute 'label'`。

本机现实
    全局装的是 protobuf 7.36.2（onnxruntime 要求 >=4.25.8），不能降级到 3.20.x。

本垫片做两件事（都只作用于当前进程，不修改全局环境）
    A. import 时把 PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION 设为 python，让旧版 pb2 能建描述符；
    B. apply() 给 FieldDescriptor 补回 label 属性（读 _label），修复 gm 的 pb_to_dict。

用法（必须在 import gm.api 之前）
    import pb_compat
    pb_compat.apply()
    from gm.api import *
"""

import os

# A. 纯 Python 实现：旧版 pb2 才能创建描述符。已是 python/cpp 时保持用户设置不变。
os.environ.setdefault("PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION", "python")

_APPLIED = False


def apply():
    """补回 protobuf 4+ 移除的 FieldDescriptor.label。可重复调用。"""
    global _APPLIED
    if _APPLIED:
        return True
    import google.protobuf as _pb
    from google.protobuf.descriptor import FieldDescriptor

    major = int(str(_pb.__version__).split(".")[0] or 0)
    # protobuf 3.x（含 gm 要求的 3.20.3）把 label 存在实例属性上，__init__ 里会 self.label = label，
    # 若此时加只读 property 会报 "property has no setter"；故只在 4.x 及以上补丁。
    if major >= 4 and not hasattr(FieldDescriptor, "label"):
        FieldDescriptor.label = property(lambda self: getattr(self, "_label", None))
    _APPLIED = True
    return True


def describe():
    """返回当前 protobuf 实现与版本，用于启动日志排查。"""
    try:
        from google.protobuf.internal import api_implementation
        import google.protobuf

        label_ok = hasattr(
            __import__(
                "google.protobuf.descriptor", fromlist=["FieldDescriptor"]
            ).FieldDescriptor,
            "label",
        )
        return "protobuf %s (%s 实现, label 补丁 %s)" % (
            google.protobuf.__version__,
            api_implementation.Type(),
            "已启用" if label_ok else "未启用",
        )
    except Exception as exc:  # pragma: no cover - 仅日志用
        return "protobuf 状态未知: %s" % exc
