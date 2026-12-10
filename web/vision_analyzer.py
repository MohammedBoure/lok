#!/usr/bin/env python3
"""
Multimodal Vision Analyzer for Real Estate Video (web/vision_analyzer.py)
Infers engaging Arabic voiceover script, emotional atmosphere/mood, and background music
from extracted video keyframes using Gemini Multimodal Vision API.

Author: MouhammedBoure
Role: Backend Architecture & Processing Bridge (agy11)
Branch: backend/agy11-auto-vision-script-and-app-runner
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import requests

from config.production_principles_manager import (
    build_vision_prompt_principles,
    load_principles,
)
from web.pipeline_bridge import (
    extract_algerian_phone,
    is_meta_prompt,
    extract_directives,
    sanitize_script_against_meta_prompts,
    extract_property_features,
    strip_tts_vocal_tags,
)

logger = logging.getLogger("vision_analyzer")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s")

# Active high-performance Gemini Multimodal Vision models in preference order
ACTIVE_VISION_MODELS = [
    "gemini-3.6-flash",
    "gemini-3-flash-preview",
    "gemini-3.8-flash",
    "gemini-3.1-pro-preview",
]

# Ensure environment configuration (.env)
REPO_ROOT = Path(__file__).resolve().parent.parent


def _discover_vision_api_keys() -> List[str]:
    """Return deduplicated individual Gemini API keys from GEMINI_API_KEY / GEMINI_API_KEYS."""
    keys: List[str] = []
    for var in ("GEMINI_API_KEYS", "GEMINI_API_KEY"):
        raw = os.getenv(var) or ""
        for item in raw.split(","):
            val = item.strip().strip("\"'")
            if val and val not in keys:
                keys.append(val)
    idx = 1
    while True:
        val = (os.getenv(f"GEMINI_API_KEY_{idx}") or "").strip().strip("\"'")
        if not val:
            break
        if val not in keys:
            keys.append(val)
        idx += 1
    return keys

def _ensure_env_loaded() -> None:
    """Load GEMINI_API_KEY from .env if not currently present in os.environ."""
    if os.getenv("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEYS"):
        return
    candidates = [
        REPO_ROOT / ".env",
        REPO_ROOT / "tts" / ".env",
        Path.cwd() / ".env",
    ]
    for env_path in candidates:
        if env_path.is_file():
            try:
                with open(env_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            k, v = k.strip(), v.strip().strip("\"'")
                            if k not in os.environ:
                                os.environ[k] = v
            except OSError:
                pass

_ensure_env_loaded()


# ---------------------------------------------------------------------------
# Keyframe Records, Shot Timeline & Subtitles Pipeline
# ---------------------------------------------------------------------------

def extract_keyframe_records(
    keyframe_paths: List[Union[str, Path, Dict[str, Any]]],
    keyframes_metadata: Optional[List[Dict[str, Any]]] = None,
    video_duration: float = 10.0,
) -> List[Dict[str, Any]]:
    """
    Normalize keyframe inputs into structured records with precise timestamp_sec.
    Extracts timestamps from metadata dicts, embedded timestamp fields, or filenames.
    """
    records: List[Dict[str, Any]] = []
    for idx, item in enumerate(keyframe_paths):
        if isinstance(item, dict):
            p_val = item.get("file_path") or item.get("path") or item.get("absolute_file_path", "")
            p = Path(p_val).resolve()
            raw_t = item.get("timestamp_sec") if item.get("timestamp_sec") is not None else item.get("timestamp", 0.0)
            try:
                t = float(raw_t)
            except (ValueError, TypeError):
                t = 0.0
            records.append({
                "path": p,
                "timestamp_sec": round(max(0.0, t), 2),
                "frame_index": item.get("frame_index", idx),
            })
        else:
            p = Path(item).resolve()
            t = 0.0
            if keyframes_metadata and idx < len(keyframes_metadata):
                meta = keyframes_metadata[idx]
                raw_t = meta.get("timestamp_sec") if meta.get("timestamp_sec") is not None else meta.get("timestamp", 0.0)
                try:
                    t = float(raw_t)
                except (ValueError, TypeError):
                    t = 0.0
            else:
                m = re.search(r"_(\d+(?:\.\d+)?)s\.(?:jpg|png|jpeg)", p.name, re.IGNORECASE)
                if m:
                    t = float(m.group(1))
                elif len(keyframe_paths) > 1:
                    t = round((idx / max(1, len(keyframe_paths) - 1)) * video_duration, 2)
            records.append({
                "path": p,
                "timestamp_sec": round(max(0.0, t), 2),
                "frame_index": idx,
            })

    # Sort strictly by timestamp
    valid_records = [r for r in records if r["path"].is_file() and r["path"].stat().st_size > 0]
    valid_records.sort(key=lambda r: r["timestamp_sec"])
    return valid_records


def build_shot_timeline(
    keyframe_records: List[Dict[str, Any]],
    video_duration: float = 10.0,
    scene_cuts: Optional[List[float]] = None,
) -> List[Dict[str, Any]]:
    """
    Construct an explicit shot-by-shot timeline interval grounded to real scene cuts
    when available (or keyframe timestamps otherwise).
    """
    dur = max(0.5, float(video_duration or 0.0))
    if scene_cuts and len(scene_cuts) >= 2:
        pts = [0.0] + sorted(c for c in set(float(x) for x in scene_cuts) if 0.6 < c < dur - 0.6) + [dur]
        # Merge micro-spans < 1.2s
        merged: List[float] = [pts[0]]
        for p in pts[1:]:
            if p - merged[-1] >= 1.2 or p == dur:
                merged.append(round(p, 2))
        if len(merged) >= 3:
            cut_timeline: List[Dict[str, Any]] = []
            for idx in range(len(merged) - 1):
                st = merged[idx]
                en = merged[idx + 1]
                mid = (st + en) * 0.5
                nearest_kf = min(keyframe_records, key=lambda r: abs(r["timestamp_sec"] - mid)) if keyframe_records else None
                cut_timeline.append({
                    "scene_index": idx + 1,
                    "start_sec": st,
                    "end_sec": en,
                    "duration": round(en - st, 2),
                    "keyframe_timestamp": nearest_kf["timestamp_sec"] if nearest_kf else round(mid, 2),
                    "keyframe_path": str(nearest_kf["path"]) if nearest_kf else "",
                    "title": f"Scene {idx + 1} [{st:.1f}s - {en:.1f}s]",
                })
            return cut_timeline

    if not keyframe_records:
        return []

    timeline: List[Dict[str, Any]] = []
    n = len(keyframe_records)
    for i in range(n):
        curr_t = keyframe_records[i]["timestamp_sec"]
        start_sec = max(0.0, round(curr_t, 2))
        if i + 1 < n:
            next_t = keyframe_records[i + 1]["timestamp_sec"]
            end_sec = round(max(start_sec + 0.5, next_t), 2)
        else:
            end_sec = round(max(start_sec + 0.5, dur), 2)

        timeline.append({
            "scene_index": i + 1,
            "start_sec": start_sec,
            "end_sec": end_sec,
            "duration": round(end_sec - start_sec, 2),
            "keyframe_timestamp": curr_t,
            "keyframe_path": str(keyframe_records[i]["path"]),
            "title": f"Scene {i + 1} [{start_sec:.1f}s - {end_sec:.1f}s]",
        })
    return timeline


_GENERIC_SCENE_TITLE_RE = re.compile(
    r"^(?:Scene\s+\d+|لقطة\s+مختارة|لقطة\s+عالية\s+الوضوح|اللقطة\s+\d+|لقطة\s+\d+|المشهد\s+\d+)",
    re.IGNORECASE,
)


def _is_generic_scene_title(title: Optional[str]) -> bool:
    txt = str(title or "").strip()
    if not txt:
        return True
    return bool(_GENERIC_SCENE_TITLE_RE.match(txt))


def _clean_ai_scene_title(raw_title: Optional[str]) -> str:
    txt = re.sub(r"\s*\[[^\]]*\d+\.\d+s\s*-\s*\d+\.\d+s[^\]]*\]\s*$", "", str(raw_title or "").strip())
    return txt.strip(" -:")


def enrich_shot_timeline_with_ai_scenes(
    base_timeline: List[Dict[str, Any]],
    *,
    scene_scripts: Optional[List[Dict[str, Any]]] = None,
    recommended_cuts: Optional[List[Dict[str, Any]]] = None,
    keyframe_records: Optional[List[Dict[str, Any]]] = None,
    video_duration: float = 0.0,
) -> List[Dict[str, Any]]:
    """
    Replace generic 'Scene N [0.0s - 4.0s]' intervals with AI-detected semantic room/scene cuts
    and concise Arabic room names whenever Gemini Vision supplies scene_scripts or titled cuts.
    Leaves bare-keyframe timelines intact when no AI scene segmentation is available.
    """
    source_items: List[Dict[str, Any]] = []
    if scene_scripts and any(
        not _is_generic_scene_title(_clean_ai_scene_title(s.get("title") or s.get("room_or_subject")))
        for s in scene_scripts
        if isinstance(s, dict)
    ):
        source_items = [s for s in scene_scripts if isinstance(s, dict)]
    elif recommended_cuts and any(
        not _is_generic_scene_title(_clean_ai_scene_title(c.get("title")))
        for c in recommended_cuts
        if isinstance(c, dict)
    ):
        source_items = [c for c in recommended_cuts if isinstance(c, dict)]

    if not source_items:
        return base_timeline

    kf_list = list(keyframe_records or [])
    enriched: List[Dict[str, Any]] = []
    for idx, item in enumerate(source_items):
        try:
            st = round(max(0.0, float(item.get("start_sec", 0.0))), 2)
            en = round(max(st + 0.5, float(item.get("end_sec", st + 3.0))), 2)
        except (TypeError, ValueError):
            continue
        if video_duration and video_duration > 0.5:
            en = min(round(float(video_duration), 2), en)
            if en - st < 0.4:
                continue

        clean_name = _clean_ai_scene_title(item.get("title") or item.get("room_or_subject") or item.get("reason"))
        if _is_generic_scene_title(clean_name):
            clean_name = f"المشهد {len(enriched) + 1}"

        mid = (st + en) * 0.5
        nearest_kf = min(kf_list, key=lambda r: abs(float(r.get("timestamp_sec", 0.0)) - mid)) if kf_list else None
        text_line = sanitize_script_against_meta_prompts(
            str(item.get("text") or item.get("narration_line") or item.get("reason") or "").strip()
        )
        entry: Dict[str, Any] = {
            "scene_index": len(enriched) + 1,
            "start_sec": st,
            "end_sec": en,
            "duration": round(en - st, 2),
            "keyframe_timestamp": nearest_kf["timestamp_sec"] if nearest_kf else round(mid, 2),
            "keyframe_path": str(nearest_kf["path"]) if nearest_kf else "",
            "title": clean_name,
            "room_or_subject": clean_name,
        }
        if text_line:
            entry["description"] = text_line
            entry["narration_line"] = text_line
        enriched.append(entry)

    return enriched or base_timeline


def generate_synchronized_subtitles(
    script: str,
    narration_duration: float,
    visual_lead_in: float = 1.2,
    min_segment_duration: float = 1.2,
    max_words_per_segment: int = 7,
    shot_timeline: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """
    Generate timestamp-synchronized subtitle segments (start_sec, end_sec, text)
    matching the natural spoken phrasing of the narration script across the audio duration,
    with character-weighted phonetic duration and optional shot_timeline scene anchoring.
    """
    raw_script = strip_tts_vocal_tags(str(script or "")).strip()
    if not raw_script:
        return []

    # Split script into natural phrasing clauses by punctuation
    raw_clauses = re.split(r"[.،!؟\n;:]+", raw_script)
    clauses = [c.strip() for c in raw_clauses if c.strip()]
    if not clauses:
        clauses = [raw_script]

    # Break long clauses into manageable reading chunks (4 to 7 words)
    segments_text: List[str] = []
    for clause in clauses:
        words = clause.split()
        if len(words) <= max_words_per_segment:
            segments_text.append(clause)
        else:
            for chunk_idx in range(0, len(words), max_words_per_segment):
                chunk = " ".join(words[chunk_idx : chunk_idx + max_words_per_segment])
                if chunk:
                    segments_text.append(chunk)

    if not segments_text:
        segments_text = [raw_script]

    effective_speech_dur = max(2.0, float(narration_duration))
    lead_in_f = round(max(0.0, float(visual_lead_in)), 2)

    # Phonetic weight: combine character length and word count for accurate Arabic speech timing
    weights: List[float] = []
    for seg in segments_text:
        w_cnt = max(1, len(seg.split()))
        c_cnt = max(2, len(re.sub(r"\s+", "", seg)))
        weights.append(w_cnt * 1.4 + c_cnt * 0.25)

    total_weight = sum(weights) or 1.0
    n_segs = len(segments_text)
    inter_gap = 0.04
    total_gaps = max(0.0, (n_segs - 1) * inter_gap)
    allocatable_dur = max(1.0, effective_speech_dur - total_gaps)

    subtitles: List[Dict[str, Any]] = []
    curr_t = lead_in_f

    for idx, seg in enumerate(segments_text):
        seg_ratio = weights[idx] / total_weight
        seg_dur = max(0.6, round(seg_ratio * allocatable_dur, 2))

        start_t = round(curr_t, 2)
        end_t = round(start_t + seg_dur, 2)

        sub_entry: Dict[str, Any] = {
            "segment_index": idx + 1,
            "start_sec": start_t,
            "end_sec": end_t,
            "text": seg,
        }

        # Associate with corresponding visual scene if shot_timeline is available
        if shot_timeline and isinstance(shot_timeline, list):
            mid_t = (start_t + end_t) / 2.0
            matched_scene = None
            for sc in shot_timeline:
                sc_st = float(sc.get("start_sec", 0.0))
                sc_et = float(sc.get("end_sec", 0.0))
                if sc_st <= mid_t <= sc_et:
                    matched_scene = sc.get("scene_index")
                    break
            if matched_scene is None and shot_timeline:
                # Bind to nearest scene in timeline
                nearest = min(
                    shot_timeline,
                    key=lambda sc: min(
                        abs(mid_t - float(sc.get("start_sec", 0.0))),
                        abs(mid_t - float(sc.get("end_sec", 0.0))),
                    ),
                )
                matched_scene = nearest.get("scene_index")
            if matched_scene is not None:
                sub_entry["scene_index"] = matched_scene

        subtitles.append(sub_entry)
        curr_t = round(end_t + inter_gap, 2)

    # Normalize segment boundaries so they span the exact narration duration cleanly
    target_end = round(lead_in_f + effective_speech_dur, 2)
    if subtitles:
        actual_span = subtitles[-1]["end_sec"] - lead_in_f
        if actual_span > 0.1 and abs(subtitles[-1]["end_sec"] - target_end) > 0.01:
            scale = effective_speech_dur / actual_span
            for sub in subtitles:
                sub["start_sec"] = round(lead_in_f + (sub["start_sec"] - lead_in_f) * scale, 2)
                sub["end_sec"] = round(max(sub["start_sec"] + 0.35, lead_in_f + (sub["end_sec"] - lead_in_f) * scale), 2)
            # Ensure monotonic non-overlapping continuity
            for i in range(len(subtitles) - 1):
                if subtitles[i]["end_sec"] > subtitles[i + 1]["start_sec"]:
                    subtitles[i]["end_sec"] = subtitles[i + 1]["start_sec"]
            subtitles[-1]["end_sec"] = target_end

    return subtitles


# ---------------------------------------------------------------------------
# Smart Heuristic Fallback Profiles
# ---------------------------------------------------------------------------

FALLBACK_PROFILES = [
    {
        "script": "شقة فاخرة بتشطيبات عالية الجودة وإطلالة استثنائية في قلب العاصمة، موقع هادئ وقريب من كل المرافق الحيوية.",
        "emotional_tone": "فاخر وهادئ",
        "emotional_prompt": "Warm, luxurious, prestigious, and calm real estate narration",
        "recommended_music": "luxury_piano",
        "highlights": ["شقة فاخرة عالية التشطيب", "موقع استراتيجي هادئ"],
    },
    {
        "script": "فيلا عصرية بواجهة خلابة وتصميم معماري رفيع يلبي أعلى معايير الرفاهية والراحة لجميع أفراد عائلتك.",
        "emotional_tone": "دافئ وأنيق",
        "emotional_prompt": "Warm, elegant, inviting and serene acoustic cadence",
        "recommended_music": "ambient_meditation",
        "highlights": ["فيلا عصرية راقية", "تصميم معماري فاخر"],
    },
    {
        "script": "فرصة استثمارية واعدة في موقع تجاري حيوي واستراتيجي، واجهة ممتازة تضمن لعملك النجاح والازدهار.",
        "emotional_tone": "متحمس وحيوي",
        "emotional_prompt": "Energetic, bright, confident and dynamic commercial presentation",
        "recommended_music": "acoustic_guitar",
        "highlights": ["فرصة استثمارية واعدة", "موقع تجاري حيوي"],
    },
    {
        "script": "عقار متميز ومجهز بالكامل بأحدث التجهيزات العصرية، يجمع بين الأمان والراحة العائلية الفائقة.",
        "emotional_tone": "هادئ ومطمئن",
        "emotional_prompt": "Gentle, reassuring, cozy and friendly familial tone",
        "recommended_music": "acoustic_guitar",
        "highlights": ["تجهيزات عصرية متكاملة", "أمان وراحة عائلية"],
    },
]


MARKETING_ANGLES = [
    "Clean Architecture & Natural Light (تصميم مرتب وإضاءة طبيعية مريحة)",
    "Calm Everyday Comfort (الهدوء والراحة اليومية للعائلة)",
    "Practical Layout & Useful Spaces (توزيع عملي ومساحات مستغلة بذكاء)",
    "Bright Contemporary Living (بساطة عصرية وإطلالة مريحة)",
    "Honest Direct Walkthrough (جولة واضحة وعفوية كما تبدو في الواقع)",
]

HOOK_TEMPLATES = [
    "شوفو معايا هاد الـ{prop_type}{unit_str}، {view_str}، جولة خفيفة وبسيطة على كل غرفة في المكان.",
    "ندخلو مع بعض نشوفو هاد الـ{prop_type}{unit_str}، {view_str}، وتوزيع المساحات فيها واضح ومريح.",
    "اليوم رانا في {prop_type}{unit_str}، {view_str}، نوريلكم التفاصيل كما تبان قدامكم في الفيديو.",
]

SALON_TEMPLATES = [
    "أول ما ندخلو، هنا الصالون مساحته واسعة ومرتبة، والضوء الطبيعي داخل مليح مع تهوية مريحة للدار.",
    "هنا الصالون الرئيسي بمساحة عملية للجلسة العائلية واستقبال الضيوف، مع نوافذ تدخل الإضاءة الطبيعية نهار كامل.",
    "شوفو الصالون كيفاش مفتوح والتهوية والإنارة فيه طبيعية، الأرضية والجدران مخدومة ببساطة ونظافة تريح العين.",
]

ROOMS_TEMPLATES = [
    "كي نكملو للغرف، التوزيع هادئ ومناسب للعائلة، كل غرفة عندها تهوية طبيعية ومساحة كافية للراحة اليومية.",
    "هنا غرف النوم جاية معزولة شوية عن الصالون باش تمد خصوصية وهدوء، ومساحتها مرتبة للاستعمال اليومي.",
    "الغرف مساحتها عملية، الأبواب والنوافذ مخدومين بنظافة والضوء الطبيعي يوصل لكل ركن بسهولة كبيرة.",
]

KITCHEN_TEMPLATES = [
    "أما المطبخ، راه مجهز بمساحة حركة مريحة وخزائن عملية للطبخ وتخزين الحاجات اليومية بكل بساطة.",
    "هنا المطبخ مفتوح ومرتب بلمسة عصرية مع حوض وخزائن متناسقة، وكل تفصيل مخدوم بشكل نظيف وعملي.",
    "المطبخ والحمام مخدومين بنظافة، الترصيص والسيراميك نوعية مليحة وتصميم عملي يعيش مع العائلة مدة طويلة.",
]

LOCATION_TEMPLATES = [
    "الموقع هادئ ومخدوم مليح، قريب للمحلات، المدارس ووسائل النقل اللي تحتاجوها في تنقلاتكم اليومية.",
    "الحي منظم وهادئ وقريب للمرافق الأساسية، يخلي الخروج والقضيان سهل على كامل أفراد العائلة كل يوم.",
    "المكان يجمع بين الهدوء والبعد عن الضوضاء مع قرب سهل من الطرق الرئيسية وكامل الخدمات.",
]

CTA_TEMPLATES = [
    "إذا عجبكم العقار وحبيتو تشوفوه عن قرب، تواصلو معانا عبر الرقم الظاهر أسفل الشاشة للاستفسار.",
    "لأي سؤال على السعر أو الوثائق ولا حجز زيارة للمكان، اتصلو عبر الرقم الظاهر أسفل الشاشة.",
    "اللي مهتم بهذه الجولة وحاب معلومات أكثر، فريقنا راه في الاستماع عبر الرقم الظاهر أسفل الشاشة.",
]


GENERAL_HOOK_TEMPLATES = [
    "شوفو معايا {subject}، جولة خفيفة وبسيطة على أبرز التفاصيل الظاهرة.",
    "اليوم نوريلكم {subject} عن قرب وبكل عفوية ووضوح.",
    "مرحبا بيكم، نشوفو مع بعض تفاصيل {subject}.",
]

GENERAL_SHOWCASE_TEMPLATES = [
    "التفاصيل باينة قدامكم، خدمة نظيفة وجودة محترمة مناسبة للاستعمال اليومي.",
    "كل حاجة محطوطة في بلاصتها بشكل مرتب وعملي يسهل الاستخدام.",
    "النتيجة قدامكم واضحة وتناسب الاحتياج الفعلي بدون تعقيد.",
]

GENERAL_CTA_TEMPLATES = [
    "للاستفسار أو الطلب، تواصلو معانا عبر الرقم الظاهر أسفل الشاشة.",
    "إذا عجبتكم الفكرة وحبيتو تفاصيل أكثر، تواصلو عبر الرقم الظاهر أسفل الشاشة.",
    "للحجز ولا لأي سؤال، اتصلو بينا عبر الرقم الظاهر أسفل الشاشة.",
]


def _extract_clean_user_topic(
    speech_description: Optional[str],
    visual_description: Optional[str] = None,
) -> str:
    """
    Strip director/style instructions and meta-commands (Arabic, English, French: tone/dialect coaching,
    phone numbers, overlay commands, trimming commands, music commands) from user notes so raw parameters
    are NEVER pasted literally into fallback narration.
    """
    unique_parts: List[str] = []
    for p in (speech_description, visual_description):
        s = str(p or "").strip()
        if not s:
            continue
        if any(s.lower() == prev.lower() or s.lower() in prev.lower() for prev in unique_parts):
            continue
        unique_parts.append(s)
    raw = " ".join(unique_parts).strip()
    if not raw:
        return ""

    cleaned = raw
    # Strip phone numbers
    cleaned = re.sub(r"(?:\+213|00213|213|0)[567][\s.-]?\d{2}[\s.-]?\d{2}[\s.-]?\d{2}[\s.-]?\d{2}", "", cleaned)
    # Strip Arabic, English & French director/meta command clauses
    meta_patterns = [
        r"(?:مع\s+)?(?:إظهار|اظهار|وضع|كتابة|إضافة|اضافة)\s+(?:رقم\s+الهاتف|الرقم|نص|شريط)[^.،\n]*",
        r"أريد\s+أن\s+يظهر\s+نص[^.،\n]*",
        r"طول\s+ما\s+الفيديو\s+شغال",
        r"بخط\s+(?:كبير|عريض|بارز)(?:\s+و\s*واضح|\s+وواضح)?",
        r"(?:بدون|بلا|من غير|كتم|إزالة|ازالة|حذف)\s+(?:صوت\s+)?(?:الموسيقى|موسيقى|أغاني|اغاني)",
        r"(?:مع\s+)?(?:ترجمة\s+متزامنة|ترجمة\s+فورية|شريط\s+ترجمة|أضف\s+ترجمة|اضف\s+ترجمة)(?:\s+لكلام\s+المعلق)?",
        r"(?:قص|احذف|اقتطع|تجاوز)\s+(?:الفيديو\s+)?(?:من|أول|اول|آخر|اخر)[^.،\n]*",
        r"(?:اجعل|خليه)\s+مدة\s+الفيديو[^.،\n]*",
        r"(?:تكلم|احكي|تحدث|تكلّم|خلي الكلام|اجعل الكلام|أسلوب الكلام|نبرة)[^.،\n]*",
        r"(?:لا تبالغ|بدون مبالغة|بلا مبالغة|بهدوء|بكلمات بسيطة|ببساطة|لا تكرر|بدون تكرار)[^.،\n]*",
        r"أريد\s+(?:فيديو|تعليق\s+صوتي|تعليقاً|تعليقا)\s*(?:يتناسب\s+مع\s+الفيديو(?:\s+و\s*محتواه)?)?",
        r"بالدارجة(?:\s+الجزائرية)?",
        r"\b(?:can you|could you|please|don'?t|dont|do not|be more|speak|talk|tone|style|voice|simple words|over\s*react|duplicate|repeat|give me|options|at the bottom|no music|without music|blur faces)\b[^.،\n]*",
        r"\b(?:peux[- ]tu|parle|style|ton|sans musique|flouter|ne r[ée]p[èe]te pas|mots simples|exag[èe]re)\b[^.،\n]*",
    ]
    for pat in meta_patterns:
        cleaned = re.sub(pat, " ", cleaned, flags=re.IGNORECASE)

    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .،,:;-و")
    # Never inject raw English/French coaching sentences into an Arabic fallback voiceover
    arabic_chars = len(re.findall(r"[\u0600-\u06FF]", cleaned))
    latin_words = re.findall(r"[A-Za-z]{2,}", cleaned)
    if arabic_chars == 0 and len(latin_words) >= 2:
        return ""
    if len(latin_words) >= 4 and arabic_chars < len(cleaned) * 0.35:
        return ""
    return cleaned


def _is_real_estate_context(
    prop_feats: Dict[str, Any],
    preset_hint: Optional[str] = None,
    text_context: str = "",
) -> bool:
    """Determine if the user's request or preset is explicitly about real estate."""
    if preset_hint or prop_feats.get("keywords") or prop_feats.get("property_type") or prop_feats.get("unit") or prop_feats.get("sea_view"):
        return True
    re_terms = ["عقار", "شقة", "فيلا", "منزل", "دار", "صالون", "غرف", "غرفة", "مطبخ", "سكن", "كراء", "تمليك", "طابق", "بناية", "أرض", "محل تجاري"]
    text_l = (text_context or "").lower()
    return any(t in text_l for t in re_terms)


