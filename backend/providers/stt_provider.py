import asyncio
import io
import json
import logging
import math
import os
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from backend.config import BASE_DIR, settings

logger = logging.getLogger("ZavranAI.STT")

STT_MODELS_DIR = Path(BASE_DIR) / "backend" / "models" / "stt"
LOCAL_WHISPER_MODELS: List[str] = [
    "small",
    "distil-small.en",
    "base",
    "base.en",
    "tiny",
    "tiny.en",
]
GROQ_FREE_STT_MODELS: List[str] = [
    "whisper-large-v3-turbo",
    "whisper-large-v3",
]
HF_FREE_STT_MODELS: List[str] = [
    "openai/whisper-large-v3-turbo",
    "openai/whisper-small",
    "facebook/wav2vec2-base-960h",
]


class LocalWhisperSTTProvider:
    """
    Free, local Speech-to-Text provider powered by faster-whisper (CTranslate2).
    Runs completely locally using downloaded models in backend/models/stt/.
    """

    _model_cache: Dict[str, Any] = {}
    _lock = threading.Lock()

    def __init__(self, default_model: Optional[str] = None):
        self.models_dir = STT_MODELS_DIR
        try:
            self.models_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self.default_model = default_model or os.getenv("STT_LOCAL_MODEL", "small")

    def list_downloaded_models(self) -> List[str]:
        """Returns local Whisper model names whose snapshots exist in backend/models/stt."""
        if not self.models_dir.exists():
            return []
        downloaded: List[str] = []
        for name in LOCAL_WHISPER_MODELS:
            # faster-whisper stores models under models--Systran--faster-whisper-<name>
            # or models--Systran--faster-distil-whisper-small.en
            distil_name = name.replace("distil-", "distil-whisper-")
            patterns = [
                f"models--*--faster-whisper-{name}",
                f"models--*--faster-{distil_name}",
                f"models--*--*{name}*",
            ]
            if any(list(self.models_dir.glob(p)) for p in patterns):
                downloaded.append(name)
        return downloaded

    def _get_model(self, model_name: str):
        from faster_whisper import WhisperModel

        with self._lock:
            if model_name not in self._model_cache:
                # Keep at most one local Whisper model in memory to prevent MKL OOM
                self._model_cache.clear()
                downloaded = self.list_downloaded_models()
                local_only = model_name in downloaded
                self._model_cache[model_name] = WhisperModel(
                    model_name,
                    device="cpu",
                    compute_type="int8",
                    download_root=str(self.models_dir),
                    local_files_only=local_only,
                )
            return self._model_cache[model_name]

    @staticmethod
    def _decode_audio_to_float32(audio_data: bytes):
        """Decodes arbitrary audio bytes (wav, mp3, webm, ogg, m4a) to 16kHz mono float32 ndarray."""
        import av
        import numpy as np

        resampler = av.AudioResampler(format="flt", layout="mono", rate=16000)
        chunks = []
        with av.open(io.BytesIO(audio_data)) as container:
            audio_stream = next((s for s in container.streams if s.type == "audio"), None)
            if audio_stream is None:
                raise ValueError("No audio stream found in candidate recording")
            for frame in container.decode(audio_stream):
                for resampled in resampler.resample(frame):
                    arr = resampled.to_ndarray()
                    chunks.append(arr.reshape(-1))
        for resampled in resampler.resample(None):
            chunks.append(resampled.to_ndarray().reshape(-1))

        if not chunks:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(chunks).astype(np.float32, copy=False)

    def _transcribe_sync(
        self,
        audio_data: bytes,
        model_name: str,
        language: Optional[str] = None,
    ) -> Dict[str, Any]:
        model = self._get_model(model_name)
        audio_array = self._decode_audio_to_float32(audio_data)
        segments_iter, info = model.transcribe(
            audio_array,
            language=language,
            beam_size=1,
            vad_filter=True,
        )
        segments = list(segments_iter)
        transcript = " ".join(seg.text.strip() for seg in segments if seg.text).strip()

        if segments:
            probs = [min(1.0, max(0.0, math.exp(seg.avg_logprob))) for seg in segments]
            confidence = round(sum(probs) / len(probs), 4)
        else:
            confidence = 0.0

        words_count = len(transcript.split()) if transcript else 0
        duration = round(float(getattr(info, "duration", 0.0) or 0.0), 3)
        detected_lang = getattr(info, "language", None) or language or "en"

        return {
            "transcript": transcript,
            "confidence": confidence,
            "audio_duration": duration,
            "words_count": words_count,
            "language": detected_lang,
            "model": model_name,
            "provider": "local_whisper",
            "status": "completed",
        }

    async def transcribe_audio_bytes(
        self,
        audio_data: bytes,
        model_name: Optional[str] = None,
        language: Optional[str] = None,
    ) -> Dict[str, Any]:
        target_model = model_name or self.default_model
        return await asyncio.to_thread(self._transcribe_sync, audio_data, target_model, language)


