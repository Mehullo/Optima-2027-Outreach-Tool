"""
Extract embedded logo image from signature.docx into assets/signature_logo.png.
"""

from pathlib import Path
import zipfile

BASE_DIR = Path(__file__).resolve().parent.parent
DOCX_PATH = BASE_DIR / "config" / "signature.docx"
ASSETS_DIR = BASE_DIR / "assets"
TARGET_IMAGE_PATH = ASSETS_DIR / "signature_logo.png"


def extract_logo(docx_path: Path = DOCX_PATH, target_path: Path = TARGET_IMAGE_PATH) -> Path:
    if not docx_path.exists():
        raise FileNotFoundError(f"Signature document not found at: {docx_path}")

    target_path.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(docx_path, "r") as archive:
        media_files = [f for f in archive.namelist() if f.startswith("word/media/")]
        if not media_files:
            raise ValueError(f"No media image found inside {docx_path}")

        # Primary logo is image1.jpg / image1.png
        image_name = media_files[0]
        data = archive.read(image_name)
        with open(target_path, "wb") as out_file:
            out_file.write(data)

    print(f"[OK] Extracted {image_name} ({len(data)} bytes) -> {target_path}")
    return target_path


if __name__ == "__main__":
    extract_logo()