def _generate_dynamic_darja_script(
    speech_duration: float,
    prop_feats: Dict[str, Any],
    directives: Dict[str, Any],
    preset_hint: Optional[str] = None,
    user_topic: Optional[str] = None,
) -> str:
    """
    Generate an engaging, continuous Algerian Darja script scaled dynamically to cover
    the net speaking window without abrupt silence.
    Adapts to general customer topics (restaurants, cars, fashion, tech, services) as well
    as real estate specifications (F1..F6, sea views, property type) when applicable.
    """
    import random

    clean_topic = _extract_clean_user_topic(user_topic or directives.get("raw_text", ""))
    is_re = _is_real_estate_context(prop_feats, preset_hint, clean_topic)

    # If non-real-estate topic was explicitly requested by customer, use only a short clean noun phrase (<= 6 words)
    if clean_topic and not is_re and len(clean_topic.split()) <= 6:
        hook_tpl = random.choice(GENERAL_HOOK_TEMPLATES)
        hook = hook_tpl.format(subject=clean_topic)
        pool = list(GENERAL_SHOWCASE_TEMPLATES)
        random.shuffle(pool)
        tour_segments = [pool[0]] if (speech_duration >= 12.0 and pool) else []
        if speech_duration >= 18.0 and len(pool) > 1:
            tour_segments.append(pool[1])
        if speech_duration >= 28.0 and len(pool) > 2:
            tour_segments.append(pool[2])
        if speech_duration >= 40.0 and len(pool) > 3:
            tour_segments.append(pool[3])
        cta = random.choice(GENERAL_CTA_TEMPLATES)
        parts = [hook, *tour_segments, cta]
        return " ".join(p for p in parts if p)

    unit = prop_feats.get("unit")
    has_sea_view = prop_feats.get("sea_view", False)
    prop_type = prop_feats.get("property_type") or ("فيلا" if has_sea_view else "شقة")

    unit_str = f" {unit}" if unit else ""
    if has_sea_view:
        view_str = "تطل مباشرة على البحر وإطلالتها مفتوحة ومريحة" if prop_type in ("فيلا", "شقة", "دار") else "يطل مباشرة على البحر وبإطلالة مريحة"
    else:
        view_str = "في حي هادئ وقريب من كامل الخدمات اليومية"

    # Phase 1: Dynamic Hook / Introduction (never paste raw user instructions at the start!)
    hook_tpl = random.choice(HOOK_TEMPLATES)
    hook = hook_tpl.format(prop_type=prop_type, unit_str=unit_str, view_str=view_str)

    # Phase 2: Walkthrough progression scaled dynamically to available duration
    tour_segments: List[str] = []
    if speech_duration >= 12.0:
        tour_segments.append(random.choice(SALON_TEMPLATES))

    if speech_duration >= 18.0:
        tour_segments.append(random.choice(ROOMS_TEMPLATES))
    if speech_duration >= 28.0:
        tour_segments.append(random.choice(KITCHEN_TEMPLATES))
    if speech_duration >= 40.0:
        tour_segments.append(random.choice(LOCATION_TEMPLATES))

    # Phase 3: Closing Call to Action (CTA)
    cta = random.choice(CTA_TEMPLATES)

    parts = [hook, *tour_segments, cta]
    return " ".join(p for p in parts if p)


