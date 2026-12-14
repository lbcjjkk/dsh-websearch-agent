#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""附件图片 / PDF 的文字提取工具（模型无法直接读图时使用）。

依赖（可选，仅识图时需要）：
    pip install rapidocr_onnxruntime

用法：
    python3 dsh_ocr.py <文件路径> [...]

如果 OCR 依赖装在非默认目录，可用环境变量指定：
    export OCR_LIBS_DIR="/opt/ocr-libs"
"""
import os
import sys

OCR_LIBS_DIR = os.getenv("OCR_LIBS_DIR", "").strip()
if OCR_LIBS_DIR and os.path.isdir(OCR_LIBS_DIR):
    sys.path.insert(0, OCR_LIBS_DIR)


def main(paths):
    if not paths:
        print("用法: python3 dsh_ocr.py <图片文件>", file=sys.stderr)
        return 2
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        print("未安装 OCR 依赖，请先执行: pip install rapidocr_onnxruntime",
              file=sys.stderr)
        return 3

    engine = RapidOCR()
    for path in paths:
        print("===== %s =====" % path)
        try:
            result, _ = engine(path)
        except Exception as exc:                                  # noqa: BLE001
            print("OCR 失败: %s" % exc, file=sys.stderr)
            continue
        if not result:
            print("(未识别到文字)")
            continue
        for item in result:
            text = (item[1] or "").strip()
            if text:
                print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
