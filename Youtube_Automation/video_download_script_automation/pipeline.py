"""
YouTube Long Video Chunking & Subtitle Automation Pipeline
===========================================================
- 10분 단위 구간 다운로드 (yt-dlp --download-sections)
- 2단계 자막 추출: youtube-transcript-api 우선 시도 -> 로컬 faster-whisper 폴백
- 10분 구간별 상대 타임스탬프 계산 및 .srt 자막 파일 생성 (학습용 자막 데이터)
- FFmpeg 하드코딩(Burn-in) 자막 합성 영상 생성 (유튜브 재업로드용)
- 100% 로컬 무료 구동 (비용 0원)
"""

import os
import sys
import re
import time
import math
import shutil
import logging
import argparse
import subprocess
import json
import urllib.parse
import urllib.request
from pathlib import Path
from typing import List, Dict, Optional, Tuple

import numpy as np
import yt_dlp
from youtube_transcript_api import YouTubeTranscriptApi
from faster_whisper import WhisperModel
import torch


# =====================================================================
# 로깅 설정
# =====================================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger("yt_pipeline")


# =====================================================================
# 1. 환경 및 FFmpeg 경로 탐색
# =====================================================================
def get_ffmpeg_paths() -> Tuple[str, str]:
    """
    시스템 PATH 또는 WinGet 설치 디렉토리에서 ffmpeg 실행 파일과 상위 bin 디렉토리를 탐색합니다.
    """
    # 1) 시스템 PATH 확인
    ffmpeg_exe = shutil.which("ffmpeg")
    if ffmpeg_exe:
        return ffmpeg_exe, str(Path(ffmpeg_exe).parent)

    # 2) Windows WinGet 디렉토리 자동 탐색
    local_appdata = os.environ.get("LOCALAPPDATA", "")
    if local_appdata:
        winget_candidates = list(Path(local_appdata).glob("Microsoft/WinGet/Packages/**/ffmpeg.exe"))
        if winget_candidates:
            exe_path = str(winget_candidates[0].resolve())
            bin_dir = str(winget_candidates[0].parent.resolve())
            # 프로세스 PATH에 등록하여 yt-dlp 등 서브프로세스가 바로 인식하도록 처리
            os.environ["PATH"] = f"{bin_dir};{os.environ.get('PATH', '')}"
            return exe_path, bin_dir

    # 3) 기본 fallback
    return "ffmpeg", ""


# =====================================================================
# 2. 유튜브 메타데이터 및 ID 추출
# =====================================================================
def extract_video_id(url_or_id: str) -> str:
    """유튜브 URL 문자열에서 11자리 Video ID를 추출합니다."""
    url_or_id = url_or_id.strip()
    if len(url_or_id) == 11 and re.match(r"^[a-zA-Z0-9_-]{11}$", url_or_id):
        return url_or_id

    patterns = [
        r"(?:v=|\/)([0-9A-Za-z_-]{11})",
        r"(?:youtu\.be\/)([0-9A-Za-z_-]{11})",
        r"(?:shorts\/)([0-9A-Za-z_-]{11})",
        r"(?:embed\/)([0-9A-Za-z_-]{11})",
    ]
    for pattern in patterns:
        m = re.search(pattern, url_or_id)
        if m:
            return m.group(1)
    return url_or_id


def get_video_info(url: str) -> Dict:
    """yt-dlp를 사용하여 비디오의 제목, 길이(초), ID 등의 메타데이터를 추출합니다."""
    logger.info(f"비디오 메타데이터 조회 중: {url}")
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        duration = info.get("duration") or 0
        title = info.get("title", "untitled_video")
        video_id = info.get("id") or extract_video_id(url)
        return {
            "id": video_id,
            "title": title,
            "duration": float(duration),
            "webpage_url": info.get("webpage_url", url),
        }


# =====================================================================
# 3. 유튜브 자막 추출 (1단계 우선 시도)
# =====================================================================
def is_youtube_block_error(e: Exception) -> bool:
    """유튜브 IP 차단 또는 429 Too Many Requests 에러 여부를 판정합니다."""
    msg = str(e).lower()
    type_name = type(e).__name__.lower()
    return (
        "ipblock" in type_name
        or "requestblocked" in type_name
        or "block" in type_name
        or "blocked" in msg
        or "blocking requests" in msg
        or "too many requests" in msg
        or "429" in msg
        or "bot" in msg
    )