class GroqFreeSTTProvider:
    """Free-tier cloud Speech-to-Text via Groq Whisper API."""

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or settings.GROQ_API_KEY
        self.url = "https://api.groq.com/openai/v1/audio/transcriptions"

    async def transcribe_audio_bytes(
        self,
        audio_data: bytes,
        model_name: str = "whisper-large-v3-turbo",
        filename: str = "candidate_answer.wav",
    ) -> Dict[str, Any]:
        if not self.api_key:
            raise ValueError("GROQ_API_KEY is not configured")

        headers = {"Authorization": f"Bearer {self.api_key}"}
        files = {"file": (filename, audio_data, "audio/wav")}
        data = {"model": model_name, "response_format": "verbose_json"}

        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(self.url, headers=headers, files=files, data=data)
            resp.raise_for_status()
            payload = resp.json()

        transcript = (payload.get("text") or "").strip()
        duration = float(payload.get("duration") or 0.0)
        return {
            "transcript": transcript,
            "confidence": 0.95 if transcript else 0.0,
            "audio_duration": duration,
            "words_count": len(transcript.split()) if transcript else 0,
            "language": payload.get("language", "en"),
            "model": model_name,
            "provider": "groq_whisper",
            "status": "completed",
        }


class HuggingFaceFreeSTTProvider:
    """Free-tier cloud Speech-to-Text via HuggingFace Inference API."""

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or settings.HF_TOKEN or settings.HUGGINGFACE_API_KEY

    async def transcribe_audio_bytes(
        self,
        audio_data: bytes,
        model_name: str = "openai/whisper-large-v3-turbo",
    ) -> Dict[str, Any]:
        if not self.api_key:
            raise ValueError("HF_TOKEN / HUGGINGFACE_API_KEY is not configured")

        url = f"https://router.huggingface.co/hf-inference/models/{model_name}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "audio/wav",
        }

        async with httpx.AsyncClient(timeout=35.0) as client:
            resp = await client.post(url, headers=headers, content=audio_data)
            resp.raise_for_status()
            payload = resp.json()

        transcript = ""
        if isinstance(payload, dict):
            transcript = (payload.get("text") or "").strip()
        elif isinstance(payload, list) and payload:
            transcript = (payload[0].get("text") or "").strip()

        return {
            "transcript": transcript,
            "confidence": 0.9 if transcript else 0.0,
            "audio_duration": 0.0,
            "words_count": len(transcript.split()) if transcript else 0,
            "model": model_name,
            "provider": "huggingface_stt",
            "status": "completed",
        }


