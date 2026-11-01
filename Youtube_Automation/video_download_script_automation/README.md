# YouTube 대용량 영상 구간 분할 & 자막 하드코딩 파이프라인

1시간~4시간 이상의 긴 유튜브 팟캐스트 및 인터뷰 영상을 효율적으로 처리하여 **웹사이트 리스닝 학습용 자막 데이터(.srt)**와 **유튜브 업로드용 하드코딩 영상(.mp4)**을 100% 로컬(비용 0원)로 자동 생성하는 파이썬 파이프라인입니다.

---

## 🚀 핵심 특징

1. **대용량 전체 다운로드 불필요 (10분 구간 스트리밍 다운로드)**:
   - `yt-dlp`의 `--download-sections`를 활용하여 전체 비디오를 받지 않고 지정된 10분 구간만 스트림 단위로 가볍게 다운로드합니다.
   - 불필요한 4K/8K 다운로드를 방지하도록 기본 해상도 1080p 제한 및 FFmpeg ultrafast 프리셋을 적용해 대기 시간을 최소화했습니다.

2. **다중 언어 동시 추출 & 한국어 자막 자동 번역/하드코딩**:
   - **한국어(ko)와 영어(en) 2종류 필수 생성**: 유튜브 자막 또는 로컬 AI 음성인식을 통해 두 언어의 자막 파일(`_en.srt`, `_ko.srt`)을 무조건 완비하여 저장합니다.
   - **영어 자막만 존재 시 한국어 자동 번역**: 유튜브에 영어 자막만 있거나 Whisper 음성인식으로 영어만 추출된 경우, 고속 무료 자동 번역을 통해 타임스탬프를 완벽히 동기화한 `_ko.srt`를 즉시 생성합니다.
   - **영상에는 한국어 자막만 하드코딩**: 최종 영상에는 무조건 한국어 자막(`_ko.srt`)만 하단에 단독으로 영구 합성됩니다.
   - **로컬 AI 음성인식 폴백**: 유튜브 자막 조회가 차단되었거나 없는 영상인 경우 로컬 `faster-whisper` (`compute_type="int8"`, CPU/GPU 자동 감지)를 가동하여 자막을 생성하고 상호 번역을 통해 두 언어를 완비합니다.

3. **타임스탬프 상대 시간 보정**:
   - 10분 구간별 시작점(예: 600초, 1200초)을 기준으로 모든 타임스탬프를 0초 기준으로 마이너스 보정합니다.
   - 각 구간 영상의 시작에 맞춰 완벽히 동기화된 표준 `.srt` 자막 파일이 생성됩니다.

4. **FFmpeg 자막 하드코딩 (Burn-in)**:
   - 생성된 `.srt` 자막을 영상에 가독성 높은 스타일(흰색 본문 + 검은색 아웃라인 + 하단 정렬)로 영구 합성합니다.
   - Windows 특수문자 및 콜론 경로를 완벽히 이스케이프하여 오류 없이 렌더링됩니다.

5. **안정적인 배치 처리 및 에러 방어**:
   - 한 구간에서 일시적 네트워크 오류나 실패가 발생해도 전체 배치가 중단되지 않고 다음 구간으로 진행됩니다.
   - 작업이 중단되더라도 기존에 처리된 파일은 자동으로 건너뛰고 이어서 작업합니다.

---

## 📦 환경 설정 및 패키지 설치

### 1. 파이썬 필수 패키지 설치
```bash
pip install yt-dlp youtube-transcript-api faster-whisper torch numpy
```

### 2. FFmpeg 설치 (시스템에 미설치된 경우)
Windows PowerShell에서 Winget으로 간편하게 설치할 수 있습니다:
```powershell
winget install yt-dlp.FFmpeg --accept-source-agreements --accept-package-agreements
```
> ※ 본 파이프라인 스크립트(`pipeline.py`)는 WinGet 설치 경로(`%LOCALAPPDATA%\Microsoft\WinGet\Packages\...`)를 자동으로 감지하므로 터미널 재시작 없이도 즉시 작동합니다.

---

## 💻 실행 방법

### 기본 실행 (10분 단위 분할 처리)
```bash
python pipeline.py --url "https://www.youtube.com/watch?v=VIDEO_ID"
```