def _upload_video_to_gemini_files(
    video_path: Union[str, Path],
    api_key: str,
    mime_type: str = "video/mp4",
    poll_timeout: float = 45.0,
) -> Optional[Dict[str, str]]:
    """
    Upload a lightweight analysis proxy video to the Gemini Files API via resumable
    upload and wait until its processing state becomes ACTIVE.
    """
    path = Path(video_path)
    if not path.is_file() or not api_key:
        return None

    size_bytes = path.stat().st_size
    if size_bytes <= 0:
        return None

    start_url = f"https://generativelanguage.googleapis.com/upload/v1beta/files?key={api_key}"
    start_headers = {
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(size_bytes),
        "X-Goog-Upload-Header-Content-Type": mime_type,
        "Content-Type": "application/json",
    }
    try:
        init_resp = requests.post(
            start_url,
            headers=start_headers,
            json={"file": {"display_name": path.name}},
            timeout=(5.0, 15.0),
        )
        if init_resp.status_code != 200:
            logger.warning("Gemini Files API init failed (%d): %s", init_resp.status_code, init_resp.text[:180])
            return None

        upload_url = init_resp.headers.get("X-Goog-Upload-URL") or init_resp.headers.get("x-goog-upload-url")
        if not upload_url:
            logger.warning("Gemini Files API init response missing X-Goog-Upload-URL header.")
            return None

        with open(path, "rb") as fh:
            upload_resp = requests.post(
                upload_url,
                headers={
                    "Content-Length": str(size_bytes),
                    "X-Goog-Upload-Offset": "0",
                    "X-Goog-Upload-Command": "upload, finalize",
                },
                data=fh,
                timeout=(10.0, 60.0),
            )
        if upload_resp.status_code != 200:
            logger.warning("Gemini Files API upload failed (%d): %s", upload_resp.status_code, upload_resp.text[:180])
            return None

        file_info = (upload_resp.json() or {}).get("file", {})
        file_name = str(file_info.get("name") or "")
        file_uri = str(file_info.get("uri") or "")
        state = str(file_info.get("state") or "").upper()
        if not file_name or not file_uri:
            return None

        deadline = time.monotonic() + max(5.0, float(poll_timeout))
        while state != "ACTIVE":
            if state == "FAILED":
                logger.warning("Gemini Files API processing FAILED for %s.", file_name)
                _delete_gemini_file(file_name, api_key)
                return None
            if time.monotonic() >= deadline:
                logger.warning("Gemini Files API polling timed out for %s (last state=%s).", file_name, state)
                _delete_gemini_file(file_name, api_key)
                return None
            time.sleep(1.2)
            status_resp = requests.get(
                f"https://generativelanguage.googleapis.com/v1beta/{file_name}?key={api_key}",
                timeout=(5.0, 10.0),
            )
            if status_resp.status_code != 200:
                continue
            status_json = status_resp.json() or {}
            file_info = status_json.get("file", status_json)
            state = str(file_info.get("state") or "").upper()
            if file_info.get("uri"):
                file_uri = str(file_info["uri"])

        logger.info("Gemini Files API proxy READY: name=%s size=%.2fMB", file_name, size_bytes / (1024 * 1024))
        return {"name": file_name, "uri": file_uri, "mime_type": mime_type}
    except Exception as exc:
        logger.warning("Gemini Files API upload error: %s", exc)
        return None