class AssemblyAISTTProvider:
    """
    Dedicated Speech-to-Text (STT) Provider using AssemblyAI API.
    Converts candidate audio recordings into clean text transcripts with confidence metadata.
    Does NOT perform answer evaluation or scoring.
    """

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or settings.ASSEMBLYAI_API_KEY
        self.upload_url = "https://api.assemblyai.com/v2/upload"
        self.transcript_url = "https://api.assemblyai.com/v2/transcript"

    def _get_headers(self) -> Dict[str, str]:
        if not self.api_key:
            raise ValueError("ASSEMBLYAI_API_KEY is not configured in .env")
        return {
            "authorization": self.api_key,
            "content-type": "application/json",
            "User-Agent": "ZavranAI-Backend/1.0",
        }

    async def transcribe_audio_bytes(self, audio_data: bytes) -> Dict[str, Any]:
        """
        Uploads audio buffer to AssemblyAI, triggers transcription job, and polls until complete.
        """
        if not self.api_key:
            raise ValueError("ASSEMBLYAI_API_KEY is not configured")

        upload_req = urllib.request.Request(
            self.upload_url,
            data=audio_data,
            headers={"authorization": self.api_key, "content-type": "application/octet-stream"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(upload_req, timeout=30) as resp:
                upload_res = json.loads(resp.read().decode("utf-8"))
                audio_url = upload_res.get("upload_url")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"AssemblyAI audio upload failed ({e.code}): {e.read().decode('utf-8')}")

        transcript_payload = {
            "audio_url": audio_url,
            "punctuate": True,
            "format_text": True,
            "speech_model": "nano",
        }
        req = urllib.request.Request(
            self.transcript_url,
            data=json.dumps(transcript_payload).encode("utf-8"),
            headers=self._get_headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                job_res = json.loads(resp.read().decode("utf-8"))
                transcript_id = job_res.get("id")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"AssemblyAI transcript request failed ({e.code}): {e.read().decode('utf-8')}")

        polling_url = f"{self.transcript_url}/{transcript_id}"
        poll_req = urllib.request.Request(polling_url, headers=self._get_headers(), method="GET")

        for _ in range(25):
            await asyncio.sleep(1.0)
            try:
                with urllib.request.urlopen(poll_req, timeout=15) as resp:
                    status_res = json.loads(resp.read().decode("utf-8"))
                    status = status_res.get("status")
                    if status == "completed":
                        return {
                            "transcript": status_res.get("text", "").strip(),
                            "confidence": status_res.get("confidence", 1.0),
                            "audio_duration": status_res.get("audio_duration", 0.0),
                            "words_count": len(status_res.get("words", [])),
                            "audio_url": audio_url,
                            "provider": "assemblyai",
                            "model": "nano",
                            "status": "completed",
                        }
                    elif status == "error":
                        raise RuntimeError(f"AssemblyAI transcription error: {status_res.get('error')}")
            except urllib.error.HTTPError as e:
                raise RuntimeError(f"AssemblyAI polling error ({e.code})")

        raise TimeoutError("AssemblyAI transcription timed out")


class MultiTierSTTProvider:
    """
    Unified free-tier + cloud fallback STT orchestrator for listening to candidate answers.
    Priority:
      1. Local downloaded faster-whisper models (small -> distil-small.en -> base -> base.en -> tiny -> tiny.en)
      2. Groq free-tier Whisper API (whisper-large-v3-turbo -> whisper-large-v3)
      3. HuggingFace free-tier Inference API (whisper-large-v3-turbo -> whisper-small -> wav2vec2-base-960h)
      4. AssemblyAI (if configured)
    """

    def __init__(self):
        self.local = LocalWhisperSTTProvider()
        self.groq = GroqFreeSTTProvider()
        self.huggingface = HuggingFaceFreeSTTProvider()
        self.assemblyai = AssemblyAISTTProvider()

    def get_available_models(self) -> Dict[str, Any]:
        return {
            "models_dir": str(STT_MODELS_DIR),
            "local_downloaded": self.local.list_downloaded_models(),
            "local_supported": LOCAL_WHISPER_MODELS,
            "groq_free_models": GROQ_FREE_STT_MODELS if settings.GROQ_API_KEY else [],
            "huggingface_free_models": HF_FREE_STT_MODELS if (settings.HF_TOKEN or settings.HUGGINGFACE_API_KEY) else [],
            "assemblyai_configured": bool(settings.ASSEMBLYAI_API_KEY),
        }

    async def transcribe_audio_bytes(
        self,
        audio_data: bytes,
        preferred_model: Optional[str] = None,
        language: Optional[str] = None,
    ) -> Dict[str, Any]:
        errors: List[str] = []

        # 1. Local downloaded faster-whisper models (100% free, offline, zero rate limit)
        downloaded = self.local.list_downloaded_models()
        candidate_local_models = []
        if preferred_model and preferred_model in LOCAL_WHISPER_MODELS:
            candidate_local_models.append(preferred_model)
        for m in LOCAL_WHISPER_MODELS:
            if m in downloaded and m not in candidate_local_models:
                candidate_local_models.append(m)
        if not candidate_local_models:
            candidate_local_models = [preferred_model or "small", "base", "tiny"]

        for model_name in candidate_local_models:
            try:
                res = await self.local.transcribe_audio_bytes(
                    audio_data, model_name=model_name, language=language
                )
                if res.get("transcript"):
                    return res
                # Valid transcription even if audio was silence
                return res
            except Exception as exc:
                errors.append(f"local:{model_name}: {exc}")
                logger.warning(f"Local Whisper STT ({model_name}) failed: {exc}")

        # 2. Groq free-tier Whisper fallback
        if settings.GROQ_API_KEY:
            for model_name in GROQ_FREE_STT_MODELS:
                try:
                    return await self.groq.transcribe_audio_bytes(audio_data, model_name=model_name)
                except Exception as exc:
                    errors.append(f"groq:{model_name}: {exc}")
                    logger.warning(f"Groq STT ({model_name}) failed: {exc}")

        # 3. HuggingFace free-tier STT fallback
        if settings.HF_TOKEN or settings.HUGGINGFACE_API_KEY:
            for model_name in HF_FREE_STT_MODELS:
                try:
                    return await self.huggingface.transcribe_audio_bytes(audio_data, model_name=model_name)
                except Exception as exc:
                    errors.append(f"hf:{model_name}: {exc}")
                    logger.warning(f"HuggingFace STT ({model_name}) failed: {exc}")

        # 4. AssemblyAI fallback
        if settings.ASSEMBLYAI_API_KEY:
            try:
                return await self.assemblyai.transcribe_audio_bytes(audio_data)
            except Exception as exc:
                errors.append(f"assemblyai: {exc}")
                logger.warning(f"AssemblyAI STT failed: {exc}")

        raise RuntimeError(f"All STT providers failed: {' | '.join(errors)}")
