"""One offline Ketab recognizer. Run only in a bounded child on a rendered JPEG."""

import os
import sys
from pathlib import Path


def read(stream):
    import numpy as np
    from ketab_ocr import KetabOCR
    from PIL import Image
    from rapidocr import LangDet, ModelType, OCRVersion
    from rapidocr.ch_ppocr_det import TextDetector
    from rapidocr.main import DEFAULT_CFG_PATH, root_dir
    from rapidocr.utils.parse_parameters import ParseParams

    folder = Path(os.environ["IRAN_BOURSE_OCR_DIR"])
    if not all((folder / f).is_file() for f in ("det.onnx", "ketab.onnx")):
        raise FileNotFoundError("missing OCR weights")
    reader = KetabOCR(str(folder / "ketab.onnx"), threads=4)
    cfg = ParseParams.update_batch(
        ParseParams.load(DEFAULT_CFG_PATH),
        {
            "Det.lang_type": LangDet.EN,
            "Det.ocr_version": OCRVersion.PPOCRV6,
            "Det.model_type": ModelType("small"),
            "Det.limit_type": "max",
            "Det.limit_side_len": 2000,
            "Det.unclip_ratio": 1.3,
            "Det.box_thresh": 0.5,
            "Det.model_path": str(folder / "det.onnx"),
        },
    )
    cfg.Det.engine_cfg = cfg.EngineConfig[cfg.Det.engine_type.value]
    cfg.Det.engine_cfg.intra_op_num_threads = 4
    cfg.Det.engine_cfg.inter_op_num_threads = 1
    cfg.Det.model_root_dir = root_dir / "models"
    image = Image.open(stream).convert("RGB")
    result = TextDetector(cfg.Det)(np.ascontiguousarray(np.asarray(image)[:, :, ::-1]))
    if result.boxes is None:
        return ""
    boxes = []
    for box in result.boxes:
        x, y = box.min(axis=0)
        r, b = box.max(axis=0)
        boxes.append(tuple(round(float(n)) for n in (x, y, r, b)))
    lines = []
    for x, y, r, b in sorted(boxes, key=lambda a: (a[1], -a[0])):
        if b > y + 3 and r > x + 2:
            crop = image.crop(
                (max(x - 2, 0), max(y - 2, 0), min(image.width, r + 2), min(image.height, b + 2))
            )
            lines.append(reader.read(crop, split=False))
    return "\n".join(lines)


if __name__ == "__main__":
    import contextlib

    with contextlib.redirect_stdout(sys.stderr):
        text = read(sys.stdin.buffer)
    sys.stdout.buffer.write(text.encode())