def fetch_youtube_captions_multi(
    video_id: str,
    target_languages: Tuple[str, ...] = ("en", "ko"),
    max_retries: int = 2,
    retry_delay_sec: int = 60,
    delay_between_languages: int = 60
) -> Dict[str, List[Dict]]:
    """
    youtube-transcript-api를 이용하여 지정된 모든 언어(예: 영어, 한국어)의 자막을 각각 조회합니다.
    수동 자막(is_generated=False)을 자동 생성 자막보다 우선 선택합니다.
    각 언어 자막 요청 사이에 1분(delay_between_languages=60초)의 시간차이를 두어 유튜브 차단을 방지합니다.
    유튜브 IP 차단(IpBlocked / 429) 감지 시 1분(60초) 대기 후 재시도하며, 이미 수집된 언어 자막은 재요청하지 않고 보존합니다.
    반환값: { 'en': [...], 'ko': [...] }
    """
    logger.info(f"[{video_id}] 유튜브 자막(API) 다중 언어 조회 시도: {target_languages} (언어 간 대기 간격: {delay_between_languages}초)...")

    captions_by_lang: Dict[str, List[Dict]] = {}
    transcript_list = None
    last_fetch_time: float = 0.0

    for attempt in range(max_retries + 1):
        blocked = False
        try:
            if transcript_list is None:
                ytt = YouTubeTranscriptApi()
                transcript_list = ytt.list(video_id)

            for lang in target_languages:
                # 이미 수집 완료된 언어는 다시 요청하지 않고 건너뜀
                if lang in captions_by_lang:
                    continue

                # 이전 언어 자막 요청 이후 delay_between_languages 초가 경과하지 않았다면 남은 시간만큼 대기
                if last_fetch_time > 0:
                    elapsed = time.time() - last_fetch_time
                    wait_time = delay_between_languages - elapsed
                    if wait_time > 0:
                        logger.info(
                            f"[{video_id}] 유튜브 IP 차단 방지를 위해 다음 언어 자막({lang}) 요청 전 "
                            f"{wait_time:.1f}초(약 {round(wait_time / 60, 1)}분) 동안 대기합니다..."
                        )
                        time.sleep(wait_time)

                try:
                    # lang 코드로 시작하는 자막 검색 (예: 'en' -> 'en', 'en-US' / 'ko' -> 'ko', 'ko-KR')
                    candidates = [
                        t for t in transcript_list
                        if t.language_code == lang or t.language_code.startswith(f"{lang}-")
                    ]
                    if not candidates:
                        continue
                    candidates.sort(key=lambda t: t.is_generated)
                    chosen = candidates[0]
                    logger.info(f"[{video_id}] [{lang}] 자막 발견: 코드={chosen.language_code}, 자동생성={chosen.is_generated}")

                    fetched = chosen.fetch()
                    last_fetch_time = time.time()

                    raw_data = fetched.to_raw_data() if hasattr(fetched, "to_raw_data") else fetched
                    cleaned = []
                    for item in raw_data:
                        start = float(item.get("start", 0) if isinstance(item, dict) else getattr(item, "start", 0))
                        duration = float(item.get("duration", 0) if isinstance(item, dict) else getattr(item, "duration", 0))
                        text = str(item.get("text", "") if isinstance(item, dict) else getattr(item, "text", "")).strip()
                        if text:
                            cleaned.append({
                                "start": start,
                                "duration": duration,
                                "end": start + duration,
                                "text": text
                            })
                    if cleaned:
                        captions_by_lang[lang] = cleaned
                        logger.info(f"[{video_id}] [{lang}] 자막 {len(cleaned)}개 세그먼트 로드 완료.")
                except Exception as lang_e:
                    last_fetch_time = time.time()
                    if is_youtube_block_error(lang_e):
                        logger.warning(f"[{video_id}] [{lang}] 자막 다운로드 중 유튜브 IP 차단 감지: {lang_e}")
                        blocked = True
                        break
                    else:
                        logger.warning(f"[{video_id}] [{lang}] 자막 다운로드 중 오류 발생 (다른 언어는 계속 진행): {lang_e}")

        except Exception as e:
            if is_youtube_block_error(e):
                logger.warning(f"[{video_id}] 유튜브 자막 목록 조회 중 IP 차단 감지: {e}")
                blocked = True
                transcript_list = None
            else:
                logger.warning(f"[{video_id}] 유튜브 자막 조회 중 예외: {e}")

        # 모든 대상 언어 자막이 확보되었으면 즉시 반환
        if all(lang in captions_by_lang for lang in target_languages):
            return captions_by_lang

        if blocked and attempt < max_retries:
            logger.warning(
                f"[{video_id}] 유튜브 차단(IP Block) 회피를 위해 {retry_delay_sec}초(1분) 동안 대기 후 다시 시도합니다... "
                f"(시도 {attempt + 1}/{max_retries})"
            )
            time.sleep(retry_delay_sec)
            last_fetch_time = 0.0  # retry_delay_sec 동안 대기했으므로 재시도 시 불필요한 추가 대기 방지
            continue

        if captions_by_lang:
            logger.info(f"[{video_id}] 확보된 언어 자막: {list(captions_by_lang.keys())}")
            return captions_by_lang

        if blocked:
            logger.warning(f"[{video_id}] {max_retries}회 재시도 후에도 차단이 지속되어 2단계 로컬 AI(faster-whisper) 폴백으로 안전하게 전환합니다.")
            return {}

        return captions_by_lang

    return captions_by_lang


def merge_bilingual_captions(primary_caps: List[Dict], secondary_caps: List[Dict]) -> List[Dict]:
    """
    주 언어(예: 영어)와 부 언어(예: 한국어)를 타임스탬프 기준으로 병합하여 이중 자막을 생성합니다.
    (상단: 주 언어, 하단: 부 언어)
    """
    if not secondary_caps:
        return primary_caps
    if not primary_caps:
        return secondary_caps

    merged = []
    for p in primary_caps:
        p_start = p["start"]
        p_end = p["end"]

        # 겹치는 부 언어 세그먼트 탐색
        matched = [
            s["text"] for s in secondary_caps
            if s["start"] < p_end and s["end"] > p_start
        ]
        sec_text = " ".join(matched) if matched else ""
        if sec_text:
            combined = f"{p['text']}\n{sec_text}"
        else:
            combined = p["text"]

        merged.append({
            "start": p_start,
            "end": p_end,
            "text": combined
        })
    return merged


# =====================================================================
# 4. yt-dlp 구간별 다운로드 (--download-sections)
# =====================================================================
def format_seconds_to_hms(seconds: float) -> str:
    """초 단위를 HH:MM:SS 형식 문자열로 변환합니다."""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def parse_time_str(time_val) -> float:
    """
    '01:30', '00:01:30', '90' 등의 시간 표기 문자열을 초(float) 단위로 변환합니다.
    """
    if time_val is None:
        return 0.0
    s = str(time_val).strip()
    if not s:
        return 0.0
    if ":" in s:
        parts = [float(p) for p in s.split(":")]
        if len(parts) == 3:
            return parts[0] * 3600 + parts[1] * 60 + parts[2]
        elif len(parts) == 2:
            return parts[0] * 60 + parts[1]
    return float(s)