### 주요 옵션 상세
| 옵션 | 단축키 | 기본값 | 설명 |
|------|--------|--------|------|
| `--url` | `-u` | (필수) | 대상 유튜브 영상 URL |
| `--chunk-min` | `-c` | `10.0` | 분할 구간 길이 (분 단위, 예: 5, 10, 15) |
| `--chunk-sec` | | `None` | 분할 구간 길이 (초 단위, 예: 300, 600. 지정 시 --chunk-min보다 우선) |
| `--section` | `-s` | `None` | **쇼츠/부분 추출**: 시간 범위 직접 지정 (예: `'01:30-02:15'`, `'90-135'`) |
| `--start` | | `None` | **쇼츠/부분 추출**: 시작 시간 (예: `'01:30'`, `'00:01:30'`, `'90'`) |
| `--end` | | `None` | **쇼츠/부분 추출**: 종료 시간 (예: `'02:15'`, `'00:02:15'`, `'135'`) |
| `--output-dir` | `-o` | `./output` | 결과물이 저장될 기본 루트 디렉토리 (하위에 영상 제목 폴더 자동 생성) |
| `--languages` | `-l` | `en,ko` | 유튜브 자막 조회 시 추출할 언어 코드 (영어와 한국어 동시 추출) |
| `--burn-lang` | | `ko` | 영상에 합성할 자막 종류 (`ko`: 한국어 자막만 합성(기본값), `en`: 영어만, `bilingual`: 영한 이중자막) |
| `--model-size` | `-m` | `base` | Whisper 폴백 모델 크기 (`tiny`, `base`, `small`, `medium`, `large-v3`) |
| `--max-height` | | `1080` | 다운로드할 최대 비디오 해상도 세로 크기 (1080, 720 등) |
| `--transcript-delay` | | `60` | 각 언어 자막(스크립트) 요청 사이 대기 시간(초) - 유튜브 IP 차단 방지 (기본값: 60초) |
| `--max-parts` | `-p` | `None` (전체) | 최대 처리할 파트 수 (앞부분 일부만 테스트할 때 유용) |
| `--reburn` | | `False` | 자막 파일 수정 후 영상 강제 재합성 (수정 시간 변경 시 옵션 없이도 자동 감지) |
| `--no-keep-raw` | | `False` | 자막 하드코딩 완료 후 01_raw_chunks 원본 영상 자동 삭제 |
| `--bgm` | | `None` | **배경음악 합성**: 추가할 오디오 파일 경로 (예: `'Coldplay-Paradise.mp3'`) |
| `--bgm-start` | | `0초` | **배경음악 합성**: BGM 시작 구간 (예: `'00:33'`, `'33'`, `'01:15'`) |
| `--bgm-end` | | `None` (자동) | **배경음악 합성**: BGM 종료 구간 (미지정 시 영상 길이에 맞춰 자동 종료) |
| `--bgm-volume` | | `0.2` | **배경음악 합성**: BGM 볼륨 크기 (0.0~1.0, 기본값: `0.2`로 20% 수준) |
| `--bgm-fade` | | `1.5` | **배경음악 합성**: BGM 시작/종료 페이드 인/아웃 시간(초) (기본값: `1.5`초) |

### 실행 예시

**1. 쇼츠(Shorts)용 특정 하이라이트 구간 직접 슬라이싱 추출 (한국어 자막 자동 합성)**
```bash
# 1분 30초 ~ 2분 15초 (45초 분량 쇼츠 클립 - 영상에 한국어 자막 자동 합성)
python pipeline.py -u "https://www.youtube.com/watch?v=VIDEO_ID" --section "01:30-02:15"

# 또는 --start와 --end 사용
python pipeline.py -u "https://www.youtube.com/watch?v=VIDEO_ID" --start "01:30" --end "02:15"
```

**2. 쇼츠 영상에 원하는 배경음악(BGM) 시간대 선택 및 볼륨/페이드 믹싱**
- 원하는 BGM 오디오 파일의 특정 하이라이트 구간(예: 33초부터)을 지정하여 쇼츠 영상의 원래 목소리와 자연스럽게 합성합니다.
```bash
# 21분 00초 ~ 21분 09초 쇼츠에 Coldplay-Paradise.mp3의 33초부터 BGM을 볼륨 40%로 삽입
python pipeline.py -u "https://www.youtube.com/watch?v=y_woFP79F0Q&t=373s" --section "21:00-21:09" --bgm "Coldplay-Paradise.mp3" --bgm-start "00:33" --bgm-volume 0.4
```

