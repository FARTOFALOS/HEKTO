"""Скачивает модели журнала в папку данных. Версия закреплена, контрольная сумма сверяется до того, как файл станет
рабочим. Только стандартная библиотека.

    python tools/fetch_models.py [asr] [vad] [emotion] [speaker]      без имён: asr и vad
"""
import hashlib
import os
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(os.environ.get("HEKTO_DATA", "D:/HEKTO")) / "models"
HF = "https://huggingface.co/{repo}/resolve/{rev}/{name}"

# папка: (репозиторий, коммит, лицензия, {файл: sha256 или None для маленьких текстовых})
MODELS = {
    "asr": ("gigaam-v4", "istupakov/gigaam-v4-onnx", "8dc5855a691fb7f77081a46bf74c33980647c137", "MIT", {
        "v4_rnnt_encoder.int8.onnx": "2709bd3955d33d3f966e2ede092f957bf629010f48fbc120e3773343d8c7f922",
        "v4_rnnt_e2e_decoder.int8.onnx": "8a2c5bda3f593e74edca88a63fc1fc29925a78f37ca31ec4a1183ba6449d6612",
        "v4_rnnt_e2e_joint.int8.onnx": "b8a9206d22d64530a1ec8171f5a346da40da12f7af5d3a02d49c6fd0e4b19d03",
        "v4_rnnt_e2e_vocab.txt": None, "config.json": None, "LICENSE.txt": None}),
    "vad": ("silero-vad", "istupakov/silero-vad-onnx", "4eb445749f1adca3812a6a971e870c7d344d733d", "MIT", {
        "silero_vad.onnx": "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31",
        "config.json": None, "LICENSE.txt": None}),
    "emotion": ("hubert-dusha", "xbgoose/hubert-large-speech-emotion-recognition-russian-dusha-finetuned",
                "2eaa20433d7e6d5be7587b5f9f0057527ed274ba", "Apache-2.0", {
        "model.safetensors": "018ea34077685d49cc08675effa95575089dc3dc2a1d6f805ee2a004dc695e68",
        "config.json": None, "preprocessor_config.json": None}),
    "speaker": ("wespeaker-resnet34", "Wespeaker/wespeaker-voxceleb-resnet34-LM",
                "f0c48c298fd835726c27956a5d617bad7115627e", "CC-BY-4.0", {
        "voxceleb_resnet34_LM.onnx": "7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068"}),
}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(url, dst, want):
    if dst.exists() and (want is None or sha256(dst) == want):
        print("есть      ", dst.name)
        return
    part = dst.with_name(dst.name + ".part")
    for attempt in range(5):
        have = part.stat().st_size if part.exists() else 0
        head = {"User-Agent": "python-urllib"}
        if have:
            head["Range"] = f"bytes={have}-"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=head), timeout=60) as r:
                if have and r.status != 206:
                    have = 0
                with open(part, "ab" if have else "wb") as f:
                    for chunk in iter(lambda: r.read(1 << 20), b""):
                        f.write(chunk)
            break
        except OSError as exc:
            if getattr(exc, "code", None) == 416:            # всё уже скачано, просить больше нечего
                break
            print("обрыв, повтор", attempt + 1, exc)
            time.sleep(2 ** attempt)
    else:
        raise SystemExit(f"не скачалось: {url}")
    if want is not None and sha256(part) != want:
        part.unlink()
        raise SystemExit(f"контрольная сумма не сошлась, файл отброшен: {dst.name}")
    os.replace(part, dst)
    print("скачано   ", dst.name, f"{dst.stat().st_size / 1e6:.1f} МБ")


def main(names):
    for key in names or ["asr", "vad"]:
        folder, repo, rev, licence, files = MODELS[key]
        to = ROOT / folder
        to.mkdir(parents=True, exist_ok=True)
        print(f"{key}: {repo} @ {rev[:10]} ({licence}) -> {to}")
        for name, want in files.items():
            fetch(HF.format(repo=repo, rev=rev, name=name), to / name, want)


if __name__ == "__main__":
    main(sys.argv[1:])
