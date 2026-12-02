"""用户注册的奇波。一个 PNG 包含头像和 UTF-8 名字，可单独备份或恢复。"""

import logging
import os
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import UUID, uuid4

import cv2
import numpy as np
from PIL import Image, PngImagePlugin

from src.core.user_data import KIBO_DIR
from src.image.kibo_portraits import MATCH_THRESHOLD, PORTRAIT_SIZE, TAGGED_SIZE, kibo_descriptor


@dataclass(frozen=True, eq=False)
class KiboTemplate:
    uuid: str
    name: str
    image: np.ndarray

    @property
    def filename(self):
        return f"{self.uuid}.png"

    @cached_property
    def descriptor(self):
        return kibo_descriptor(self.image)


def match_kibo(image: np.ndarray, templates: tuple[KiboTemplate, ...]) -> KiboTemplate | None:
    descriptor = kibo_descriptor(image)
    scores = sorted(((float(descriptor @ item.descriptor), item) for item in templates),
                    key=lambda pair: pair[0], reverse=True)
    if not scores or scores[0][0] < MATCH_THRESHOLD:
        return None
    best, item = scores[0]
    if any(best - score < 0.03 and other.name != item.name for score, other in scores[1:]):
        return None
    return item


class KiboTemplateStore:
    _lock = RLock()

    def __init__(self, directory: Path = KIBO_DIR):
        self.directory = directory

    def _path(self, key: str):
        return self.directory / f"{UUID(key)}.png"

    @staticmethod
    def _read(path: Path) -> KiboTemplate:
        with Image.open(path) as png:
            name = png.info.get("kibo_name")
            if not isinstance(name, str) or not name.strip() or png.size not in (PORTRAIT_SIZE, TAGGED_SIZE):
                raise ValueError(f"Invalid Kibo template: {path.name}")
            image = cv2.cvtColor(np.asarray(png.convert("RGB")), cv2.COLOR_RGB2BGR)
        return KiboTemplate(path.stem, name, image)

    def templates(self) -> tuple[KiboTemplate, ...]:
        with self._lock:
            items = []
            for path in self.directory.glob("*.png"):
                try:
                    if str(UUID(path.stem)) == path.stem:
                        items.append(self._read(path))
                except (ValueError, OSError) as exc:
                    logging.getLogger(__name__).warning("Skipping Kibo template %s: %s", path.name, exc)
            return tuple(sorted(items, key=lambda item: (item.name.casefold(), item.uuid)))

    def _write(self, key, name, image):
        name = name.strip()
        if not name:
            raise ValueError("Empty Kibo name")
        path = self._path(key)
        metadata = PngImagePlugin.PngInfo()
        metadata.add_itxt("kibo_name", name)
        rgb = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
        self.directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.directory, delete=False) as file:
            temporary = Path(file.name)
        try:
            rgb.save(temporary, format="PNG", pnginfo=metadata)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return KiboTemplate(key, name, image)

    def snapshot(self, item: KiboTemplate):
        """将已注册的头像和名字原样保存在独立路线目录中。"""
        return self._write(str(UUID(item.uuid)), item.name, item.image)

    def get(self, key: str) -> KiboTemplate:
        with self._lock:
            return self._read(self._path(key))

    def register(self, image: np.ndarray, name: str) -> KiboTemplate:
        if (image.ndim != 3 or image.shape[2] != 3 or image.dtype != np.uint8
                or (image.shape[1], image.shape[0]) not in (PORTRAIT_SIZE, TAGGED_SIZE)):
            raise ValueError("Invalid Kibo portrait")
        with self._lock:
            if existing := match_kibo(image, self.templates()):
                return self._write(existing.uuid, name, existing.image)
            return self._write(str(uuid4()), name, image)

    def rename(self, key: str, name: str) -> KiboTemplate:
        with self._lock:
            return self._write(key, name, self._read(self._path(key)).image)

    def delete(self, key: str) -> None:
        with self._lock:
            self._path(key).unlink(missing_ok=True)


kibo_store = KiboTemplateStore()