**3. 자막 오타 직접 수정 후 영상 재합성 (Re-burning)**
- `02_subtitles_srt` 폴더의 `.srt` 자막 파일에서 오타를 직접 수정하고 저장(`Ctrl + S`)한 뒤, **동일한 명령어를 다시 실행**하기만 하면 됩니다.
- 스크립트가 **자막 파일의 수정 시간을 자동으로 감지**하여, 유튜브 재다운로드 없이 기존 원본 영상(`01_raw_chunks`)에 수정된 자막만 즉시 다시 입혀줍니다.
```bash
# 자막 파일 수정 후 재실행 (자동 감지)
python pipeline.py -u "https://www.youtube.com/watch?v=VIDEO_ID" --section "01:30-02:15"

# 또는 명시적으로 강제 재합성하고 싶을 때
python pipeline.py -u "https://www.youtube.com/watch?v=VIDEO_ID" --section "01:30-02:15" --reburn
```

**4. 영어 자막을 영상에 합성하고 싶을 때 (`--burn-lang en`)**
```bash
python pipeline.py -u "https://www.youtube.com/watch?v=VIDEO_ID" --section "01:30-02:15" --burn-lang en
```

**5. 5분 단위로 자유롭게 분할하여 앞부분 2개 파트(10분)만 빠른 테스트 실행**
```bash
python pipeline.py -u "https://www.youtube.com/watch?v=VIDEO_ID" --chunk-min 5 -p 2
```

**6. 720p 해상도로 빠르게 처리하고 임시 원본 영상 자동 정리**
```bash
python pipeline.py -u "https://www.youtube.com/watch?v=VIDEO_ID" --max-height 720 --no-keep-raw
```

**7. 초 단위(300초 = 5분) 지정 및 Whisper Small 고품질 폴백**
```bash
python pipeline.py -u "https://www.youtube.com/watch?v=VIDEO_ID" --chunk-sec 300 -m small
```

---

## 📂 출력 디렉토리 구조

스크립트 실행 시 지정된 `output` 디렉토리 하위에 **다운로드한 영상 제목 폴더**가 자동 생성되어 용도별로 깔끔하게 저장됩니다:

```
output/
└── [Video_Title]/                  # 다운로드한 영상 제목으로 생성되는 전용 폴더
    ├── 01_raw_chunks/              # yt-dlp로 다운로드된 순수 영상 (MP4)
    │   ├── [Title]_part_001_raw.mp4
    │   └── [Title]_shorts_000130_000215_raw.mp4
    │
    ├── 02_subtitles_srt/           # 자막 파일 2개로 분리 저장 (웹사이트 리스닝 학습 및 번역 대조용)
    │   ├── [Title]_shorts_000130_000215_en.srt         # 영어 단독 자막 (0초 기준 상대 타임스탬프)
    │   └── [Title]_shorts_000130_000215_ko.srt         # 한국어 단독 자막 (0초 기준 상대 타임스탬프)
    │
    └── 03_burned_videos/           # 유튜브/쇼츠 업로드용 자막 하드코딩 영상 (MP4)
        └── [Title]_shorts_000130_000215_burned.mp4    # 한국어 자막 하드코딩 영상
```

---

## 🛠️ 모듈별 아키텍처 요약

- `get_ffmpeg_paths()`: 시스템 PATH 및 WinGet 패키지 경로를 교차 점검하여 무중단 환경 구성.
- `get_video_info(url)`: 영상 메타데이터(제목, 총 길이, ID)를 사전 획득하여 청크 분할 계획 수립.
- `fetch_youtube_captions(video_id, languages)`: `youtube-transcript-api`를 통한 실시간 공식/자동 자막 획득.
- `download_video_section(...)`: `--download-sections` 및 `--force-keyframes-at-cuts`를 활용한 프레임 단위 무손실 분할 다운로드.
- `transcribe_section_whisper(...)`: FFmpeg를 이용한 16kHz float32 고속 오디오 버퍼 스트리밍 및 `faster-whisper` VAD 기반 음성 인식.
- `filter_and_offset_captions(...)`: 10분 구간의 오프셋(`start_sec`)을 차감하여 0초 기준 상대 자막 인덱싱.
- `write_srt_file(...)`: 밀리초 단위 표준 SRT 텍스트 생성.
- `burn_subtitles_ffmpeg(...)`: FFmpeg `subtitles` 필터를 통한 최적 H.264/AAC 영상 렌더링.
