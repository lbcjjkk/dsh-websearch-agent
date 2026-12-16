#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""附件图片 / PDF 的文字提取兜底工具（评测环境里模型不能读图时用）。

用法：
    PYTHONPATH=/tmp/dsh_bench_libs python3 /root/dsh_ocr.py <文件路径> [...]
输出：每行一段识别到的文字，按阅读顺序。
"""
import sys

sys.path.insert(0, "/tmp/dsh_bench_libs")


def main(paths):
    if not paths:
        print("用法: python3 /root/dsh_ocr.py <图片文件>", file=sys.stderr)
        return 2
    from rapidocr_onnxruntime import RapidOCR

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