def download_video_section(
    url: str,
    start_sec: float,
    end_sec: float,
    output_path: Path,
    ffmpeg_dir: str,
    max_height: int = 1080
) -> bool:
    """
    yt-dlp의 --download-sections를 사용하여 지정된 구간만 경량 다운로드합니다.
    최대 해상도를 제한(기본 1080p)하고 ultrafast 프리셋을 주입하여 대용량 영상의 과도한 CPU 재인코딩을 방지합니다.
    """
    start_str = format_seconds_to_hms(start_sec)
    end_str = format_seconds_to_hms(end_sec)
    logger.info(f"구간 다운로드 시작: {start_str} ~ {end_str} -> {output_path.name}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_tmpl = str(output_path.with_suffix("")) + ".%(ext)s"
    format_str = f"bv*[height<={max_height}][ext=mp4]+ba*[ext=m4a]/bv*[height<={max_height}]+ba/b[height<={max_height}]/best"

    cmd = [
        "yt-dlp",
        "--download-sections", f"*{start_str}-{end_str}",
        "--force-keyframes-at-cuts",
        "--downloader-args", "ffmpeg:-preset ultrafast",
        "-f", format_str,
        "--merge-output-format", "mp4",
        "-o", temp_tmpl,
        "--no-playlist",
    ]
    if ffmpeg_dir:
        cmd.extend(["--ffmpeg-location", ffmpeg_dir])
    cmd.append(url)

    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        logger.error(f"구간 다운로드 실패: {res.stderr}")
        return False

    # 다운로드된 파일명 확인 및 output_path로 정규화
    if not output_path.exists():
        candidates = list(output_path.parent.glob(f"{output_path.stem}*.mp4"))
        if candidates:
            shutil.move(str(candidates[0]), str(output_path))
        else:
            logger.error(f"다운로드된 결과 파일을 찾을 수 없습니다: {output_path}")
            return False

    logger.info(f"구간 다운로드 완료: {output_path.name} ({output_path.stat().st_size / (1024*1024):.1f} MB)")
    return True


# =====================================================================
# 5. 로컬 faster-whisper 자막 생성 (2단계 폴백)
# =====================================================================
_WHISPER_MODEL_CACHE = {}

def get_whisper_model(model_size: str = "base") -> WhisperModel:
    """faster-whisper 모델을 싱글톤으로 로드하여 메모리와 로딩 시간을 절약합니다."""
    if model_size not in _WHISPER_MODEL_CACHE:
        device = "cuda" if torch.cuda.is_available() else "cpu"
        compute_type = "float16" if device == "cuda" else "int8"
        logger.info(f"faster-whisper 모델 초기화: model='{model_size}', device='{device}', compute_type='{compute_type}'")
        _WHISPER_MODEL_CACHE[model_size] = WhisperModel(
            model_size,
            device=device,
            compute_type=compute_type
        )
    return _WHISPER_MODEL_CACHE[model_size]


def load_audio_via_ffmpeg(media_path: Path, ffmpeg_exe: str) -> np.ndarray:
    """
    FFmpeg를 통해 미디어 파일에서 16kHz mono float32 오디오 버퍼를 직접 추출합니다.
    (PyAV 버전 호환성 문제 방지 및 고속 스트리밍 디코딩)
    """
    cmd = [
        ffmpeg_exe,
        "-nostdin",
        "-threads", "0",
        "-i", str(media_path),
        "-f", "s16le",
        "-ac", "1",
        "-acodec", "pcm_s16le",
        "-ar", "16000",
        "-"
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    return np.frombuffer(proc.stdout, np.int16).flatten().astype(np.float32) / 32768.0


def transcribe_section_whisper(
    video_path: Path,
    ffmpeg_exe: str,
    model_size: str = "base"
) -> Tuple[List[Dict], str]:
    """
    다운로드된 10분 구간 영상에서 faster-whisper로 음성을 인식하고 타임스탬프와 텍스트를 생성합니다.
    반환되는 시간은 이미 해당 구간(0초 시작) 기준이며, (세그먼트 리스트, 감지된 언어 코드)를 반환합니다.
    """
    logger.info(f"[{video_path.name}] faster-whisper 로컬 전사 시작...")
    audio = load_audio_via_ffmpeg(video_path, ffmpeg_exe)
    model = get_whisper_model(model_size)

    # VAD(Voice Activity Detection) 필터 적용으로 침묵 구간 오인식 방지
    segments, info = model.transcribe(
        audio,
        beam_size=5,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=500)
    )

    result_segments = []
    for s in segments:
        text = s.text.strip()
        if text:
            result_segments.append({
                "start": float(s.start),
                "end": float(s.end),
                "duration": float(s.end - s.start),
                "text": text
            })
    detected_lang = getattr(info, "language", "en") or "en"
    logger.info(f"[{video_path.name}] faster-whisper 전사 완료: 언어={detected_lang}, 세그먼트={len(result_segments)}개")
    return result_segments, detected_lang


# =====================================================================
# 5-1. 무료 Google Translate 자동 번역 엔진
# =====================================================================
def translate_text_single(text: str, src: str = "en", tgt: str = "ko") -> str:
    """단일 텍스트를 무료 Google Translate 웹 엔드포인트를 통해 번역합니다."""
    text_clean = text.strip()
    if not text_clean:
        return ""
    try:
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl={src}&tl={tgt}&dt=t&q=" + urllib.parse.quote(text_clean)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return "".join([part[0] for part in data[0] if part[0]])
    except Exception as e:
        logger.warning(f"단일 문장 번역 실패 ('{text_clean[:30]}...'): {e}")
        return text_clean


def translate_captions(
    segments: List[Dict],
    src_lang: str = "en",
    tgt_lang: str = "ko"
) -> List[Dict]:
    """
    자막 세그먼트 리스트의 텍스트를 대상 언어(기본값: 한국어 'ko')로 고속 번역합니다.
    속도 극대화를 위해 35개 단위로 일괄(Batch) 번역하고, 줄바꿈 불일치 시 개별 번역으로 안전하게 폴백합니다.
    """
    if not segments:
        return []

    logger.info(f"자막 자동 번역 시작 ({src_lang} -> {tgt_lang}): 총 {len(segments)}개 세그먼트...")
    texts = [seg["text"].replace("\n", " ").strip() for seg in segments]
    translated_texts = []
    chunk_size = 35

    for i in range(0, len(texts), chunk_size):
        chunk = texts[i:i + chunk_size]
        joined = "\n".join(chunk)
        chunk_success = False
        try:
            url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl={src_lang}&tl={tgt_lang}&dt=t&q=" + urllib.parse.quote(joined)
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                full_trans = "".join([part[0] for part in data[0] if part[0]])
                split_lines = [l.strip() for l in full_trans.split("\n") if l.strip()]
                if len(split_lines) == len(chunk):
                    translated_texts.extend(split_lines)
                    chunk_success = True
        except Exception as e:
            logger.debug(f"배치 번역 일시 오류({i}~{i+chunk_size}): {e}")

        if not chunk_success:
            # 개별 라인 폴백 번역
            for t in chunk:
                translated_texts.append(translate_text_single(t, src=src_lang, tgt=tgt_lang))

    result_segments = []
    for seg, trans_text in zip(segments, translated_texts):
        result_segments.append({
            "start": seg["start"],
            "end": seg["end"],
            "duration": seg.get("duration", seg["end"] - seg["start"]),
            "text": trans_text if trans_text else seg["text"]
        })

    logger.info(f"자막 자동 번역 완료 ({src_lang} -> {tgt_lang}): {len(result_segments)}개 세그먼트 완료")
    return result_segments


def parse_srt_time(time_str: str) -> float:
    """SRT 타임코드(HH:MM:SS,mmm)를 초 단위(float)로 변환합니다."""
    time_str = time_str.strip().replace(",", ".")
    parts = time_str.split(":")
    if len(parts) == 3:
        return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
    elif len(parts) == 2:
        return float(parts[0]) * 60 + float(parts[1])
    return float(time_str)


def parse_srt_file(srt_path: Path) -> List[Dict]:
    """기존 .srt 자막 파일을 읽어 세그먼트 리스트로 파싱합니다."""
    if not srt_path.exists():
        return []
    with open(srt_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()

    blocks = re.split(r"\n\s*\n", content.strip())
    segments = []
    time_pattern = re.compile(r"(\d{2}:\d{2}:\d{2}[,\.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,\.]\d{3})")
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        time_idx = -1
        m = None
        for i, line in enumerate(lines):
            m = time_pattern.search(line)
            if m:
                time_idx = i
                break
        if m and time_idx != -1:
            start_sec = parse_srt_time(m.group(1))
            end_sec = parse_srt_time(m.group(2))
            text = "\n".join(lines[time_idx + 1:])
            if text:
                segments.append({
                    "start": start_sec,
                    "end": end_sec,
                    "duration": end_sec - start_sec,
                    "text": text
                })
    return segments


# =====================================================================
# 6. 타임스탬프 상대 시간 보정 및 .srt 생성
# =====================================================================
def format_srt_time(seconds: float) -> str:
    """초 단위 시간을 SRT 표준 타임코드(HH:MM:SS,mmm)로 변환합니다."""
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int(round((seconds - int(seconds)) * 1000))
    if ms >= 1000:
        s += 1
        ms = 0
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def filter_and_offset_captions(
    full_captions: List[Dict],
    chunk_start: float,
    chunk_end: float
) -> List[Dict]:
    """
    전체 자막 중 현재 10분 구간에 포함되는 세그먼트를 추출하고,
    시작점을 0초 기준(start_sec 만큼 차감)으로 상대 보정합니다.
    """
    section_captions = []
    for cap in full_captions:
        cap_start = cap["start"]
        cap_end = cap.get("end", cap_start + cap.get("duration", 0))

        # 현재 구간과 겹치는지 검사
        if cap_start < chunk_end and cap_end > chunk_start:
            rel_start = max(0.0, cap_start - chunk_start)
            rel_end = max(rel_start + 0.2, min(chunk_end - chunk_start, cap_end - chunk_start))
            section_captions.append({
                "start": rel_start,
                "end": rel_end,
                "text": cap["text"]
            })
    return section_captions


def write_srt_file(segments: List[Dict], srt_path: Path):
    """자막 세그먼트 리스트를 .srt 자막 파일로 저장합니다."""
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    with open(srt_path, "w", encoding="utf-8") as f:
        for idx, seg in enumerate(segments, start=1):
            start_str = format_srt_time(seg["start"])
            end_str = format_srt_time(seg["end"])
            # 다중 라인(이중 자막 등) 개행을 보존하고 각 줄의 양끝 공백만 정돈
            raw_text = str(seg.get("text", "")).strip()
            lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
            text = "\n".join(lines)
            f.write(f"{idx}\n{start_str} --> {end_str}\n{text}\n\n")
    logger.info(f"SRT 자막 파일 저장 완료: {srt_path.name} ({len(segments)} 라인)")


# =====================================================================
# =====================================================================
# 7. FFmpeg 자막 하드코딩 (Burn-in) 및 배경음악(BGM) 합성
# =====================================================================
def check_audio_stream(media_path: Path, ffmpeg_exe: str) -> bool:
    """미디어 파일에 오디오 스트림이 존재하는지 검사합니다."""
    try:
        probe_exe = str(Path(ffmpeg_exe).parent / "ffprobe.exe")
        if not Path(probe_exe).exists():
            probe_exe = shutil.which("ffprobe") or "ffprobe"
        cmd = [
            probe_exe,
            "-v", "error",
            "-select_streams", "a",
            "-show_entries", "stream=codec_type",
            "-of", "csv=p=0",
            str(media_path)
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return "audio" in res.stdout.lower()
    except Exception:
        return True


def resolve_bgm_path(bgm_input: Optional[str]) -> Optional[Path]:
    """
    사용자가 지정한 BGM 파일 경로를 안전하게 확인하고 실제 Path 객체로 반환합니다.
    (Windows 환경에서 '/bgm.mp3' 형태 입력이나 상대 경로 처리 방어)
    """
    if not bgm_input:
        return None
    raw = str(bgm_input).strip()
    if not raw:
        return None

    # 1) 원본 Path 직접 확인
    p = Path(raw)
    if p.exists() and p.is_file():
        return p.resolve()

    # 2) 선행 슬래시나 역슬래시 제거 후 현재 작업 디렉토리 기준 확인
    stripped = raw.lstrip("/\\")
    p_stripped = Path(stripped)
    if p_stripped.exists() and p_stripped.is_file():
        return p_stripped.resolve()

    # 3) 스크립트 실행 위치(video_download_script_automation) 기준 확인
    script_dir = Path(__file__).parent.resolve()
    if (script_dir / stripped).exists() and (script_dir / stripped).is_file():
        return (script_dir / stripped).resolve()

    # 4) 상위 디렉토리 탐색
    for parent in [Path.cwd(), script_dir, Path.cwd().parent]:
        cand = list(parent.glob(f"**/{stripped}"))
        if cand and cand[0].is_file():
            return cand[0].resolve()

    return p.resolve()


def burn_subtitles_ffmpeg(
    input_video: Path,
    srt_path: Path,
    output_video: Path,
    ffmpeg_exe: str,
    bgm_path: Optional[Path] = None,
    bgm_start_sec: float = 0.0,
    bgm_end_sec: Optional[float] = None,
    bgm_volume: float = 0.2,
    bgm_fade_sec: float = 1.5,
    chunk_duration: Optional[float] = None
) -> bool:
    """
    FFmpeg subtitles 필터를 사용하여 .srt 자막을 영상에 영구 하드코딩 합성합니다.
    BGM이 지정된 경우 배경음악의 특정 시간대를 슬라이싱하고 볼륨/페이드 인·아웃을 적용하여 믹싱합니다.
    Windows 경로 이스케이프 및 유튜브 최적화 인코딩(H.264 / AAC)을 적용합니다.
    자막 파일 경로에 작은따옴표(')나 특수문자가 포함된 경우 FFmpeg subtitles 필터 파서가
    따옴표를 벗겨내며 'Unable to open ...' 에러가 발생하는 문제를 방지하기 위해,
    안전한 임시 자막 경로를 생성하여 합성을 수행합니다.
    """
    output_video.parent.mkdir(parents=True, exist_ok=True)
    logger.info(f"FFmpeg 자막 합성 시작: {input_video.name} + {srt_path.name} -> {output_video.name}")

    temp_srt = None
    target_srt = srt_path
    # 작은따옴표(') 등 특수문자로 인한 FFmpeg subtitles 필터 파싱 실패 방지:
    # 경로에 작은따옴표(')가 포함되어 있으면 안전한 임시 파일로 복사하여 사용
    if "'" in str(srt_path.resolve()) or " " in str(srt_path.resolve()):
        temp_srt = Path(f"_temp_burn_{int(time.time() * 1000)}.srt").resolve()
        shutil.copy2(srt_path, temp_srt)
        target_srt = temp_srt

    try:
        # FFmpeg 필터 내 Windows 특수문자 이스케이프 ('\' -> '/', ':' -> '\:')
        escaped_srt = str(target_srt.resolve()).replace("\\", "/").replace(":", r"\:")

        # 가독성 높은 자막 스타일 (흰색 글자, 검은색 외곽선, 하단 여백)
        style = (
            "FontSize=20,"
            "PrimaryColour=&H00FFFFFF,"
            "OutlineColour=&H00000000,"
            "BorderStyle=3,"
            "Outline=1.5,"
            "Shadow=0,"
            "MarginV=28"
        )
        subtitles_filter = f"subtitles='{escaped_srt}':force_style='{style}'"

        if bgm_path and bgm_path.exists():
            logger.info(
                f"배경음악(BGM) 믹싱 모드: {bgm_path.name} "
                f"(시작={bgm_start_sec}초, 볼륨={bgm_volume}, 페이드={bgm_fade_sec}초)"
            )
            has_voice = check_audio_stream(input_video, ffmpeg_exe)

            # 페이드 인/아웃 필터 구성
            fade_parts = []
            if bgm_fade_sec > 0:
                in_d = bgm_fade_sec
                if chunk_duration and chunk_duration > 0:
                    in_d = min(bgm_fade_sec, chunk_duration / 2)
                fade_parts.append(f"afade=t=in:ss=0:d={in_d:.2f}")

                if chunk_duration and chunk_duration > in_d:
                    out_d = min(bgm_fade_sec, chunk_duration / 2)
                    out_st = max(0.0, chunk_duration - out_d)
                    fade_parts.append(f"afade=t=out:st={out_st:.2f}:d={out_d:.2f}")

            fade_str = ("," + ",".join(fade_parts)) if fade_parts else ""

            cmd = [
                ffmpeg_exe,
                "-y",
                "-i", str(input_video),
            ]
            if bgm_start_sec > 0:
                cmd.extend(["-ss", str(bgm_start_sec)])
            if bgm_end_sec and bgm_end_sec > bgm_start_sec:
                cmd.extend(["-to", str(bgm_end_sec)])
            cmd.extend(["-i", str(bgm_path)])

            if has_voice:
                filter_complex = (
                    f"[0:v]{subtitles_filter}[v];"
                    f"[0:a]volume=1.0[voice];"
                    f"[1:a]volume={bgm_volume}{fade_str}[bgm];"
                    f"[voice][bgm]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[a]"
                )
            else:
                filter_complex = (
                    f"[0:v]{subtitles_filter}[v];"
                    f"[1:a]volume={bgm_volume}{fade_str}[a]"
                )

            cmd.extend([
                "-filter_complex", filter_complex,
                "-map", "[v]",
                "-map", "[a]",
                "-c:v", "libx264",
                "-crf", "21",
                "-preset", "veryfast",
                "-c:a", "aac",
                "-b:a", "192k",
                str(output_video)
            ])
        else:
            cmd = [
                ffmpeg_exe,
                "-y",
                "-i", str(input_video),
                "-vf", subtitles_filter,
                "-c:v", "libx264",
                "-crf", "21",
                "-preset", "veryfast",
                "-c:a", "aac",
                "-b:a", "192k",
                str(output_video)
            ]

        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            logger.error(f"FFmpeg 자막/BGM 합성 실패: {res.stderr}")
            return False

        logger.info(f"자막/영상 합성 완료! 최종 영상: {output_video.name} ({output_video.stat().st_size / (1024*1024):.1f} MB)")
        return True
    finally:
        if temp_srt and temp_srt.exists():
            try:
                temp_srt.unlink()
            except Exception:
                pass



# =====================================================================
# 8. 파이프라인 전체 오케스트레이션
# =====================================================================
def process_video_pipeline(
    url: str,
    output_dir: str = "./output",
    chunk_minutes: float = 10.0,
    chunk_sec: Optional[float] = None,
    section_range: Optional[Tuple[float, float]] = None,
    languages: Tuple[str, ...] = ("en", "ko"),
    burn_lang: str = "ko",
    whisper_model_size: str = "base",
    keep_raw_chunks: bool = True,
    max_parts: Optional[int] = None,
    max_height: int = 1080,
    force_reburn: bool = False,
    transcript_delay: int = 60,
    bgm_path: Optional[str] = None,
    bgm_start: Optional[str] = None,
    bgm_end: Optional[str] = None,
    bgm_volume: float = 0.2,
    bgm_fade: float = 1.5
) -> Dict:
    """
    유튜브 영상 처리 메인 파이프라인:
    - 1) 사용자 지정 구간 길이(분/초) 분할 또는 쇼츠용 특정 시간대 슬라이싱
    - 2) youtube-transcript-api를 통해 영어(en)와 한국어(ko) 자막을 각각 추출하여 2개 파일로 분리 저장 (언어 간 1분 시간차이 적용)
    - 3) 0초 기준 상대 타임스탬프 .srt 자막 생성 (_en.srt, _ko.srt)
    - 4) FFmpeg 자막 하드코딩 영상 렌더링 (한국어 자막만 합성, 선택 시 BGM 특정 구간 믹싱)
    - 5) 출력 디렉토리 하위에 '영상 제목' 폴더를 자동 생성하여 결과 분류
    """
    ffmpeg_exe, ffmpeg_dir = get_ffmpeg_paths()
    logger.info(f"사용 FFmpeg 경로: {ffmpeg_exe}")

    # BGM 설정 확인 및 해석
    resolved_bgm = resolve_bgm_path(bgm_path)
    if bgm_path and (not resolved_bgm or not resolved_bgm.exists()):
        logger.warning(f"지정한 BGM 파일을 찾을 수 없습니다: {bgm_path} (BGM 없이 계속 진행합니다)")
        resolved_bgm = None
    elif resolved_bgm:
        logger.info(
            f"배경음악(BGM) 설정 완료: {resolved_bgm.name} "
            f"(시작={bgm_start or '00:00'}, 종료={bgm_end or '영상길이에 맞춤'}, 볼륨={bgm_volume}, 페이드={bgm_fade}초)"
        )

    bgm_start_sec = parse_time_str(bgm_start) if bgm_start else 0.0
    bgm_end_sec = parse_time_str(bgm_end) if bgm_end else None

    # 1) 비디오 메타데이터 조회
    info = get_video_info(url)
    total_duration = info["duration"]
    legacy_safe_title = re.sub(r'[\\/*?:"<>|]', "", info["title"]).strip().replace(" ", "_")[:60]
    safe_title = re.sub(r'[\\/*?:"<>|\']', "", info["title"]).strip().replace(" ", "_")[:60]

    # 기존에 작은따옴표(')가 포함된 폴더가 이미 존재하는 경우 기존 작업물 재사용
    if (Path(output_dir).resolve() / legacy_safe_title).exists():
        safe_title = legacy_safe_title

    video_id = info["id"]

    logger.info(f"=== 작업 대상: [{safe_title}] (ID: {video_id}, 총길이: {format_seconds_to_hms(total_duration)}) ===")

    # 3번 요구사항: output 디렉토리 하위에 영상 제목으로 전용 폴더 생성
    video_base_dir = Path(output_dir).resolve() / safe_title
    raw_dir = video_base_dir / "01_raw_chunks"
    srt_dir = video_base_dir / "02_subtitles_srt"
    burned_dir = video_base_dir / "03_burned_videos"

    for d in [raw_dir, srt_dir, burned_dir]:
        d.mkdir(parents=True, exist_ok=True)

    # 2) 1단계: 전체 유튜브 자막 다중 언어(영어, 한국어 등) 조회 시도 (언어 간 1분 간격 시간차이 적용)
    captions_by_lang = fetch_youtube_captions_multi(
        video_id,
        target_languages=languages,
        delay_between_languages=transcript_delay
    )
    using_youtube_api = len(captions_by_lang) > 0

    if using_youtube_api:
        logger.info(f"[자막 모드] 유튜브 자막 발견 언어: {list(captions_by_lang.keys())} (1단계 성공)")
    else:
        logger.info("[자막 모드] 로컬 faster-whisper AI 음성인식 사용 (2단계 폴백 가동)")

    # 1번 & 2번 요구사항: 쇼츠 부분 슬라이싱 vs 사용자 지정 구간 분할 계산
    intervals = []
    if section_range is not None:
        # [쇼츠 / 부분 슬라이싱 모드]
        start_sec, end_sec = section_range
        start_sec = max(0.0, start_sec)
        end_sec = min(total_duration, end_sec) if total_duration > 0 else end_sec
        if end_sec <= start_sec:
            end_sec = start_sec + 60.0  # 기본 1분
        tag = f"shorts_{format_seconds_to_hms(start_sec).replace(':', '')}_{format_seconds_to_hms(end_sec).replace(':', '')}"
        intervals.append((start_sec, end_sec, tag))
        logger.info(f"[실행 모드] 쇼츠/부분 슬라이싱: {format_seconds_to_hms(start_sec)} ~ {format_seconds_to_hms(end_sec)} (총 {end_sec - start_sec:.1f}초)")
    else:
        # [사용자 지정 구간 분할 모드] (초 단위 또는 분 단위 자유 설정)
        effective_chunk_sec = chunk_sec if (chunk_sec and chunk_sec > 0) else (chunk_minutes * 60.0)
        total_parts = math.ceil(total_duration / effective_chunk_sec) if total_duration > 0 else 1
        if max_parts and max_parts > 0:
            total_parts = min(total_parts, max_parts)

        for part_idx in range(total_parts):
            start_sec = part_idx * effective_chunk_sec
            end_sec = min((part_idx + 1) * effective_chunk_sec, total_duration) if total_duration > 0 else start_sec + effective_chunk_sec
            tag = f"part_{part_idx + 1:03d}_{format_seconds_to_hms(start_sec).replace(':', '')}_{format_seconds_to_hms(end_sec).replace(':', '')}"
            intervals.append((start_sec, end_sec, tag))
        logger.info(f"[실행 모드] 구간 분할: 총 {len(intervals)}개 파트 (구간당 길이: {effective_chunk_sec:.0f}초 / {effective_chunk_sec/60:.1f}분)")

    summary_results = {
        "video_id": video_id,
        "title": info["title"],
        "safe_title": safe_title,
        "video_base_dir": str(video_base_dir),
        "total_duration": total_duration,
        "total_parts": len(intervals),
        "subtitle_source": list(captions_by_lang.keys()) if using_youtube_api else ["faster_whisper"],
        "processed_parts": [],
        "failed_parts": []
    }

    # 4) 구간별 처리 루프
    total_count = len(intervals)
    for idx, (start_sec, end_sec, part_tag) in enumerate(intervals, start=1):
        logger.info(f"\n-------------------------------------------------------------")
        logger.info(f"진행 중: [{idx}/{total_count}] {format_seconds_to_hms(start_sec)} ~ {format_seconds_to_hms(end_sec)} ({part_tag})")
        logger.info(f"-------------------------------------------------------------")

        raw_video_path = raw_dir / f"{safe_title}_{part_tag}_raw.mp4"
        ko_srt_path = srt_dir / f"{safe_title}_{part_tag}_ko.srt"
        en_srt_path = srt_dir / f"{safe_title}_{part_tag}_en.srt"
        whisper_srt_path = srt_dir / f"{safe_title}_{part_tag}_whisper.srt"
        burned_video_path = burned_dir / f"{safe_title}_{part_tag}_burned.mp4"

        # 영상에 합성할 기본 목표 자막 파일 식별 (기본값: 한국어 자막만 합성)
        target_burn_srt = ko_srt_path if burn_lang == "ko" else (en_srt_path if burn_lang == "en" else ko_srt_path)

        # 사용자가 자막 파일(.srt)을 직접 수정한 경우 감지:
        # 자막 파일의 수정 시간(st_mtime)이 기존 합성 영상보다 최신이면 자동으로 재합성 실행!
        srt_is_newer = False
        if target_burn_srt and target_burn_srt.exists() and burned_video_path.exists():
            if target_burn_srt.stat().st_mtime > burned_video_path.stat().st_mtime:
                srt_is_newer = True
                logger.info(f"파트 [{idx}/{total_count}] 자막 파일 수정 감지 ({target_burn_srt.name}): 수정된 자막으로 영상을 재합성합니다.")

        # 건너뛰기 조건:
        # 1. 최종 합성 영상이 이미 존재하고
        # 2. 한국어 자막(_ko.srt)과 영어 자막(_en.srt)이 둘 다 반드시 존재하며 (2종류 필수 완비)
        # 3. 자막 파일이 수정되지 않았고
        # 4. 강제 재합성(force_reburn)이 아닐 때만 건너뛰기
        if (
            burned_video_path.exists()
            and burned_video_path.stat().st_size > 1024
            and ko_srt_path.exists()
            and en_srt_path.exists()
            and not srt_is_newer
            and not force_reburn
        ):
            logger.info(f"파트 [{idx}/{total_count}] 이미 최종 완료됨 (한국어/영어 자막 및 합성 영상 완비): 건너뜁니다 ({burned_video_path.name})")
            summary_results["processed_parts"].append({
                "part": idx,
                "tag": part_tag,
                "start": start_sec,
                "end": end_sec,
                "en_srt": str(en_srt_path),
                "ko_srt": str(ko_srt_path),
                "burned_video": str(burned_video_path)
            })
            continue

        try:
            # Step A: 구간 다운로드 (기존 파일이 유효하면 재사용)
            if not raw_video_path.exists() or raw_video_path.stat().st_size < 1024:
                success = download_video_section(url, start_sec, end_sec, raw_video_path, ffmpeg_dir, max_height)
                if not success:
                    logger.error(f"파트 {idx} 다운로드 실패로 건너뜁니다.")
                    summary_results["failed_parts"].append({"part": idx, "tag": part_tag, "reason": "download_failed"})
                    continue
            else:
                logger.info(f"기존 다운로드 파일 재사용: {raw_video_path.name}")

            # Step B: 자막 생성 (한국어, 영어 2종류 필수 생성)
            en_caps = None
            ko_caps = None

            # B-1. 기존 파일 보존 검사 (사용자가 직접 수정한 파일이 있으면 최우선 보존)
            if en_srt_path.exists() and en_srt_path.stat().st_size > 0:
                logger.info(f"기존 영어 자막 보존(사용자 수정본 유지): {en_srt_path.name}")
                en_caps = parse_srt_file(en_srt_path)
            if ko_srt_path.exists() and ko_srt_path.stat().st_size > 0:
                logger.info(f"기존 한국어 자막 보존(사용자 수정본 유지): {ko_srt_path.name}")
                ko_caps = parse_srt_file(ko_srt_path)

            # B-2. 기존 whisper.srt 파일이 있고 en 또는 ko가 없는 경우 재활용
            if (not en_caps or not ko_caps) and whisper_srt_path.exists() and whisper_srt_path.stat().st_size > 0:
                logger.info(f"기존 Whisper 전사 자막 발견: {whisper_srt_path.name}")
                whisper_parsed = parse_srt_file(whisper_srt_path)
                if whisper_parsed:
                    if not en_caps:
                        en_caps = whisper_parsed
                        write_srt_file(en_caps, en_srt_path)
                    if not ko_caps:
                        ko_caps = translate_captions(en_caps, src_lang="en", tgt_lang="ko")
                        write_srt_file(ko_caps, ko_srt_path)

            # B-3. 유튜브 자막에서 추출 시도 (en 또는 ko가 아직 없는 경우)
            if (not en_caps or not ko_caps) and using_youtube_api:
                if not en_caps and "en" in captions_by_lang:
                    filtered_en = filter_and_offset_captions(captions_by_lang["en"], start_sec, end_sec)
                    if filtered_en:
                        en_caps = filtered_en
                        write_srt_file(en_caps, en_srt_path)
                if not ko_caps and "ko" in captions_by_lang:
                    filtered_ko = filter_and_offset_captions(captions_by_lang["ko"], start_sec, end_sec)
                    if filtered_ko:
                        ko_caps = filtered_ko
                        write_srt_file(ko_caps, ko_srt_path)

            # B-4. 유튜브 자막으로도 채워지지 않은 경우 상호 번역 생성
            # 4-1) 영어 자막만 있고 한국어 자막이 없는 경우 -> 한국어로 자동 번역 생성
            if en_caps and not ko_caps:
                logger.info(f"영어 자막만 존재하므로 한국어 자막을 자동 번역 생성합니다 -> {ko_srt_path.name}")
                ko_caps = translate_captions(en_caps, src_lang="en", tgt_lang="ko")
                write_srt_file(ko_caps, ko_srt_path)
            # 4-2) 한국어 자막만 있고 영어 자막이 없는 경우 -> 영어로 자동 번역 생성
            elif ko_caps and not en_caps:
                logger.info(f"한국어 자막만 존재하므로 영어 자막을 자동 번역 생성합니다 -> {en_srt_path.name}")
                en_caps = translate_captions(ko_caps, src_lang="ko", tgt_lang="en")
                write_srt_file(en_caps, en_srt_path)

            # B-5. 유튜브 자막이 아예 없어 둘 다 없는 경우: faster-whisper AI 음성인식 폴백 가동
            if not en_caps and not ko_caps:
                logger.info(f"[{part_tag}] 자막 부재로 faster-whisper AI 음성인식을 가동합니다...")
                whisper_caps, detected_lang = transcribe_section_whisper(raw_video_path, ffmpeg_exe, whisper_model_size)

                if detected_lang == "ko":
                    ko_caps = whisper_caps
                    write_srt_file(ko_caps, ko_srt_path)
                    logger.info("한국어 음성 인식 완료. 영어 자막을 번역 생성합니다...")
                    en_caps = translate_captions(ko_caps, src_lang="ko", tgt_lang="en")
                    write_srt_file(en_caps, en_srt_path)
                else:
                    en_caps = whisper_caps
                    write_srt_file(en_caps, en_srt_path)
                    logger.info("영어 음성 인식 완료. 한국어 자막을 번역 생성합니다...")
                    ko_caps = translate_captions(en_caps, src_lang=detected_lang if detected_lang else "en", tgt_lang="ko")
                    write_srt_file(ko_caps, ko_srt_path)

            # Step C: FFmpeg 자막 하드코딩 (Burn-in) - 영상에는 무조건 한국어 자막만 합성
            burn_srt_path = ko_srt_path
            if burn_lang == "en":
                burn_srt_path = en_srt_path
            elif burn_lang == "bilingual" and en_caps and ko_caps:
                bilingual_caps = merge_bilingual_captions(en_caps, ko_caps)
                bilingual_srt_path = srt_dir / f"{safe_title}_{part_tag}_bilingual.srt"
                write_srt_file(bilingual_caps, bilingual_srt_path)
                burn_srt_path = bilingual_srt_path
            else:
                burn_srt_path = ko_srt_path  # 기본값: 한국어 자막만 단독 합성

            logger.info(f"영상 자막 합성 대상: {burn_srt_path.name}")

            # Step D: FFmpeg 자막 하드코딩 렌더링
            chunk_duration = end_sec - start_sec

            bgm_marker_path = burned_video_path.with_suffix(".mp4.bgm_meta")
            bgm_current_meta = f"{str(resolved_bgm)}:{bgm_start_sec}:{bgm_end_sec}:{bgm_volume}:{bgm_fade}" if resolved_bgm else "none"
            prev_bgm_meta = bgm_marker_path.read_text(encoding="utf-8").strip() if bgm_marker_path.exists() else ""
            bgm_changed = (bgm_current_meta != prev_bgm_meta)

            need_burn = (
                not burned_video_path.exists()
                or burned_video_path.stat().st_size < 1024
                or (burn_srt_path and burn_srt_path.exists() and burn_srt_path.stat().st_mtime > burned_video_path.stat().st_mtime)
                or (resolved_bgm and resolved_bgm.exists() and resolved_bgm.stat().st_mtime > burned_video_path.stat().st_mtime)
                or bgm_changed
                or force_reburn
            )
            if need_burn:
                burn_success = burn_subtitles_ffmpeg(
                    input_video=raw_video_path,
                    srt_path=burn_srt_path,
                    output_video=burned_video_path,
                    ffmpeg_exe=ffmpeg_exe,
                    bgm_path=resolved_bgm,
                    bgm_start_sec=bgm_start_sec,
                    bgm_end_sec=bgm_end_sec,
                    bgm_volume=bgm_volume,
                    bgm_fade_sec=bgm_fade,
                    chunk_duration=chunk_duration
                )
                if not burn_success:
                    logger.error(f"파트 {idx} 자막 합성 실패")
                    summary_results["failed_parts"].append({"part": idx, "tag": part_tag, "reason": "burn_failed"})
                    continue
                else:
                    try:
                        bgm_marker_path.write_text(bgm_current_meta, encoding="utf-8")
                    except Exception:
                        pass
            else:
                logger.info(f"기존 합성 영상 재사용: {burned_video_path.name}")

            # 미가공 원본 삭제 옵션 처리
            if not keep_raw_chunks and raw_video_path.exists():
                raw_video_path.unlink()
                logger.info(f"디스크 정리: {raw_video_path.name} 삭제 완료")

            summary_results["processed_parts"].append({
                "part": idx,
                "tag": part_tag,
                "start": start_sec,
                "end": end_sec,
                "en_srt": str(en_srt_path) if en_srt_path.exists() else None,
                "ko_srt": str(ko_srt_path) if ko_srt_path.exists() else None,
                "burned_video": str(burned_video_path)
            })

        except Exception as ex:
            logger.exception(f"파트 {idx} 처리 중 예외 발생: {ex}")
            summary_results["failed_parts"].append({"part": idx, "tag": part_tag, "reason": str(ex)})

    logger.info("\n=============================================================")
    logger.info(f"파이프라인 작업 완료! 성공 파트: {len(summary_results['processed_parts'])} / 전체 {total_count}")
    logger.info(f"결과 저장 기본 폴더: {video_base_dir}")
    logger.info(f" - 학습용 자막: {srt_dir}")
    logger.info(f" - 최종 합성 영상: {burned_dir}")
    logger.info("=============================================================")
    return summary_results


# =====================================================================
# CLI 엔트리포인트
# =====================================================================
def main():
    parser = argparse.ArgumentParser(
        description="YouTube 영상 구간 분할 / 쇼츠 슬라이싱 및 자막 하드코딩 자동화 파이프라인"
    )
    parser.add_argument(
        "--url", "-u",
        type=str,
        required=True,
        help="대상 유튜브 영상 URL (예: https://www.youtube.com/watch?v=...)"
    )

    # 1. 구간 분할 설정
    parser.add_argument(
        "--chunk-min", "-c",
        type=float,
        default=10.0,
        help="분할할 구간 길이 (분 단위, 예: 5, 10, 15, 기본값: 10)"
    )
    parser.add_argument(
        "--chunk-sec",
        type=float,
        default=None,
        help="분할할 구간 길이 (초 단위, 예: 300, 600. 설정 시 --chunk-min보다 우선)"
    )

    # 2. 쇼츠 및 특정 시간대 부분 슬라이싱
    parser.add_argument(
        "--section", "-s",
        type=str,
        default=None,
        help="쇼츠/부분 추출할 시간 범위 직접 지정 (예: '01:30-02:15' 또는 '90-135')"
    )
    parser.add_argument(
        "--start",
        type=str,
        default=None,
        help="부분 추출 시작 시간 (예: '01:30', '00:01:30', '90')"
    )
    parser.add_argument(
        "--end",
        type=str,
        default=None,
        help="부분 추출 종료 시간 (예: '02:15', '00:02:15', '135')"
    )

    # 3. 디렉토리 및 품질 옵션
    parser.add_argument(
        "--output-dir", "-o",
        type=str,
        default="./output",
        help="결과 파일들이 저장될 루트 디렉토리 (기본값: ./output, 하위에 영상제목 폴더 자동 생성)"
    )
    parser.add_argument(
        "--languages", "-l",
        type=str,
        default="en,ko",
        help="유튜브 자막 추출 대상 언어 코드 쉼표 구분 (기본값: en,ko - 두 언어 모두 추출)"
    )
    parser.add_argument(
        "--burn-lang",
        type=str,
        default="ko",
        choices=["ko", "en", "bilingual"],
        help="영상에 합성할 자막 종류 (ko: 한국어 자막만 합성, en: 영어만, bilingual: 영한 이중자막, 기본값: ko)"
    )
    parser.add_argument(
        "--model-size", "-m",
        type=str,
        default="base",
        choices=["tiny", "base", "small", "medium", "large-v3"],
        help="자막 부재 시 사용할 faster-whisper 모델 크기 (기본값: base)"
    )
    parser.add_argument(
        "--no-keep-raw",
        action="store_true",
        help="합성 완료 후 01_raw_chunks 원본 영상 파일 자동 삭제"
    )
    parser.add_argument(
        "--max-parts", "-p",
        type=int,
        default=None,
        help="최대 처리할 파트 수 (테스트 또는 일부 구간만 처리 시 사용, 기본값: 전체)"
    )
    parser.add_argument(
        "--max-height",
        type=int,
        default=1080,
        help="다운로드할 최대 비디오 세로 해상도 (기본값: 1080, 예: 720, 1080)"
    )

    parser.add_argument(
        "--transcript-delay",
        type=int,
        default=60,
        help="각 언어 자막(스크립트) 요청 사이의 대기 시간(초) - 유튜브 IP 차단 방지 (기본값: 60초)"
    )

    parser.add_argument(
        "--reburn",
        action="store_true",
        help="자막을 수정한 후 영상을 다시 합성할 때 강제 재합성 (자막 파일이 수정되었으면 옵션 없이도 자동 감지됨)"
    )

    # 4. 배경음악(BGM) 설정
    parser.add_argument(
        "--bgm",
        type=str,
        default=None,
        help="영상에 합성할 배경음악(BGM) 오디오 파일 경로 (예: Coldplay-Paradise.mp3)"
    )
    parser.add_argument(
        "--bgm-start",
        type=str,
        default=None,
        help="BGM 오디오 파일의 시작 시간 (예: '00:33', '33', '01:15', 기본값: 0초)"
    )
    parser.add_argument(
        "--bgm-end",
        type=str,
        default=None,
        help="BGM 오디오 파일의 종료 시간 (예: '01:20', '80', 기본값: 영상 길이에 맞춤)"
    )
    parser.add_argument(
        "--bgm-volume",
        type=float,
        default=0.2,
        help="BGM 볼륨 크기 (0.0~1.0, 기본값: 0.2 - 20%% 수준)"
    )
    parser.add_argument(
        "--bgm-fade",
        type=float,
        default=1.5,
        help="BGM 시작 및 종료 페이드 인/아웃 시간(초) (기본값: 1.5초)"
    )

    args = parser.parse_args()
    lang_list = tuple(code.strip() for code in args.languages.split(",") if code.strip())

    # 쇼츠 / 부분 슬라이싱 시간대 파싱
    section_range = None
    if args.section:
        if "-" in args.section:
            s_str, e_str = args.section.split("-", 1)
            section_range = (parse_time_str(s_str), parse_time_str(e_str))
        else:
            logger.error("--section 옵션은 '시작-종료' 형식이어야 합니다 (예: 01:30-02:15)")
            sys.exit(1)
    elif args.start or args.end:
        s_sec = parse_time_str(args.start) if args.start else 0.0
        e_sec = parse_time_str(args.end) if args.end else (s_sec + 60.0)
        section_range = (s_sec, e_sec)

    process_video_pipeline(
        url=args.url,
        output_dir=args.output_dir,
        chunk_minutes=args.chunk_min,
        chunk_sec=args.chunk_sec,
        section_range=section_range,
        languages=lang_list,
        burn_lang=args.burn_lang,
        whisper_model_size=args.model_size,
        keep_raw_chunks=not args.no_keep_raw,
        max_parts=args.max_parts,
        max_height=args.max_height,
        force_reburn=args.reburn,
        transcript_delay=args.transcript_delay,
        bgm_path=args.bgm,
        bgm_start=args.bgm_start,
        bgm_end=args.bgm_end,
        bgm_volume=args.bgm_volume,
        bgm_fade=args.bgm_fade
    )


if __name__ == "__main__":
    main()