def _delete_gemini_file(file_name: Optional[str], api_key: Optional[str]) -> None:
    """Best-effort deletion of a temporary Gemini Files API resource."""
    if not file_name or not api_key:
        return
    try:
        requests.delete(
            f"https://generativelanguage.googleapis.com/v1beta/{file_name}?key={api_key}",
            timeout=(3.0, 8.0),
        )
    except Exception:
        pass


def _normalize_recommended_cuts(
    raw_cuts: Any,
    video_duration: float,
    quality_segments: Optional[List[Dict[str, Any]]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """
    Validate, clamp, deduplicate, and chronologically order Vision-recommended cuts.
    Falls back to top-scoring local ``quality_segments`` when raw cuts are absent
    for longer clips.
    """
    dur = max(0.5, float(video_duration or 0.0))
    candidates: List[Dict[str, Any]] = []

    if isinstance(raw_cuts, list):
        for idx, item in enumerate(raw_cuts):
            if not isinstance(item, dict):
                continue
            try:
                st = max(0.0, min(dur, float(item.get("start_sec", 0.0))))
                en = max(0.0, min(dur, float(item.get("end_sec", 0.0))))
            except (TypeError, ValueError):
                continue
            if en - st < 0.8:
                continue
            raw_score = item.get("score")
            try:
                score = max(0.0, min(1.0, float(raw_score))) if raw_score is not None else round(max(0.5, 0.95 - idx * 0.05), 3)
            except (TypeError, ValueError):
                score = 0.8
            candidates.append({
                "start_sec": round(st, 2),
                "end_sec": round(en, 2),
                "title": str(item.get("title") or item.get("reason") or f"لقطة مختارة {len(candidates) + 1}").strip(),
                "reason": str(item.get("reason") or item.get("title") or "").strip(),
                "score": round(score, 3),
                **({"narration_line": sanitize_script_against_meta_prompts(str(item["narration_line"]).strip())} if item.get("narration_line") else {}),
            })

    if not candidates and quality_segments and dur > 12.0:
        top_segs = sorted(quality_segments, key=lambda s: float(s.get("quality_score", 0.0)), reverse=True)[:4]
        for idx, seg in enumerate(top_segs):
            try:
                st = max(0.0, min(dur, float(seg.get("start_sec", 0.0))))
                en = max(0.0, min(dur, float(seg.get("end_sec", 0.0))))
            except (TypeError, ValueError):
                continue
            if en - st >= 0.8:
                candidates.append({
                    "start_sec": round(st, 2),
                    "end_sec": round(en, 2),
                    "title": f"لقطة عالية الوضوح {idx + 1}",
                    "reason": "local_quality_score",
                    "score": round(float(seg.get("quality_score", 0.7)), 3),
                })

    if not candidates:
        return None

    # Resolve overlaps greedily keeping higher-scoring cuts, then sort chronologically
    by_score = sorted(candidates, key=lambda c: (c["score"], c["end_sec"] - c["start_sec"]), reverse=True)
    selected: List[Dict[str, Any]] = []
    for cand in by_score:
        overlaps = any(min(cand["end_sec"], kept["end_sec"]) - max(cand["start_sec"], kept["start_sec"]) > 0.35 for kept in selected)
        if not overlaps:
            selected.append(cand)

    selected.sort(key=lambda c: c["start_sec"])
    # Snap tiny adjacent seams apart cleanly so no overlap remains
    for i in range(1, len(selected)):
        if selected[i]["start_sec"] < selected[i - 1]["end_sec"]:
            selected[i]["start_sec"] = selected[i - 1]["end_sec"]
    selected = [c for c in selected if (c["end_sec"] - c["start_sec"]) >= 0.8]
    return selected or None


def _normalize_scene_scripts(
    raw_scenes: Any,
    video_duration: float,
) -> Optional[List[Dict[str, Any]]]:
    """
    Validate and chronologically normalize per-scene narration segments returned by
    Gemini Vision so each spoken line stays locked to its visual time window.
    """
    if not isinstance(raw_scenes, list) or not raw_scenes:
        return None
    dur = max(0.5, float(video_duration or 0.0))
    normalized: List[Dict[str, Any]] = []
    for item in raw_scenes:
        if not isinstance(item, dict):
            continue
        raw_txt = sanitize_script_against_meta_prompts(str(item.get("text") or item.get("narration_line") or "").strip())
        if not raw_txt:
            continue
        try:
            st = max(0.0, min(dur - 0.4, float(item.get("start_sec", 0.0))))
            en = max(st + 0.6, min(dur, float(item.get("end_sec", st + 2.5))))
        except (TypeError, ValueError):
            continue
        normalized.append({
            "start_sec": round(st, 2),
            "end_sec": round(en, 2),
            "text": raw_txt,
            "title": str(item.get("room_or_subject") or item.get("title") or "").strip(),
        })
    if not normalized:
        return None
    normalized.sort(key=lambda x: x["start_sec"])
    for idx, entry in enumerate(normalized):
        entry["scene_index"] = idx + 1
        if idx > 0 and entry["start_sec"] < normalized[idx - 1]["end_sec"]:
            entry["start_sec"] = normalized[idx - 1]["end_sec"]
            entry["end_sec"] = max(round(entry["start_sec"] + 0.5, 2), entry["end_sec"])
    return [e for e in normalized if e["end_sec"] - e["start_sec"] >= 0.5] or None


def _get_smart_fallback(
    duration: float = 10.0,
    preset_hint: Optional[str] = None,
    speech_description: Optional[str] = None,
    visual_description: Optional[str] = None,
    visual_lead_in: float = 1.2,
    outro_buffer: float = 1.2,
    keyframe_count: int = 0,
    shot_timeline: Optional[List[Dict[str, Any]]] = None,
    videographer_speech: Optional[str] = None,
    quality_segments: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Provide intelligent fallback when Gemini Vision API is offline or unreachable."""
    principles = load_principles()
    master = principles.get("master_directive", {})
    custom_text = str(master.get("custom_instructions", ""))
    dialect = str(master.get("dialect", "algerian_darja"))
    perspective = str(master.get("perspective", "videographer_walkthrough"))

    is_darja_or_walkthrough = (
        dialect == "algerian_darja"
        or perspective == "videographer_walkthrough"
        or any(k in custom_text for k in ["جزائر", "دارجة", "يصور", "يتكلم", "جولة", "أنا"])
    )

    # Net speaking duration accounting for visual establishing and outro swell
    speech_duration = max(2.0, round(duration - visual_lead_in - outro_buffer, 2))

    # Base profile selection from hint or visual/speech description keywords
    desc_for_mood = f"{visual_description or ''} {speech_description or ''} {videographer_speech or ''}".lower()
    prop_feats = extract_property_features(speech_description or "")
    has_sea_features = prop_feats.get("sea_view", False) or preset_hint == "oran_seaview_villa" or any(w in desc_for_mood for w in ["بحر", "فيلا", "مسبح", "حديقة", "seaview"])

    if has_sea_features:
        profile = FALLBACK_PROFILES[1]
    elif preset_hint == "constantine_commercial" or any(w in desc_for_mood for w in ["محل", "تجاري", "استثمار", "شارع", "commercial"]):
        profile = FALLBACK_PROFILES[2]
    elif preset_hint == "rental_apartment" or any(w in desc_for_mood for w in ["كراء", "إيجار", "مؤثثة", "rental"]):
        profile = FALLBACK_PROFILES[3]
    else:
        profile = FALLBACK_PROFILES[0]

    directives = extract_directives(speech_description or "")
    clean_user_topic = _extract_clean_user_topic(speech_description, visual_description)
    is_re = _is_real_estate_context(prop_feats, preset_hint, f"{speech_description or ''} {visual_description or ''}")

    # Synthesize fallback script dynamically without ever prepending raw user instructions verbatim
    if speech_description and speech_description.strip():
        script = _generate_dynamic_darja_script(
            speech_duration=speech_duration,
            prop_feats=prop_feats,
            directives=directives,
            preset_hint=preset_hint,
            user_topic=clean_user_topic,
        )
    elif preset_hint or is_darja_or_walkthrough:
        script = _generate_dynamic_darja_script(
            speech_duration=speech_duration,
            prop_feats=prop_feats,
            directives=directives,
            preset_hint=preset_hint,
            user_topic=clean_user_topic,
        )
    else:
        script = profile["script"]

    # Incorporate videographer speech context into narration if available
    if videographer_speech and str(videographer_speech).strip():
        v_clean = str(videographer_speech).strip().rstrip(".،")
        if v_clean and v_clean not in script:
            script = f"{script} وكما يلاحظ المصور: {v_clean}."

    # Synthesize badges / highlights incorporating visual_description if provided
    highlights = list(profile.get("highlights", []))
    if visual_description and visual_description.strip():
        custom_badges = []
        raw_parts = re.split(r"[،,.\n;]+", visual_description.strip())
        for p in raw_parts:
            p_clean = p.strip()
            words = p_clean.split()
            if 1 <= len(words) <= 7:
                custom_badges.append(p_clean)
        if custom_badges:
            highlights = custom_badges[:3]

    # Generate synchronized subtitles
    subtitles = generate_synchronized_subtitles(
        script=script,
        narration_duration=speech_duration,
        visual_lead_in=visual_lead_in,
    )

    if not shot_timeline and keyframe_count > 0:
        synth_timeline = []
        seg_dur = duration / max(1, keyframe_count)
        for i in range(keyframe_count):
            st = round(i * seg_dur, 2)
            et = round(duration if i == keyframe_count - 1 else (i + 1) * seg_dur, 2)
            synth_timeline.append({
                "scene_index": i + 1,
                "start_sec": st,
                "end_sec": et,
                "duration": round(et - st, 2),
                "title": f"Scene {i + 1} [{st:.1f}s - {et:.1f}s]",
            })
        shot_timeline = synth_timeline

    default_fb_cuts = [
        {"start_sec": 0.0, "end_sec": min(5.0, duration), "title": "المدخل والإطلالة"},
        {"start_sec": min(duration * 0.4, max(0.0, duration - 6.0)), "end_sec": min(duration * 0.4 + 5.0, duration), "title": "المساحات الرئيسية"},
    ] if duration > 12.0 else None
    fb_cuts = _normalize_recommended_cuts(
        None if quality_segments else default_fb_cuts,
        video_duration=duration,
        quality_segments=quality_segments,
    ) or default_fb_cuts

    fb_result = {
        "script": script,
        "subtitles": subtitles,
        "shot_timeline": shot_timeline or [],
        "videographer_speech": videographer_speech,
        "emotional_tone": profile["emotional_tone"],
        "emotional_prompt": profile["emotional_prompt"],
        "recommended_music": profile["recommended_music"],
        "highlights": highlights,
        "recommended_cuts": fb_cuts,
        "engine": "smart_vision_fallback",
        "analyzed_frames_count": keyframe_count,
        "visual_lead_in_seconds": visual_lead_in,
        "speech_duration": speech_duration,
    }
    if directives.get("phone_number"):
        fb_result["phone_number"] = directives["phone_number"]
    if directives.get("bottom_text"):
        fb_result["bottom_text"] = directives["bottom_text"]

    return fb_result


# ---------------------------------------------------------------------------
# Multimodal Vision Analysis Engine
# ---------------------------------------------------------------------------

def infer_video_script_and_mood(
    keyframe_paths: List[Union[str, Path, Dict[str, Any]]],
    video_duration: float = 10.0,
    preset_hint: Optional[str] = None,
    speech_description: Optional[str] = None,
    visual_description: Optional[str] = None,
    visual_lead_in: float = 1.2,
    outro_buffer: float = 1.2,
    keyframes_metadata: Optional[List[Dict[str, Any]]] = None,
    videographer_speech: Optional[str] = None,
    proxy_video_path: Optional[Union[str, Path]] = None,
    quality_segments: Optional[List[Dict[str, Any]]] = None,
    target_montage_duration: Optional[float] = None,
    scene_cuts: Optional[List[float]] = None,
) -> Dict[str, Any]:
    """
    Analyze extracted video keyframes (and/or a lightweight full-video analysis proxy
    via Gemini Files API) to infer:
      1. An engaging Arabic real estate voiceover script matched to video length.
      2. Timestamp-anchored shot-by-shot timeline and anti-hallucination grounded narration.
      3. Synchronized subtitle segments aligned with speech timing.
      4. An emotional atmosphere / mood (الحالة الشعورية).
      5. The best matching background music from assets/music/.
      6. Normalized ``recommended_cuts`` for AI-guided 1080p montage cutting.
    """
    _ensure_env_loaded()
    api_keys = _discover_vision_api_keys()
    api_key = api_keys[0] if api_keys else None

    keyframe_records = extract_keyframe_records(
        keyframe_paths=keyframe_paths,
        keyframes_metadata=keyframes_metadata,
        video_duration=video_duration,
    )
    shot_timeline = build_shot_timeline(keyframe_records, video_duration=video_duration, scene_cuts=scene_cuts)

    has_proxy_video = bool(proxy_video_path and Path(proxy_video_path).is_file())

    # If neither keyframes nor proxy video exists, or API key absent, use smart fallback immediately
    if (not keyframe_records and not has_proxy_video) or not api_key:
        logger.warning(
            "Vision analysis using fallback (keyframe_count=%d, has_proxy=%s, has_api_key=%s)",
            len(keyframe_records),
            has_proxy_video,
            bool(api_key),
        )
        return _get_smart_fallback(
            duration=video_duration,
            preset_hint=preset_hint,
            speech_description=speech_description,
            visual_description=visual_description,
            visual_lead_in=visual_lead_in,
            outro_buffer=outro_buffer,
            keyframe_count=min(16, len(keyframe_records)),
            shot_timeline=shot_timeline,
            videographer_speech=videographer_speech,
            quality_segments=quality_segments,
        )

    # Dense keyframe sampling: pass up to 10 representative frames evenly (latency optimized)
    selected_records: List[Dict[str, Any]] = []
    max_vision_frames = int(os.getenv("GEMINI_VISION_MAX_FRAMES", "10"))
    if len(keyframe_records) <= max_vision_frames:
        selected_records = keyframe_records
    else:
        step = len(keyframe_records) / float(max_vision_frames)
        selected_records = [keyframe_records[int(i * step)] for i in range(max_vision_frames)]

    selected_frames = [r["path"] for r in selected_records]

    # Size narration script for final montage length using calm, conversational Arabic Gemini TTS cadence (~1.45 words/sec)
    # so speech finishes cleanly inside each visual room/scene window without bleeding into the next cut.
    narrative_video_duration = float(target_montage_duration) if (target_montage_duration and float(target_montage_duration) >= 3.0) else video_duration
    speech_duration = max(2.0, round(narrative_video_duration - visual_lead_in - outro_buffer, 2))
    target_words = max(14, min(155, int(round(speech_duration * 1.45))))

    # Construct multimodal parts
    parts: List[Dict[str, Any]] = []

    principles_section = build_vision_prompt_principles()

    intent_guidance = ""
    directives = extract_directives(speech_description or "")
    prop_feats = extract_property_features(speech_description or "")

    # 1. Shot-by-Shot Timeline & Anti-Hallucination Mandate
    timeline_lines = [
        f"- {item['title']}: Keyframe at timestamp {item['keyframe_timestamp']:.2f}s"
        for item in shot_timeline
    ]
    shot_grounding_section = (
        f"\n--- SHOT-BY-SHOT TIMELINE & VISUAL GROUNDING (جدول زمني صريح للمشاهد ومنع الهلوسة) ---\n"
        f"The video footage unfolds across these exact chronological visual scenes:\n"
        + "\n".join(timeline_lines) + "\n\n"
        f"CRITICAL SHOT-BY-SHOT VISUAL GROUNDING & ANTI-HALLUCINATION MANDATE:\n"
        f"1. Chronological Grounding: Every sentence in the narration script MUST correspond strictly to the physical space and features shown at that scene's timestamp.\n"
        f"2. ABSOLUTE PROHIBITION OF HALLUCINATIONS: You are STRICTLY FORBIDDEN from mentioning, claiming, or praising any room, facility, or amenity (e.g. second salon, extra bathroom, swimming pool, garden, balcony, garage, elevator) UNLESS it is physically, unmistakably visible in the keyframe for that specific scene.\n"
        f"3. Authenticity Mandate: If a space or feature is not visually present in these frames, DO NOT fabricate or assume its existence. Narrate only verified architectural details, natural light, flooring, and room proportions.\n"
    )
    if videographer_speech and str(videographer_speech).strip():
        shot_grounding_section += (
            f"\n--- VIDEOGRAPHER FIELD SPEECH & INTENT (تحليل صوت المصور الميداني) ---\n"
            f"The person recording the video said: \"{str(videographer_speech).strip()}\".\n"
            f"Incorporate these authentic field remarks into your room walkthrough guidance while respecting visual evidence.\n"
        )
    intent_guidance += shot_grounding_section

    if prop_feats.get("keywords"):
        specs_bullets = []
        if prop_feats.get("property_type"):
            specs_bullets.append(f"- Property Type: {prop_feats['property_type']}")
        if prop_feats.get("unit"):
            specs_bullets.append(f"- Unit Layout / Rooms: {prop_feats['unit']}")
        if prop_feats.get("sea_view"):
            specs_bullets.append("- Prime View / Setting: مطل على البحر (Breathtaking Mediterranean panoramic sea view)")
        intent_guidance += (
            f"\n--- MANDATORY ARCHITECTURAL SPECIFICATIONS (مواصفات إلزامية يجب ذكرها بوضوح في النص) ---\n"
            f"The user requires the following features to be explicitly woven into the spoken narration:\n"
            + "\n".join(specs_bullets) + "\n"
            f"CRITICAL: The voiceover must dynamically mention these specifications in natural Algerian Darja.\n"
        )

    clean_user_topic = _extract_clean_user_topic(speech_description, visual_description)
    is_re_prompt = _is_real_estate_context(prop_feats, preset_hint, f"{speech_description or ''} {visual_description or ''}")
    p_type_label = prop_feats.get("property_type") or "المكان أو المنتج الظاهر فعلياً في أول لقطة"
    p_unit_label = f" {prop_feats['unit']}" if prop_feats.get("unit") else ""
    p_view_label = "إطلالة مباشرة على البحر" if prop_feats.get("sea_view") else "أهم التفاصيل الواقعية الظاهرة"
    dynamic_pacing_guidance = (
        f"\n--- CONTINUOUS AUDIO-VISUAL SCENE SYNC & GROUNDED TONE (مزامنة كل مشهد مع النص وأسلوب كلام واقعي هادئ) ---\n"
        f"CRITICAL PACING & ROOM-CUT MANDATE: The target video duration is {narrative_video_duration:.1f}s (net speaking duration: {speech_duration:.1f}s). "
        f"Speak calmly and concisely at ~1.45 words/sec (~{target_words} words total). "
        f"CRITICAL VISUAL BOUNDARY RULE: Detect every distinct space/room transition in camera movement (e.g., living room / الصالون -> hallway / الممر -> bathroom / الحمام -> kitchen / المطبخ -> bedroom / غرفة النوم). "
        f"Each room/space gets its OWN cut window and its OWN strictly isolated spoken text ending BEFORE the camera enters the next space — NEVER let a sentence spill across a room transition.\n"
        f"NATURAL CONVERSATIONAL TONE (بدون مبالغة أو تصنع): Write like a real person calmly showing the space on their phone. "
        f"Use everyday direct words and simple short sentences. DO NOT use exaggerated theatrical hype words (avoid 'استثنائي', 'ملكي', 'ساحرة', 'فائقة', 'أسطوري', 'الذهبية', 'لا يعوض') and DO NOT stack '!' marks.\n"
        f"Structure cleanly across the visual cuts:\n"
        f"  1. Opening Space (~20%): Calmly introduce {p_type_label}{p_unit_label} and {p_view_label} visible right at the start.\n"
        f"  2. Room-by-Room Tour (~65%): Cut cleanly at each room/corridor/area change so audio finishes before jumping to the next scene.\n"
        f"  3. Simple Closing (~15%): Relaxed invitation to call/message via the number on screen.\n"
    )
    intent_guidance += dynamic_pacing_guidance

    if speech_description and speech_description.strip():
        intent_guidance += (
            f"\n--- DIRECTOR PARAMETERS & FACTUAL BRIEF FROM USER (معايير التوجيه ومعلومات المنتج/العقار) ---\n"
            f"User Brief / Parameters: \"{speech_description.strip()}\"\n"
            f"STRICT MANDATE — HOW TO USE THIS BRIEF:\n"
            f"1. SPEAKING & STYLE PARAMETERS: Obey every instruction about HOW to speak (dialect/Darja level, calm vs energetic, short/simple words, no overreacting, no repetition, target audience). Mirror these speaking instructions inside both 'emotional_tone' and 'emotional_prompt' so the TTS voice delivers it exactly that way.\n"
            f"2. FACTUAL INFO (price, location, rooms, offers, specs): Do NOT dump everything at the beginning! Weave each factual detail naturally into the scene where it makes sense (e.g., mention location/type early, features while showing them, price/contact near the closing).\n"
            f"3. NEVER QUOTE OR READ THIS BRIEF LITERALLY: Never copy, echo, translate word-for-word, or prepend the user's instructions into the opening sentence of 'script' or 'scene_scripts'. Always write fresh, natural spoken narration grounded in what the camera actually shows.\n"
        )

    if visual_description and visual_description.strip() and visual_description.strip().lower() != (speech_description or "").strip().lower():
        intent_guidance += (
            f"\n--- ADDITIONAL VISUAL FOCUS NOTES (ملاحظات التركيز البصري) ---\n"
            f"User Visual Notes: \"{visual_description.strip()}\"\n"
            f"Use these notes only to steer what visual details you emphasize — never read them literally.\n"
        )

    # Dynamic marketing hook & variety angle + unique variation seed so repeated runs on the same video produce fresh scripts
    import random
    import uuid
    chosen_angle = random.choice(MARKETING_ANGLES)
    variation_seed = uuid.uuid4().hex[:8]
    intent_guidance += (
        f"\n--- CREATIVE MARKETING ANGLE & NARRATIVE LENS (زاوية التناول والتنوع الإبداعي - Seed: {variation_seed}) ---\n"
        f"Creative Narrative Framing Angle: {chosen_angle}\n"
        f"CRITICAL: Infuse the voiceover with this fresh creative lens (variation seed {variation_seed}) so every generated cut has a distinct phrasing, fresh vocabulary, and unique marketing momentum.\n"
    )

    quality_prompt_section = ""
    if quality_segments:
        q_lines = [
            f"- [{q.get('start_sec', 0):.1f}s - {q.get('end_sec', 0):.1f}s] score={q.get('quality_score', 0):.2f} (sharpness={q.get('sharpness', 0):.1f}, motion={q.get('motion', 0):.1f}, luma={q.get('luma', 0):.0f})"
            for q in quality_segments[:18]
        ]
        quality_prompt_section = (
            "\n--- LOCAL VISUAL QUALITY PROFILE (تقييم الإضاءة والوضوح والثبات) ---\n"
            "Prefer bright, sharp, smooth segments and avoid dark/blurry/shaky stretches when choosing cuts:\n"
            + "\n".join(q_lines) + "\n"
        )

    montage_cut_guidance = (
        f"7. 'recommended_cuts': Array of chronologically ordered distinct visual scenes/rooms to keep"
        + (f" (aiming for ~{float(target_montage_duration):.1f}s total cut duration)" if target_montage_duration else "")
        + ". Detect exact spatial transitions (living room -> hallway -> bathroom -> kitchen -> bedroom -> exterior). Each item MUST have numeric 'start_sec', 'end_sec', 'score' (0.0-1.0), concise Arabic scene name 'title' naming THAT visible space (e.g. 'الصالون الواسع', 'الممر الرئيسي', 'الحمام العصري' — never generic 'Scene 1'), brief 'reason', and a calm, concise 'narration_line' (~1.45 words/sec so speech finishes cleanly before the cut changes) describing ONLY what is shown inside that cut.\n"
    )

    visual_input_desc = (
        f"the attached full analysis video clip (total duration: {video_duration:.1f}s, target narrated cut: {narrative_video_duration:.1f}s)"
        if has_proxy_video
        else f"these {len(selected_frames)} representative visual keyframes extracted across the video recording (total duration: {video_duration:.1f}s, net speaking window: {speech_duration:.1f}s)"
    )

    prompt = (
        f"You are an expert Algerian commercial marketing director, creative videographer, and multi-sector copywriter (adapting to whatever the customer's video and prompt are about: restaurants, automotive, fashion, tech, services, events, or real estate).\n"
        f"Analyze {visual_input_desc}.\n\n"
        f"{intent_guidance}\n"
        f"{quality_prompt_section}"
        f"{principles_section}\n\n"
        f"Based on what you visually see across the footage AND the customer's specific topic/instructions above (never force real estate if the video or prompt is about another subject!), return a JSON response with:\n"
        f"1. 'script': The marketing voiceover script describing this specific video subject and scenes in chronological visual order as the camera moves.\n"
        f"   CRITICAL DIALECT & PERSPECTIVE MANDATE: You MUST strictly obey the Production Principles above. "
        f"If the principles instruct using Algerian dialect (الدارجة الجزائرية), write the script completely in authentic natural Algerian Darja. "
        f"If the principles instruct that the videographer is speaking ('كأن الشخص الذي يصور هو من يتكلم'), write in the first-person live walkthrough style ('رانا هنا ندخلو للصالون...', 'شوفو معايا هاد الإطلالة...'). "
        f"CRITICAL: NEVER speak or repeat user meta-instructions, directions, or overlay requests (e.g. 'أريد', 'رقم الهاتف', 'يظهر أسفل الفيديو') in the script. The script is strictly voiceover narration of the visual tour. "
        f"CRITICAL AUDIO-VISUAL PACING: Narration begins after an initial visual establishing period of {visual_lead_in:.1f}s and concludes {outro_buffer:.1f}s before the end. "
        f"The script duration MUST stay synchronized without overflowing any visual cut: write ~{target_words} natural everyday words (~1.45 words/sec over {speech_duration:.1f}s) with zero theatrical hype or exaggerated adjectives.\n"
        f"2. 'subtitles': Array of synchronized subtitle segment objects (e.g. [{{'start_sec': {visual_lead_in:.1f}, 'end_sec': {visual_lead_in + 3.0:.1f}, 'text': '...'}}]) matching the spoken phrasing.\n"
        f"3. 'emotional_tone': An emotional atmosphere / mood in Arabic (الحالة الشعورية), e.g. 'هادئ وواقعي', 'دافئ وطبيعي', 'مريح وعفوي', 'عملي ومباشر'.\n"
        f"4. 'emotional_prompt': An acoustic style prompt in English for Gemini TTS guidance emphasizing genuine unforced speech (e.g. 'Calm, natural everyday conversational tone, grounded human voice without theatrical exaggeration' or 'Warm, unhurried walkthrough commentary').\n"
        f"5. 'recommended_music': The single best matching music track ID from this exact list:\n"
        f"   - 'luxury_piano' (best for luxury apartments, penthouses, high-end architecture, elegant finishes)\n"
        f"   - 'acoustic_guitar' (best for cozy family homes, bright apartments, cheerful or modern spaces)\n"
        f"   - 'ambient_meditation' (best for villas, sea views, pools, gardens, serene or relaxation spaces)\n"
        f"6. 'highlights': Array of 1 to 3 short Arabic highlight captions for on-screen lower-third badges (e.g. ['صالون ملكي واسع', 'مطبخ عصري مجهز']). "
        f"If visual description guidance is provided, align these highlights directly with the key property areas described.\n"
        f"{montage_cut_guidance}"
        f"8. 'phone_number': Any Algerian phone number requested by user (e.g. '0558815453') or null.\n"
        f"9. 'bottom_text': Any persistent bottom text requested by user (or null).\n"
        f"10. 'scene_scripts': Array of chronological room/scene-locked cut objects aligned 1:1 with visible transitions: [{{'start_sec': 0.0, 'end_sec': 4.0, 'room_or_subject': 'الصالون الواسع', 'text': 'جملة بسيطة وواضحة تصف هذا المكان فقط'}}]. Split cleanly every time the camera moves to a different room or area (e.g. 'الصالون' -> 'الممر' -> 'الحمام' -> 'المطبخ'), name every scene concisely in Arabic via 'room_or_subject' (shown beside each timestamp), and aim for ~1.45 words/sec of (end_sec - start_sec) so the voice ends cleanly before jumping to the next scene.\n\n"
        f"Return strictly valid JSON with keys: 'script', 'subtitles', 'emotional_tone', 'emotional_prompt', 'recommended_music', 'highlights', 'recommended_cuts', 'phone_number', 'bottom_text', 'scene_scripts'."
    )

    frame_parts: List[Dict[str, Any]] = [{"text": prompt}]
    for kf_path in selected_frames:
        try:
            with open(kf_path, "rb") as f_img:
                b64_data = base64.b64encode(f_img.read()).decode("utf-8")
            frame_parts.append({
                "inlineData": {
                    "mimeType": "image/jpeg",
                    "data": b64_data,
                }
            })
        except Exception as exc:
            logger.warning("Failed to encode keyframe %s: %s", kf_path, exc)

    # Attempt Gemini Files API proxy upload so Vision inspects motion + audio + full timeline
    uploaded_file_meta: Optional[Dict[str, str]] = None
    upload_key: Optional[str] = None
    use_video_file = os.getenv("GEMINI_VISION_USE_VIDEO_FILE", "1").strip().lower() not in ("0", "false", "no")
    if has_proxy_video and use_video_file and api_key:
        max_proxy_bytes = int(os.getenv("GEMINI_VISION_MAX_PROXY_BYTES", str(60 * 1024 * 1024)))
        try:
            proxy_size = Path(proxy_video_path).stat().st_size  # type: ignore[arg-type]
            if 0 < proxy_size <= max_proxy_bytes:
                upload_key = api_key
                uploaded_file_meta = _upload_video_to_gemini_files(proxy_video_path, api_key=upload_key)  # type: ignore[arg-type]
        except Exception as up_exc:
            logger.warning("Proxy video upload skipped due to error: %s", up_exc)

    video_parts: Optional[List[Dict[str, Any]]] = None
    if uploaded_file_meta and uploaded_file_meta.get("uri"):
        video_parts = [
            {
                "fileData": {
                    "mimeType": uploaded_file_meta.get("mime_type", "video/mp4"),
                    "fileUri": uploaded_file_meta["uri"],
                }
            },
            {"text": prompt},
        ]

    # Candidate Gemini multimodal vision models in preference order
    env_models = os.getenv("GEMINI_VISION_MODELS")
    if env_models:
        candidate_models = [m.strip() for m in env_models.split(",") if m.strip()]
    else:
        candidate_models = list(ACTIVE_VISION_MODELS)

    read_timeout = float(os.getenv("GEMINI_VISION_VIDEO_READ_TIMEOUT" if video_parts else "GEMINI_VISION_READ_TIMEOUT", "40.0" if video_parts else "25.0"))
    connect_timeout = float(os.getenv("GEMINI_VISION_CONNECT_TIMEOUT", "5.0"))
    max_retries = int(os.getenv("GEMINI_VISION_MAX_RETRIES", "2"))

    vision_temperature = float(os.getenv("GEMINI_VISION_TEMPERATURE", "0.80"))
    use_video_parts = bool(video_parts)

    try:
        for model_name in candidate_models:
            for attempt in range(1, max_retries + 1):
                active_parts = video_parts if (use_video_parts and video_parts) else frame_parts
                active_mode = "proxy_video_file" if (use_video_parts and video_parts) else "keyframes"
                if active_mode == "keyframes" and len(active_parts) <= 1:
                    break
                request_body = {
                    "contents": [{"parts": active_parts}],
                    "generationConfig": {
                        "temperature": vision_temperature,
                        "topP": 0.95,
                        "responseMimeType": "application/json",
                    },
                }
                if active_mode == "proxy_video_file" and upload_key:
                    attempt_key = upload_key
                else:
                    attempt_key = api_keys[(attempt - 1) % len(api_keys)] if api_keys else api_key
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={attempt_key}"
                logger.info(
                    "Querying Gemini Vision model '%s' (attempt %d/%d, mode=%s, keyframes=%d)...",
                    model_name,
                    attempt,
                    max_retries,
                    active_mode,
                    len(selected_frames),
                )
                try:
                    resp = requests.post(
                        url,
                        json=request_body,
                        timeout=(connect_timeout, read_timeout),
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        candidates = data.get("candidates", [])
                        if candidates:
                            candidate_part = candidates[0].get("content", {}).get("parts", [{}])[0]
                            raw_text = candidate_part.get("text", "").strip()
                            # Clean potential markdown wrapping
                            clean_json_str = re.sub(r"^```(?:json)?\s*", "", raw_text, flags=re.IGNORECASE)
                            clean_json_str = re.sub(r"\s*```$", "", clean_json_str)

                            parsed = json.loads(clean_json_str)
                            inferred_script = sanitize_script_against_meta_prompts(str(parsed.get("script", "")).strip())
                            emotional_tone = str(parsed.get("emotional_tone", "فاخر وهادئ")).strip()
                            emotional_prompt = str(parsed.get("emotional_prompt", "Warm, prestigious, and calm real estate tone")).strip()
                            recommended_music = str(parsed.get("recommended_music", "luxury_piano")).strip().lower()
                            phone_number = parsed.get("phone_number") or directives.get("phone_number")
                            bottom_text = parsed.get("bottom_text") or directives.get("bottom_text")

                            if recommended_music not in ("luxury_piano", "acoustic_guitar", "ambient_meditation"):
                                recommended_music = "luxury_piano"

                            # If user requested sea view, align music recommendation with coastal meditation
                            if prop_feats.get("sea_view") and recommended_music == "luxury_piano":
                                recommended_music = "ambient_meditation"

                            # Ensure the script length covers the video duration without dying out after a few seconds
                            word_count = len(inferred_script.split())
                            if word_count < 16 and speech_duration >= 20.0:
                                logger.info(
                                    "Inferred script too brief (%d words) for duration (%.1fs); supplementing with dynamic walkthrough...",
                                    word_count,
                                    speech_duration,
                                )
                                supplement = _generate_dynamic_darja_script(
                                    speech_duration=speech_duration,
                                    prop_feats=prop_feats,
                                    directives=directives,
                                    preset_hint=preset_hint,
                                )
                                inferred_script = f"{inferred_script} {supplement}"

                            if inferred_script:
                                logger.info(
                                    "Gemini Vision model '%s' successfully inferred script (%d words, mode: %s, mood: %s, music: %s)",
                                    model_name,
                                    len(inferred_script.split()),
                                    active_mode,
                                    emotional_tone,
                                    recommended_music,
                                )
                                # Parse or generate timestamp-synchronized subtitles
                                raw_subs = parsed.get("subtitles")
                                valid_subs = []
                                if isinstance(raw_subs, list) and raw_subs:
                                    for idx, s_item in enumerate(raw_subs):
                                        if isinstance(s_item, dict) and s_item.get("text"):
                                            try:
                                                s_start = max(0.0, float(s_item.get("start_sec", 0.0)))
                                                s_end = max(s_start + 0.5, float(s_item.get("end_sec", s_start + 2.0)))
                                                valid_subs.append({
                                                    "segment_index": idx + 1,
                                                    "start_sec": round(s_start, 2),
                                                    "end_sec": round(s_end, 2),
                                                    "text": str(s_item["text"]).strip(),
                                                })
                                            except (ValueError, TypeError):
                                                pass
                                if not valid_subs:
                                    valid_subs = generate_synchronized_subtitles(
                                        script=inferred_script,
                                        narration_duration=speech_duration,
                                        visual_lead_in=visual_lead_in,
                                    )

                                normalized_cuts = _normalize_recommended_cuts(
                                    parsed.get("recommended_cuts"),
                                    video_duration=video_duration,
                                    quality_segments=quality_segments,
                                )
                                normalized_scenes = _normalize_scene_scripts(
                                    parsed.get("scene_scripts"),
                                    video_duration=video_duration,
                                )
                                if not normalized_scenes and normalized_cuts:
                                    cut_lines = [
                                        {
                                            "scene_index": idx + 1,
                                            "start_sec": c["start_sec"],
                                            "end_sec": c["end_sec"],
                                            "text": c["narration_line"],
                                            "title": c.get("title", ""),
                                        }
                                        for idx, c in enumerate(normalized_cuts)
                                        if c.get("narration_line")
                                    ]
                                    normalized_scenes = cut_lines or None

                                shot_timeline = enrich_shot_timeline_with_ai_scenes(
                                    shot_timeline,
                                    scene_scripts=normalized_scenes,
                                    recommended_cuts=normalized_cuts,
                                    keyframe_records=keyframe_records,
                                    video_duration=video_duration,
                                )

                                return {
                                    "script": inferred_script,
                                    "subtitles": valid_subs,
                                    "shot_timeline": shot_timeline,
                                    "scene_scripts": normalized_scenes,
                                    "videographer_speech": videographer_speech,
                                    "emotional_tone": emotional_tone,
                                    "emotional_prompt": emotional_prompt,
                                    "recommended_music": recommended_music,
                                    "highlights": parsed.get("highlights", []),
                                    "recommended_cuts": normalized_cuts,
                                    "phone_number": phone_number,
                                    "bottom_text": bottom_text,
                                    "engine": "gemini_multimodal_vision",
                                    "analysis_mode": active_mode,
                                    "model_used": model_name,
                                    "analyzed_frames_count": len(selected_frames),
                                    "visual_lead_in_seconds": visual_lead_in,
                                    "speech_duration": speech_duration,
                                }
                    elif resp.status_code == 400 and use_video_parts and len(frame_parts) > 1:
                        logger.warning("Gemini Vision model '%s' rejected fileData (400); falling back to keyframes.", model_name)
                        use_video_parts = False
                        continue
                    elif resp.status_code == 404:
                        logger.warning("Gemini Vision model '%s' returned 404 Not Found. Skipping to next fallback model.", model_name)
                        break
                    elif resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries:
                        logger.warning(
                            "Gemini Vision model '%s' returned transient status %d on attempt %d/%d: %s. Retrying...",
                            model_name,
                            resp.status_code,
                            attempt,
                            max_retries,
                            resp.text[:160],
                        )
                        time.sleep(1.0)
                        continue
                    else:
                        logger.warning(
                            "Gemini Vision model '%s' returned status %d on attempt %d: %s",
                            model_name,
                            resp.status_code,
                            attempt,
                            resp.text[:200],
                        )
                        if use_video_parts and len(frame_parts) > 1:
                            use_video_parts = False
                        break

                except requests.exceptions.Timeout as t_err:
                    logger.warning(
                        "Timeout (read_timeout=%.1fs) querying Gemini Vision model '%s' on attempt %d/%d: %s",
                        read_timeout,
                        model_name,
                        attempt,
                        max_retries,
                        t_err,
                    )
                    if use_video_parts and len(frame_parts) > 1:
                        use_video_parts = False
                    if attempt < max_retries:
                        time.sleep(1.0)
                        continue
                    else:
                        break
                except requests.exceptions.RequestException as req_err:
                    logger.warning(
                        "Network error querying Gemini Vision model '%s' on attempt %d/%d: %s",
                        model_name,
                        attempt,
                        max_retries,
                        req_err,
                    )
                    if attempt < max_retries:
                        time.sleep(1.0)
                        continue
                    else:
                        break
                except Exception as exc:
                    logger.warning("Unexpected error querying Gemini Vision model '%s': %s", model_name, exc)
                    break
    finally:
        if uploaded_file_meta and upload_key:
            _delete_gemini_file(uploaded_file_meta.get("name"), upload_key)

    # If all models fail, return smart fallback
    logger.warning("All Gemini Vision models failed or timed out. Activating smart fallback.")
    return _get_smart_fallback(
        duration=video_duration,
        preset_hint=preset_hint,
        speech_description=speech_description,
        visual_description=visual_description,
        visual_lead_in=visual_lead_in,
        outro_buffer=outro_buffer,
        keyframe_count=len(selected_frames),
        shot_timeline=shot_timeline,
        videographer_speech=videographer_speech,
        quality_segments=quality_segments,
    )
