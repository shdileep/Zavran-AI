"""Download free-tier open-source Whisper STT models into backend/models/stt."""

from pathlib import Path
from faster_whisper import WhisperModel

BASE_DIR = Path(__file__).resolve().parent.parent
STT_MODELS_DIR = BASE_DIR / "backend" / "models" / "stt"
STT_MODELS_DIR.mkdir(parents=True, exist_ok=True)

FREE_TIER_LOCAL_MODELS = [
    "tiny.en",
    "tiny",
    "base.en",
    "base",
    "small",
    "distil-small.en",
]


def main() -> None:
    print(f"Downloading free-tier STT models into: {STT_MODELS_DIR}")
    for model_name in FREE_TIER_LOCAL_MODELS:
        print(f"-> Downloading/verifying '{model_name}'...")
        WhisperModel(
            model_name,
            device="cpu",
            compute_type="int8",
            download_root=str(STT_MODELS_DIR),
        )
        print(f"   [OK] '{model_name}' ready.")
    print("All free-tier local STT models downloaded successfully.")


if __name__ == "__main__":
    main()
